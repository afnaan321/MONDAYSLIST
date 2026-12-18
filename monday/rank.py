"""Sort companies into Northbeam's lists, score them, and pick the contact.

The score, in one sentence a recruiter can follow: see SCORE_SENTENCE below.
"""
from __future__ import annotations

import re
from datetime import date

from . import config
from .classify import is_ml
from .signals import CompanySignals

SCORE_SENTENCE = ("A company ranks higher the more senior ML roles it has open (up to three count) and the newer "
                  "they are, with extra points when a role was reposted, it is hiring fast or the news shows a fresh "
                  "funding round or engineering leader; a named hiring manager breaks ties.")

TALENT_WORDS = re.compile(r"\b(talent|recruit\w*|people|hr|human resources|acquisition|sourcer)\b", re.I)


def fmt_date(d: date | None) -> str:
    return f"{d.day} {d.strftime('%b %Y')}" if d else ""


def excluded_reason(company: dict, run_date: date) -> str | None:
    name = company["name"]
    if config.is_protected(name, run_date):
        until = config.protected_until(name)
        return f"Protected client: off limits until {fmt_date(until)} (12 months after the last fee)"
    if company.get("industry") and company["industry"] not in config.INDUSTRIES:
        return f"Industry '{company['industry']}' is outside fintech, healthtech and B2B SaaS"
    if company.get("stage") and company["stage"] not in config.STAGES:
        return f"Stage '{company['stage']}' is outside Series A to C"
    hc = company.get("headcount")
    if hc is not None and hc < config.MIN_HEADCOUNT:
        return f"{hc} staff: under 30 (call notes: seed-size companies do not pay agency fees)"
    if hc is not None and hc > config.MAX_HEADCOUNT:
        return f"{hc} staff: over 500, outside the ICP"
    return None


def pick_list(sig: CompanySignals) -> str:
    if sig.fresh_roles or any(m["kind"] == "open_role" for m in sig.manual):
        return "open_role"
    if sig.reposts or sig.bursts or sig.manual:
        return "other_signal"
    return "no_signal"


def score(sig: CompanySignals, run_date: date, has_named_contact: bool) -> float:
    total = 0.0
    for p in sig.fresh_roles[:3]:
        weight = 10.0 if is_ml(p.get("role_family")) else 6.0
        if p.get("seniority") in ("staff", "principal"):
            weight += 3.0
        age = max(0, (run_date - p["_latest"]).days) if p.get("_latest") else config.SIGNAL_MAX_AGE_DAYS
        total += weight * max(0.5, 1 - age / 60)
    if sig.reposts:
        total += 8.0
    if sig.bursts:
        total += 5.0
    for m in sig.manual[:2]:
        total += 8.0 if m["kind"] == "open_role" else 6.0
    if has_named_contact:
        total += 2.0
    return round(total, 2)


def signal_summary(sig: CompanySignals) -> tuple[str, date | None, str]:
    """(one-line signal, signal date, source url) for the strongest signal."""
    if sig.fresh_roles:
        p = sig.fresh_roles[0]
        line = f"{p['title']} ({p.get('location') or 'location not given'}), posted {fmt_date(p['_latest'])}"
        rp = next((r for r in sig.reposts if r["title"] == p["title"]), None)
        if rp:
            line += f"; first posted {fmt_date(rp['first'])}, posted again {rp['gap']} days later"
        others = len(sig.fresh_roles) - 1
        if others:
            line += f"; plus {others} more role{'s' if others > 1 else ''} Northbeam places"
        return line, p["_latest"], p.get("url") or ""
    manual_open = [m for m in sig.manual if m["kind"] == "open_role"]
    if manual_open:
        m = manual_open[0]
        return m["signal"], m["date"], m["url"]
    if sig.reposts:
        r = sig.reposts[0]
        return f"{r['title']} posted again {r['gap']} days after it first went up", r["again"], r.get("url") or ""
    if sig.bursts:
        b = max(sig.bursts, key=lambda b: b["count"])
        label = "data and ML" if b["function"] == "data_ml" else "engineering"
        return f"{b['count']} {label} roles posted since {fmt_date(b['since'])}", b["latest"], b.get("url") or ""
    if sig.manual:
        m = sig.manual[0]
        return m["signal"], m["date"], m["url"]
    return "", None, ""


def pick_contact(company: dict, sig: CompanySignals) -> tuple[str, str, list[str]]:
    """(contact, why, check_first notes). Hiring managers only, never the talent team."""
    notes = []
    name, title, source = company.get("contact_name"), company.get("contact_title"), company.get("contact_source")
    if name and title and TALENT_WORDS.search(title):
        notes.append(f"Seed contact {name} ({title}) is in talent/recruiting. Call notes: never the talent team. Ignored.")
        name = None
    if name and title:
        why = f"Named hiring manager for this role ({title})" + (f"; public source: {source}" if source else "")
        return f"{name}, {title}", why, notes

    hc = company.get("headcount")
    ml_heavy = any(is_ml(p.get("role_family")) for p in sig.fresh_roles)
    if hc is not None and hc < config.CTO_BELOW_HEADCOUNT:
        contact = "CTO (name to find)"
        why = f"Under {config.CTO_BELOW_HEADCOUNT} staff, so the intake form names the CTO as the decision maker"
    else:
        contact = ("Head of Data / Head of ML" if ml_heavy else "VP Engineering / Head of Data") + " (name to find)"
        why = "The hiring manager for this role under the intake form; never the talent team"
        if hc is None:
            why += ". If the company has under 100 staff, the CTO instead"
    notes.append("Name the contact from a public source (team page, press, LinkedIn found via search)")
    return contact, why, notes


def check_first_notes(company: dict, sig: CompanySignals, run_date: date) -> list[str]:
    notes = []
    if company.get("headcount") is None:
        notes.append("Headcount not checked yet: confirm 30 to 500 staff and the funding stage")
    if company.get("board_source") == "guess":
        notes.append(f"Job board found by guessing the name '{company.get('board')}': confirm it belongs to this company")
    if sig.fresh_roles:
        p = sig.fresh_roles[0]
        if p.get("published_source") == "first_seen":
            notes.append("The job board gives no posting date; the date shown is when this system first saw the role")
        if re.search(r"\bai engineer\b", p.get("title") or "", re.I):
            notes.append(f"'AI Engineer' title: confirm it is ML engineering, not product work on top of an API. Classifier said: {p.get('reason') or 'n/a'}")
        if p.get("class_source") == "rules" and p.get("seniority") == "senior" and not re.search(r"\b(senior|sr|staff|principal|lead)\b", p.get("title") or "", re.I):
            notes.append("Seniority read from the years of experience in the description: confirm the level")
        if any(c in (p.get("location") or "").lower() for c in config.US_CITIES):
            notes.append("US role: in scope from week 3 only")
    if sig.stale_roles:
        n = len(sig.stale_roles)
        notes.append(f"Also has {n} older open role{'s' if n > 1 else ''} (posted over 30 days ago): check if still live")
    if sig.de_without_ml:
        notes.append(f"{sig.de_without_ml} data engineer role(s) ignored: no ML role open (call notes rule)")
    return notes
