"""Northbeam's rules, taken from the launch brief and the launch call notes.

Where the two documents differ, the call notes win (they are more recent).
Every rule the recruiter might want to change lives in this one file.
"""
from __future__ import annotations

import os
from datetime import date, timedelta

AGENCY_ID = "northbeam"           # every row in the database is scoped to an agency
OWNER_NAME = "Alex"

# ---------------------------------------------------------------- geography
# Call notes: UK first, London and Manchester. US limited to New York and Boston,
# and only from week 3 of the pilot.
PILOT_START = date(2026, 12, 3)   # Thu 3 Dec 2026; first Monday list is Mon 7 Dec (week 1)
US_FROM_WEEK = 3
UK_CITIES = ("london", "manchester")
US_CITIES = ("new york", "nyc", "brooklyn", "manhattan", "boston")

# ---------------------------------------------------------------- protected clients
# Call notes: off limits for 12 months after the last fee. The brief gives months
# only, so the last day of that month is used (the cautious reading).
# Copperline's date is an open item for Alex to confirm.
PROTECTED_CLIENTS = {
    "orbit freight": date(2026, 3, 31),
    "copperline": date(2026, 6, 30),
    "halden bank": date(2025, 9, 30),
}
PROTECTION_MONTHS = 12

# ---------------------------------------------------------------- company fit
INDUSTRIES = ("fintech", "healthtech", "b2b_saas")
STAGES = ("Series A", "Series B", "Series C")
MIN_HEADCOUNT = 30                # call notes: "nothing under 30 staff"
MAX_HEADCOUNT = 500               # intake form
CTO_BELOW_HEADCOUNT = 100         # intake form: CTO is the decision maker under 100 staff

# ---------------------------------------------------------------- signals
SIGNAL_MAX_AGE_DAYS = 30          # older signals do not count
REPOST_MIN_GAP_DAYS = 21          # same role posted again 21+ days apart
BURST_MIN_ROLES = 4               # 4+ roles in one function ...
BURST_WINDOW_DAYS = 30            # ... within 30 days
BURST_FUNCTIONS = ("engineering", "data_ml")   # functions that matter to Northbeam

TOP_N = 20

# ---------------------------------------------------------------- model and spend
MODEL = os.environ.get("MONDAY_MODEL", "claude-opus-5-5")
MAX_SPEND_PER_RUN_USD = float(os.environ.get("MONDAY_MAX_SPEND", "5.00"))

# ---------------------------------------------------------------- Exa (public news; free tier, personal key)
# Free tier: $10 of credits a month. A weekly news pass over ~150 companies costs about
# $1 to $2 on "auto"; re-runs on the same date are free (cached).
EXA_SEARCH_TYPE = os.environ.get("MONDAY_EXA_TYPE", "auto")
MAX_EXA_SPEND_PER_RUN_USD = float(os.environ.get("MONDAY_EXA_MAX_SPEND", "2.50"))
NEWS_RESULTS_PER_COMPANY = 5      # Exa results asked for, per company
NEWS_ARTICLES_TO_READ = 3         # at most this many articles per company go to the model
NEWS_TEXT_CHARS = 1500            # characters of each article sent to the model
NEWS_KINDS_THAT_COUNT = ("funding", "leader_hire", "expansion")   # become "other signal"
NEWS_KINDS_TO_WARN = ("layoffs", "acquired")                      # become a "check first" note


def pilot_week(run_date: date) -> int:
    """Pilot weeks follow the Monday lists: week 1 is w/c Mon 7 Dec, week 3 is w/c Mon 21 Dec."""
    first_monday = PILOT_START + timedelta(days=(7 - PILOT_START.weekday()) % 7)
    return max(1, (run_date - first_monday).days // 7 + 1)


def us_in_scope(run_date: date) -> bool:
    return pilot_week(run_date) >= US_FROM_WEEK


def target_cities(run_date: date) -> tuple[str, ...]:
    return UK_CITIES + (US_CITIES if us_in_scope(run_date) else ())


def in_geography(location: str | None, run_date: date) -> bool:
    loc = (location or "").lower()
    return any(city in loc for city in target_cities(run_date))


def protected_until(company: str) -> date | None:
    last_fee = PROTECTED_CLIENTS.get(company.strip().lower())
    if not last_fee:
        return None
    year = last_fee.year + PROTECTION_MONTHS // 12
    # Clamp the day so 31 March + 12 months never lands on an invalid date.
    day = min(last_fee.day, 28) if last_fee.month == 2 else last_fee.day
    return date(year, last_fee.month, day)


def is_protected(company: str, run_date: date) -> bool:
    until = protected_until(company)
    return bool(until and run_date <= until)
