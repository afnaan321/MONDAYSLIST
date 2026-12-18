"""Load the human-maintained inputs: the seed list and the manual signals file.

data/seed_companies.csv  one row per target company. Columns:
    name, hq, industry, stage_hint, headcount, ats_hints, contact_name, contact_title, contact_source
    - ats_hints: optional, e.g. "ashby:tem" or "greenhouse:flohealth;lever:acme"
    - headcount: optional number from a public source; blank means "not checked yet"
    - contact_*: optional, a named hiring manager from a public source

data/manual_signals.csv  signals a researcher found by hand (funding, new leaders,
    roles on careers sites the pipeline cannot read). Columns:
    company, signal, date (YYYY-MM-DD), source_url, kind (open_role | other_signal)
"""
from __future__ import annotations

import csv
from datetime import date
from pathlib import Path

from .db import ROOT

SEED_PATH = ROOT / "data" / "seed_companies.csv"
MANUAL_SIGNALS_PATH = ROOT / "data" / "manual_signals.csv"


def _clean(v) -> str:
    return (v or "").strip()


def _int_or_none(v) -> int | None:
    v = _clean(v).replace(",", "")
    try:
        return int(float(v)) if v else None
    except ValueError:
        return None


def load_seed(path: Path = SEED_PATH) -> list[dict]:
    rows, seen = [], set()
    with open(path, newline="", encoding="utf-8-sig") as f:   # utf-8-sig: tolerate Excel's BOM
        for r in csv.DictReader(f):
            name = _clean(r.get("name"))
            if not name or name.lower() in seen:
                continue                                       # skip blanks and duplicate names
            seen.add(name.lower())
            rows.append({
                "name": name,
                "hq": _clean(r.get("hq")),
                "industry": _clean(r.get("industry")).lower(),
                "stage": _clean(r.get("stage_hint")),
                "headcount": _int_or_none(r.get("headcount")),
                "ats_hints": _clean(r.get("ats_hints")),
                "contact_name": _clean(r.get("contact_name")),
                "contact_title": _clean(r.get("contact_title")),
                "contact_source": _clean(r.get("contact_source")),
            })
    return rows


def load_manual_signals(path: Path = MANUAL_SIGNALS_PATH) -> dict[str, list[dict]]:
    """Returns {company name lowercased: [signal, ...]}. Rows with a bad date are skipped, not guessed."""
    out: dict[str, list[dict]] = {}
    if not Path(path).exists():
        return out
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            company, signal = _clean(r.get("company")), _clean(r.get("signal"))
            try:
                d = date.fromisoformat(_clean(r.get("date")))
            except ValueError:
                print(f"  ! manual_signals.csv: skipped '{company}' (date must be YYYY-MM-DD)")
                continue
            kind = _clean(r.get("kind")) or "other_signal"
            if not company or not signal or kind not in ("open_role", "other_signal"):
                print("  ! manual_signals.csv: skipped a row with a missing company/signal or unknown kind")
                continue
            out.setdefault(company.lower(), []).append(
                {"signal": signal, "date": d, "url": _clean(r.get("source_url")), "kind": kind})
    return out
