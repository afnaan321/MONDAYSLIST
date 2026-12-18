"""Turn one company's postings into signals.

Signals (brief B1 + call notes):
  - fresh role:  an open role Northbeam places, published in the last 30 days
  - repost:      the same role posted again 21+ days apart, the newer post within 30 days
                 (either the same job id re-published, or a new id with the same title)
  - burst:       4+ roles in one function (engineering, or data/ML) published within 30 days
  - manual:      a signal a researcher logged by hand in data/manual_signals.csv

Company-level rule from the call notes: a Data Engineer role only counts when the
company also has an ML role open.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import config
from .classify import is_ml

SENIORITY_RANK = {"principal": 3, "staff": 3, "senior": 2}


def to_date(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def normalise_title(title: str) -> str:
    t = (title or "").lower()
    t = re.sub(r"\(.*?\)|\[.*?\]", " ", t)                       # drop "(London)", "[Hybrid]"
    for word in config.UK_CITIES + config.US_CITIES + ("remote", "hybrid", "uk", "us", "usa", "emea"):
        t = re.sub(rf"\b{re.escape(word)}\b", " ", t)
    t = re.sub(r"\bsr\b\.?", "senior", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " ".join(t.split())


ENG_WORDS = re.compile(r"\b(engineer\w*|developer|devops|sre|architect)\b", re.I)
DATA_ML_WORDS = re.compile(r"\b(machine learning|ml|mlops|ai|data|scientist|analytics|llm)\b", re.I)


def function_of(p: dict) -> str:
    """Rough function bucket for the burst signal, from title and department."""
    if p.get("role_family") in ("ml_engineer", "ml_platform", "data_engineer", "data_scientist", "research"):
        return "data_ml"
    text = f"{p.get('title') or ''} {p.get('department') or ''}"
    if DATA_ML_WORDS.search(p.get("title") or ""):
        return "data_ml"
    if ENG_WORDS.search(text) or re.search(r"\bengineering\b", text, re.I):
        return "engineering"
    return "other"


@dataclass
class CompanySignals:
    fresh_roles: list = field(default_factory=list)     # qualifying open roles, newest first
    stale_roles: list = field(default_factory=list)     # qualifying open roles older than 30 days
    reposts: list = field(default_factory=list)
    bursts: list = field(default_factory=list)
    manual: list = field(default_factory=list)          # manual signals within 30 days
    de_without_ml: int = 0                               # data engineer roles ignored (no ML role open)

    @property
    def has_any(self) -> bool:
        return bool(self.fresh_roles or self.reposts or self.bursts or self.manual)


def compute(postings: list[dict], run_date: date, manual: list[dict] | None = None) -> CompanySignals:
    """postings: every posting row for one company (open and closed), each already carrying
    role_family, seniority, places and the effective publish dates. Only postings inside
    Northbeam's geography for this run date are considered."""
    cutoff = run_date - timedelta(days=config.SIGNAL_MAX_AGE_DAYS)
    sig = CompanySignals()

    in_geo = [p for p in postings if config.in_geography(p.get("location"), run_date)]
    for p in in_geo:
        p["_first"] = to_date(p.get("first_published"))
        p["_latest"] = to_date(p.get("latest_published")) or p["_first"]

    open_ml = any(p["status"] == "open" and p.get("places") and is_ml(p.get("role_family")) for p in in_geo)

    # --- qualifying open roles, with the data-engineer rule applied
    for p in in_geo:
        if p["status"] != "open" or not p.get("places"):
            continue
        if p.get("role_family") == "data_engineer" and not open_ml:
            sig.de_without_ml += 1
            continue
        if p["_latest"] and p["_latest"] >= cutoff:
            sig.fresh_roles.append(p)
        else:
            sig.stale_roles.append(p)
    sig.fresh_roles.sort(key=lambda p: (is_ml(p.get("role_family")),
                                        SENIORITY_RANK.get(p.get("seniority"), 0),
                                        p["_latest"] or date.min), reverse=True)

    # --- reposts (only for roles Northbeam places: the newer post must qualify)
    seen = set()
    for p in sig.fresh_roles:
        # (a) the same job id was re-published 21+ days after it first went up
        if p["_first"] and p["_latest"] and (p["_latest"] - p["_first"]).days >= config.REPOST_MIN_GAP_DAYS:
            sig.reposts.append({"title": p["title"], "first": p["_first"], "again": p["_latest"],
                                "gap": (p["_latest"] - p["_first"]).days, "url": p.get("url")})
            seen.add(normalise_title(p["title"]))
    by_title = defaultdict(list)
    for p in in_geo:
        if p["_first"]:
            by_title[normalise_title(p["title"])].append(p)
    for p in sig.fresh_roles:
        key = normalise_title(p["title"])
        if key in seen or not key:
            continue
        earlier = [q for q in by_title[key]
                   if q is not p and q["_first"] and p["_latest"]
                   and (p["_latest"] - q["_first"]).days >= config.REPOST_MIN_GAP_DAYS]
        if earlier:
            first = min(q["_first"] for q in earlier)
            sig.reposts.append({"title": p["title"], "first": first, "again": p["_latest"],
                                "gap": (p["_latest"] - first).days, "url": p.get("url")})
            seen.add(key)

    # --- bursts: 4+ roles in one function published within the last 30 days (open or since closed)
    counts = defaultdict(list)
    for p in in_geo:
        if p["_latest"] and cutoff <= p["_latest"] <= run_date:
            fn = function_of(p)
            if fn in config.BURST_FUNCTIONS:
                counts[fn].append(p)
    for fn, ps in counts.items():
        if len(ps) >= config.BURST_MIN_ROLES:
            sig.bursts.append({"function": fn, "count": len(ps),
                               "since": min(p["_latest"] for p in ps),
                               "latest": max(p["_latest"] for p in ps),
                               "url": max(ps, key=lambda p: p["_latest"]).get("url")})

    # --- manual signals within 30 days (future-dated rows are ignored)
    for m in manual or []:
        if cutoff <= m["date"] <= run_date:
            sig.manual.append(m)
    sig.manual.sort(key=lambda m: m["date"], reverse=True)
    return sig
