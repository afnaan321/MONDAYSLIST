"""Part A0 helper: recent senior ML roles at seed companies, in Northbeam's cities.

Usage (from D:\\Mondaylist):
    python a0_shortlist.py out\\postings.jsonl

Keyword rules only. It is a research aid to find candidates; every account
still gets checked by hand (open the URL, confirm the date, find the contact).
"""
import csv
import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

ML = re.compile(r"\b(machine learning|ml|mlops|ai|deep learning)\b", re.I)
ENG = re.compile(r"\b(engineer|engineering)\b", re.I)
SENIOR = re.compile(r"\b(senior|sr\.?|staff|principal|lead)\b", re.I)
EXCLUDE = re.compile(r"\b(head of|director|vp|vice president|chief|intern|graduate|junior|manager|recruit|talent)\b", re.I)
DATA_ENG = re.compile(r"\bdata engineer", re.I)
CITIES = re.compile(r"london|manchester", re.I)   # US (NY, Boston) only counts from week 3


def parse_date(s):
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def main(path):
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=30)
    by_co = defaultdict(list)
    for line in open(path, encoding="utf-8"):
        j = json.loads(line)
        title, loc = j["title"], j.get("location") or ""
        if not CITIES.search(loc) or EXCLUDE.search(title):
            continue
        ml = bool(ML.search(title) and ENG.search(title))
        de = bool(DATA_ENG.search(title))
        if not (ml or de):
            continue
        pub = parse_date(j.get("first_published"))
        j["_days_old"] = (now - pub).days if pub else None
        j["_recent"] = bool(pub and pub >= cutoff)
        j["_ml"], j["_senior"] = ml, bool(SENIOR.search(title))
        by_co[j["company"]].append(j)

    rows = []
    for co, jobs in by_co.items():
        if not any(x["_ml"] for x in jobs):
            continue  # a data engineer role only counts if an ML role is also open
        recent_ml = [x for x in jobs if x["_ml"] and x["_recent"]]
        for x in sorted(jobs, key=lambda x: x["_days_old"] if x["_days_old"] is not None else 9999):
            rows.append({
                "company": co, "recent_ml_roles": len(recent_ml), "title": x["title"],
                "senior": "yes" if x["_senior"] else "no", "location": x["location"],
                "first_published": (x.get("first_published") or "")[:10],
                "days_old": x["_days_old"], "within_30_days": "yes" if x["_recent"] else "no",
                "url": x["url"],
            })
    rows.sort(key=lambda r: (-r["recent_ml_roles"], r["company"], r["days_old"] if r["days_old"] is not None else 9999))

    out = "out/a0_shortlist.csv"
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["company"])
        w.writeheader()
        w.writerows(rows)

    print(f"Companies with a senior-looking ML role in London/Manchester: {len({r['company'] for r in rows})}")
    print(f"Full list saved to {out}\n")
    for r in rows:
        if r["within_30_days"] == "yes" and r["senior"] == "yes":
            print(f"{r['company']:<22} {r['title'][:55]:<55} {r['first_published']} ({r['days_old']}d)  {r['url']}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "out/postings.jsonl")
