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
