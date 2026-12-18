"""Is this posting a role Northbeam places?

Who Northbeam places (launch brief + call notes):
  - Senior, Staff and Principal ML Engineer; ML Platform Engineer  -> yes
  - Senior Data Engineer -> yes for the posting, but it only counts for a company
    that also has an ML role open (that company-level rule is applied in signals.py)
  - "Head of" and above (retained work), junior and mid-level roles, data scientists,
    researchers and non-engineering roles -> no

Three layers, cheapest first:
  1. prefilter(): free keyword net with high recall. Titles with no technical word at
     all (sales, legal, design...) never reach the model.
  2. The model reads only title, department and the start of the description, and
     returns role family + seniority. Location is never sent: geography is a fixed
     rule, not a judgment call.
  3. places(): the yes/no rule is applied in code, so a recruiter can change who
     Northbeam places without touching the prompt.

The prompt has no worked examples, so no hand-labelled posting can leak into it.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel

PROMPT_VERSION = "v1"
DESCRIPTION_CHARS = 1200
# US$ per million tokens (input, output), Anthropic list prices, Dec 2026.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}

RoleFamily = Literal["ml_engineer", "ml_platform", "data_engineer", "data_scientist",
                     "research", "software_engineer", "other"]
Seniority = Literal["junior", "mid", "senior", "staff", "principal", "head_or_above", "unknown"]


class RoleCall(BaseModel):
    role_family: RoleFamily
    seniority: Seniority
    reason: str


SYSTEM = """You classify job postings for a recruitment agency that places machine learning and data engineers.

Return the role family and the seniority of the posting.

role_family:
- ml_engineer: builds, trains, ships or serves ML models in production. Includes Applied ML Engineer, and AI Engineer when the core work is building ML or LLM systems (models, training, evaluation, retrieval, inference), not just calling an API from a product feature.
- ml_platform: builds the infrastructure other ML engineers use: feature stores, training or inference platforms, model serving, MLOps tooling.
- data_engineer: builds data pipelines, warehouses or data platforms. Analytics engineers who mainly build dashboards are not data engineers.
- data_scientist: analysis, experimentation or statistical modelling, where shipping production systems is not the core job.
- research: research scientist or research engineer roles whose main output is new model research.
- software_engineer: backend, frontend, full-stack, infrastructure, security or mobile roles, even if they mention AI features.
- other: everything else (sales, product, design, recruiting, operations, management of non-ML teams).

seniority:
- junior or mid: graduate, junior, associate, or a plain "Engineer" / "Engineer II" with no senior signal and fewer than about 5 years asked.
- senior: "Senior", "Sr", "Lead" (as an individual contributor), or 5+ years asked without staff scope.
- staff or principal: as titled, or scope clearly at that level.
- head_or_above: Head of, Director, VP, Chief, or a manager of managers.
- unknown: genuinely not determinable.

Judge from the title first. Use the department and description only to settle an ambiguous title. Keep the reason to one short sentence."""


def places(role_family: str, seniority: str) -> bool:
    """Northbeam's rule. Data engineers pass here; signals.py then requires an ML role at the same company."""
    return seniority in ("senior", "staff", "principal") and role_family in ("ml_engineer", "ml_platform", "data_engineer")


def is_ml(role_family: str | None) -> bool:
    return role_family in ("ml_engineer", "ml_platform")


# ---------------------------------------------------------------- 1. prefilter
TECH_WORDS = re.compile(
    r"\b(engineer\w*|developer|scientist|machine learning|ml|mlops|ai|data|platform|research\w*|"
    r"architect|infrastructure|devops|sre|analytics|modell?ing|deep learning|llm|nlp|computer vision)\b",
    re.I,
)


def prefilter(title: str) -> bool:
    """True if the title could possibly be a role Northbeam places. Deliberately loose."""
    return bool(TECH_WORDS.search(title or ""))


# ---------------------------------------------------------------- 2. model
def model_input(p: dict) -> str:
    desc = (p.get("description") or "")[:DESCRIPTION_CHARS]
    return f"Title: {p.get('title') or ''}\nDepartment: {p.get('department') or '-'}\nDescription (start): {desc}"


def classify_hash(p: dict, model: str) -> str:
    return hashlib.sha256(f"{model}|{PROMPT_VERSION}|{model_input(p)}".encode("utf-8")).hexdigest()


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    pin, pout = PRICES.get(model, (0.0, 0.0))
    return (input_tokens * pin + output_tokens * pout) / 1_000_000


def model_key_present() -> bool:
    """True if a Claude API credential is set in the environment. Without one, every step
    that would use the model falls back to its rules version."""
    import os
    return bool((os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN") or "").strip())


def make_client():
    import anthropic
    return anthropic.Anthropic(max_retries=4)


def classify_llm(client, p: dict, model: str) -> dict:
    """One posting -> one model call -> a row for the classifications table.

    Raises on API errors; the caller decides what to do (the weekly run skips the
    posting and tries again next run, so one bad call never stops the run).
    """
    resp = client.messages.parse(
        model=model,
        max_tokens=2000,
        system=SYSTEM,
        output_config={"effort": "low"},
        messages=[{"role": "user", "content": model_input(p)}],
        output_format=RoleCall,
    )
    call = resp.parsed_output
    if resp.stop_reason == "refusal" or call is None:
        # Stored like any answer (asking again would most likely get the same result), with
        # places=0 and a reason that tells the recruiter to look at it by hand.
        call = RoleCall(role_family="other", seniority="unknown",
                        reason=f"no usable answer (stop_reason={resp.stop_reason}); needs a human look")
    return {
        "model": model, "prompt_version": PROMPT_VERSION,
        "role_family": call.role_family, "seniority": call.seniority,
        "places": int(places(call.role_family, call.seniority)), "reason": call.reason[:300],
        "input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens,
        "cost_usd": cost_usd(model, resp.usage.input_tokens, resp.usage.output_tokens),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------- rules classifier (no model needed)
# Used whenever no model is available (no ANTHROPIC_API_KEY, or --no-llm). It reads the
# same fields the model would (title, department, start of the description) and returns
# the same answer shape, so the rest of the system does not care which one ran.
R_EXEC = re.compile(r"\b(head of|director|vp|vice president|chief|cto|cdo|co-?founder)\b", re.I)
R_MANAGER = re.compile(r"\bmanager\b", re.I)
R_JUNIOR = re.compile(r"\b(intern|internship|graduate|grad|junior|jr|associate|apprentice|trainee|entry[- ]level)\b", re.I)
R_MID_LEVEL = re.compile(r"\b(ii|2|l3|e3|mid[- ]level)\b", re.I)
R_PRINCIPAL = re.compile(r"\b(principal|distinguished)\b", re.I)
R_STAFF = re.compile(r"\bstaff\b", re.I)
R_SENIOR = re.compile(r"\b(senior|sr|snr|lead|iii|l5|e5|founding)\b\.?", re.I)
R_YEARS = re.compile(r"(\d{1,2})\s*\+?\s*(?:years|yrs)", re.I)

R_ML_PLATFORM = re.compile(r"\bmlops\b|\b(ml|machine learning|ai)\s*(platform|infrastructure|infra|ops|systems)\b|"
                           r"\b(platform|infrastructure)\s+engineer\w*\W+(ml|machine learning|ai)\b", re.I)
R_ML_ENG = re.compile(r"\b(machine learning|ml|deep learning|computer vision|nlp|llm|genai|gen ai|ai/ml|ml/ai|applied ai|"
                      r"applied ml|ai)\s*(/\s*\w+\s*)?(engineer|engineering|developer)\b|\bml\s*eng\b|"
                      r"\b(engineer|developer)\w*\s*[,\-–(/:]\s*(machine learning|ml|ai/ml|ml/ai|applied ml|deep learning)\b", re.I)
R_AI_ENGINEER = re.compile(r"\b(ai|genai|gen ai|llm|applied ai)\s+engineer", re.I)
R_RESEARCH = re.compile(r"\bresearch\s+(scientist|engineer)\b|\bresearcher\b", re.I)
R_SCIENTIST = re.compile(r"\b(scientist|data science|quant\w*|statistician)\b", re.I)
R_DATA_ENG = re.compile(r"\b(data|big data|data platform|data infrastructure|dataops|etl|pipeline)\s*engineer\w*\b", re.I)
R_ANALYTICS = re.compile(r"\b(analytics engineer|analyst|bi engineer|business intelligence)\b", re.I)
R_SOFTWARE = re.compile(r"\b(engineer\w*|developer|sre|devops|architect|programmer)\b", re.I)
# Description words that show an "AI Engineer" really builds ML systems, not just calls an API.
R_ML_WORK = re.compile(r"\b(train(ing|ed)?|fine[- ]?tun\w*|pytorch|tensorflow|jax|model (evaluation|serving|training|deployment)|"
                       r"inference|feature store|embeddings?|retrieval|rag|evals?|mlops|deep learning|transformers?|"
                       r"recommender|ranking models?|classifiers?)\b", re.I)


def rules_seniority(title: str, description: str) -> str:
    if R_EXEC.search(title):
        return "head_or_above"
    if R_JUNIOR.search(title):
        return "junior"
    if R_PRINCIPAL.search(title):
        return "principal"
    if R_STAFF.search(title):
        return "staff"
    if R_SENIOR.search(title):
        return "senior"
    if R_MID_LEVEL.search(title):
        return "mid"
    years = [int(y) for y in R_YEARS.findall(description or "") if int(y) < 30]
    if years and max(years) >= 5:
        return "senior"
    return "mid" if years else "unknown"


def rules_family(title: str, department: str, description: str) -> tuple[str, str]:
    """(role_family, reason)."""
    if R_MANAGER.search(title):
        return "other", "people-manager title"
    if R_RESEARCH.search(title):
        return "research", "research title"
    if R_ML_PLATFORM.search(title):
        return "ml_platform", "ML platform or MLOps title"
    if R_AI_ENGINEER.search(title) and not re.search(r"\b(machine learning|ml)\b", title, re.I):
        hits = {m.group(0).lower() for m in R_ML_WORK.finditer(description or "")}
        if len(hits) >= 2:
            return "ml_engineer", f"AI Engineer title; description shows ML work ({', '.join(sorted(hits)[:3])})"
        return "software_engineer", "AI Engineer title, but the description does not show model work"
    if R_ML_ENG.search(title):
        return "ml_engineer", "ML engineer title"
    if R_SCIENTIST.search(title):
        return "data_scientist", "scientist title"
    if R_ANALYTICS.search(title):
        return "other", "analytics title"
    if R_DATA_ENG.search(title):
        return "data_engineer", "data engineer title"
    if R_SOFTWARE.search(title):
        return "software_engineer", "engineering title outside ML and data"
    return "other", "not an engineering title"


def classify_rules(p: dict) -> dict:
    """Rules version of the classifier: same fields in, same answer shape out, no cost."""
    title = p.get("title") or ""
    desc = (p.get("description") or "")[:DESCRIPTION_CHARS * 3]
    fam, why = rules_family(title, p.get("department") or "", desc)
    sen = rules_seniority(title, desc)
    return {"role_family": fam, "seniority": sen, "places": int(places(fam, sen)), "reason": f"rules: {why}; seniority {sen}"}


# ---------------------------------------------------------------- keyword baseline (for the eval)
KW_ML = re.compile(r"\b(machine learning|ml|mlops|ai|deep learning|llm)\b", re.I)
KW_DE = re.compile(r"\bdata engineer", re.I)
KW_ENG = re.compile(r"\b(engineer|engineering)\b", re.I)
KW_SENIOR = re.compile(r"\b(senior|sr\.?|staff|principal|lead)\b", re.I)
KW_EXCLUDE = re.compile(r"\b(head of|director|vp|vice president|chief|intern|graduate|junior|manager)\b", re.I)


def classify_keyword(p: dict) -> dict:
    """A plain keyword rule on the title only. The bar the model has to beat."""
    t = p.get("title") or ""
    if KW_EXCLUDE.search(t) or not KW_SENIOR.search(t):
        return {"role_family": "other", "seniority": "unknown", "places": 0}
    if KW_ML.search(t) and KW_ENG.search(t):
        return {"role_family": "ml_engineer", "seniority": "senior", "places": 1}
    if KW_DE.search(t):
        return {"role_family": "data_engineer", "seniority": "senior", "places": 1}
    return {"role_family": "other", "seniority": "senior", "places": 0}
