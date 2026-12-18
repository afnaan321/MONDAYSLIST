"""First messages for the top accounts, in Alex's voice, checked against the copy rules.

Channel: a LinkedIn connection note (300 characters at most). The call notes say a
connection request, then a message two days after acceptance, works best.

Safety rails:
  - The model sees only the facts listed in build_facts() plus Northbeam's own facts
    from the brief. check_copy() then flags any number that is not in those facts.
  - A message is only regenerated when its facts change (facts_hash). Each change is
    a new version; old versions are kept so the review page can show what changed.
  - If the model is unavailable or keeps breaking the rules, a plain template is used.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timezone

from pydantic import BaseModel

from . import config
from .classify import cost_usd

CHANNEL = "LinkedIn connection note"
MAX_CHARS = 300

NORTHBEAM_FACTS = (
    "Northbeam Talent is a London recruitment agency with 3 recruiters (Alex, Sam and Jo). "
    "It places Senior, Staff and Principal ML Engineers, Senior Data Engineers and ML Platform Engineers "
    "with Series A to C fintech, healthtech and B2B SaaS startups in the UK and US. "
    "It made 12 placements in 2026, mostly at Series B fintech and healthtech companies."
)

SYSTEM = f"""You write LinkedIn connection notes for Alex, founder of Northbeam Talent, a recruitment agency.

Facts about Northbeam you may use: {NORTHBEAM_FACTS}

Rules, all of them strict:
- At most {MAX_CHARS} characters including spaces. Aim for 180 to 260.
- Open on one specific fact from the signal you are given. No compliments.
- Never open with "I hope this finds you well", "I hope you're well", "I came across your profile" or "I wanted to reach out".
- Use only the facts given. Do not invent clients, placements, numbers, mutual connections, candidates or news.
- Do not mention lists, campaigns or sequences. Do not promise results, replies, meetings or hires.
- British English. Short sentences. No buzzwords. No exclamation marks. Sentence case.
- If a first name is given, start with it followed by a comma. Otherwise start with the fact.
- End with a short, low-pressure question, then sign off on its own as: Alex"""


class Draft(BaseModel):
    note: str


def build_facts(company: str, contact: str, signal_line: str, signal_date: date | None,
                list_name: str, role_title: str = "") -> dict:
    first_name = ""
    if contact and "(name to find)" not in contact:
        first_name = contact.split(",")[0].strip().split(" ")[0]
    return {
        "company": company,
        "contact_first_name": first_name,
        "contact_role": contact.split(",", 1)[1].strip() if "," in contact else contact,
        "signal": signal_line,
        "role_title": role_title,
        "signal_date": f"{signal_date.day} {signal_date.strftime('%b')}" if signal_date else "",
        "list": list_name,
    }


def facts_hash(facts: dict, mode: str) -> str:
    return hashlib.sha256((mode + json.dumps(facts, sort_keys=True)).encode("utf-8")).hexdigest()


BANNED = [
    (r"hope (this|you|it) (finds|are|is)|hope you'?re well", "opens with a pleasantry the brief forbids"),
    (r"came across your profile", "uses 'came across your profile'"),
    (r"wanted to reach out|reaching out", "uses 'reach out'"),
    (r"\b(list|lists|campaign|campaigns|sequence|sequences)\b", "mentions lists, campaigns or sequences"),
    (r"\b(guarantee\w*|promise\w*|results|reply rate|will (definitely|certainly))\b", "promises results"),
    (r"\b(impressive|congrat\w*|love what|great work|amazing|exciting|incredible|awesome)\b", "pays a compliment"),
    (r"\b(synergy|leverage|cutting[- ]edge|game[- ]?changer|rockstar|ninja|world[- ]class|best[- ]in[- ]class)\b", "uses a buzzword"),
    (r"\b(optimiz\w*|organiz\w*|analyz\w*|prioritiz\w*)\b", "uses US spelling"),
    (r"!", "uses an exclamation mark"),
]


def check_copy(text: str, facts: dict) -> list[str]:
    issues = []
    if len(text) > MAX_CHARS:
        issues.append(f"{len(text)} characters, over the {MAX_CHARS} limit")
    if not re.search(r"\bAlex\s*$", text.strip()):
        issues.append("does not sign off as Alex")
    for pattern, why in BANNED:
        if re.search(pattern, text, re.I):
            issues.append(why)
    allowed = (json.dumps(facts) + " " + NORTHBEAM_FACTS).lower()
    for num in set(re.findall(r"\d[\d,.]*", text)):
        if num.rstrip(".,") not in allowed:
            issues.append(f"uses the number '{num}', which is not in the facts")
    return issues


AGENCY_LINE = ("I run Northbeam Talent, a small London agency that places senior and staff ML engineers "
               "with Series A to C startups.")


def _a(word: str) -> str:
    """'a' or 'an' before a role title ('an ML Engineer', 'a Senior ML Engineer')."""
    w = (word or "").strip()
    return "an" if w[:1].upper() in "AEIO" or w.upper().startswith(("ML", "MLOPS", "NLP", "LLM")) else "a"


def template_candidates(facts: dict) -> list[str]:
    """Notes written from the facts alone, most specific first. Used when no model is available."""
    hello = f"{facts['contact_first_name']}, " if facts["contact_first_name"] else ""
    company, role = facts["company"], (facts.get("role_title") or "").strip()
    signal = (facts.get("signal") or "").strip()
    date_txt = facts.get("signal_date") or ""
    when = f" on {date_txt}" if date_txt else ""
    tail = f"{AGENCY_LINE} Worth connecting? Alex"
    out = []
    if role:
        again = re.search(r"posted again (\d+) days later", signal)
        if again:
            out.append(f"{hello}{company}'s {role} role went back up{when}, {again.group(1)} days after it first went up. {tail}")
        if date_txt:
            out.append(f"{hello}I saw {company} is hiring {_a(role)} {role} (posted {date_txt}). {tail}")
        out.append(f"{hello}I saw {company} is hiring {_a(role)} {role}. {tail}")
    elif signal:
        burst = re.match(r"(\d+) (engineering|data and ML) roles posted since (.+)$", signal)
        if burst:
            out.append(f"{hello}I noticed {company} has posted {burst.group(1)} {burst.group(2)} roles since {burst.group(3)}. {tail}")
        head = signal.split(";")[0].strip().rstrip(".")
        if facts.get("list") == "open_role":            # a role logged by hand from a careers page
            out.append(f"{hello}I saw this on {company}'s careers page{when}: {head[:1].lower() + head[1:]}. {tail}")
        else:                                             # news: quote the headline, never paraphrase it
            out.append(f'{hello}I read {company}\'s news{when}: "{head}". {AGENCY_LINE} '
                       f"If ML hiring is part of the plan, worth connecting? Alex")
            out.append(f"{hello}I read {company}'s news{when}. {AGENCY_LINE} "
                       f"If ML hiring is part of the plan, worth connecting? Alex")
    out.append(f"{hello}{company} is hiring{when}. I place senior ML engineers in London. Worth connecting? Alex")
    return out


def template_note(facts: dict) -> str:
    """The most specific template that passes every copy rule (the last one always does)."""
    cands = template_candidates(facts)
    for note in cands:
        if not check_copy(note, facts):
            return note
    return cands[-1]


def write_note(client, facts: dict, model: str) -> tuple[str, list[str], float]:
    """Model draft, one retry if it breaks a rule, template if it still does. Returns (text, issues, cost)."""
    spent = 0.0
    feedback = ""
    for _ in range(2):
        resp = client.messages.parse(
            model=model,
            max_tokens=4000,
            system=SYSTEM,
            output_config={"effort": "medium"},
            messages=[{"role": "user", "content": "Facts:\n" + json.dumps(facts, indent=2) + feedback}],
            output_format=Draft,
        )
        spent += cost_usd(model, resp.usage.input_tokens, resp.usage.output_tokens)
        draft = resp.parsed_output
        if resp.stop_reason == "refusal" or draft is None:
            break
        text = draft.note.strip()
        issues = check_copy(text, facts)
        if not issues:
            return text, [], spent
        feedback = "\n\nYour last draft broke these rules, fix them: " + "; ".join(issues) + f"\nLast draft: {text}"
    text = template_note(facts)
    return text, check_copy(text, facts), spent


def ensure_message(conn, company: str, facts: dict, run_id: int, client, model: str) -> tuple[dict, float]:
    """Return the current message for a company, writing a new version only if the facts changed."""
    mode = f"model:{model}" if client else "template"
    fh = facts_hash(facts, mode)
    latest = conn.execute(
        "SELECT * FROM messages WHERE agency_id=? AND company=? ORDER BY version DESC LIMIT 1",
        (config.AGENCY_ID, company)).fetchone()
    if latest and latest["facts_hash"] == fh:
        return dict(latest), 0.0

    spent = 0.0
    if client:
        try:
            body, issues, spent = write_note(client, facts, model)
        except Exception as e:  # noqa: BLE001 - one failed call must not stop the run
            print(f"  ! message for {company}: model call failed ({type(e).__name__}); using the template")
            body = template_note(facts)
            issues = check_copy(body, facts)
    else:
        body = template_note(facts)
        issues = check_copy(body, facts)

    if latest and latest["body"] == body:
        # Same words from different facts: keep the existing version so an approval still stands,
        # but remember the new facts so the next run does not regenerate.
        conn.execute("UPDATE messages SET facts_hash=? WHERE id=?", (fh, latest["id"]))
        return dict(latest) | {"facts_hash": fh}, spent

    version = (latest["version"] + 1) if latest else 1
    cur = conn.execute(
        "INSERT INTO messages (agency_id, company, version, facts_hash, channel, body, rule_issues, created_run, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (config.AGENCY_ID, company, version, fh, CHANNEL, body, "; ".join(issues) or None, run_id,
         datetime.now(timezone.utc).isoformat()))
    row = conn.execute("SELECT * FROM messages WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row), spent
