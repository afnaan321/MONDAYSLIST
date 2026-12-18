"""Make the sheet you label by hand (brief B3).

Usage (after at least one weekly run):
    python -m evals.make_label_sheet            # writes evals/labels.csv with 80 postings
    python -m evals.make_label_sheet --n 100

Sampling: postings in Northbeam's cities whose title passes the free prefilter
(the pool the model actually sees). Half are ones the keyword rule calls a yes and
half it calls a no, so both precision and recall get tested on enough examples.
Random but repeatable (fixed seed).

How to label: open evals/labels.csv in Excel or a text editor and put, in the
`label` column, 1 if Northbeam places this role and 0 if not:
    1 = Senior, Staff or Principal ML Engineer, ML Platform Engineer, or Senior Data Engineer
    0 = anything else (junior/mid, Head of and above, data scientist, researcher, other engineering)
Judge the posting itself, using the URL if the title is unclear. Add a note when
you hesitate: those notes become the error-pattern write-up.

It never overwrites a sheet that already has labels (use --force to replace it).
"""
from __future__ import annotations

import argparse
import csv
import random
from datetime import date

from monday import classify, config
from monday.db import ROOT, connect

LABELS = ROOT / "evals" / "labels.csv"
FIELDS = ["ats", "ats_job_id", "company", "title", "department", "location", "url", "label", "notes"]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=80)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)

    if LABELS.exists() and not args.force:
        with open(LABELS, newline="", encoding="utf-8-sig") as f:
            if any((r.get("label") or "").strip() for r in csv.DictReader(f)):
                print(f"{LABELS} already has labels. Not overwriting (use --force to replace it).")
                return 1

    conn = connect()
    today = date.today()
    in_cities = lambda loc: any(c in (loc or "").lower() for c in config.UK_CITIES + config.US_CITIES)  # noqa: E731
    pool = [dict(r) for r in conn.execute("SELECT * FROM postings WHERE agency_id=?", (config.AGENCY_ID,))
            if in_cities(r["location"]) and classify.prefilter(r["title"])]
    conn.close()
    if not pool:
        print("No postings yet. Run `python -m monday.run` first.")
        return 1

    rng = random.Random(7)
    yes = [p for p in pool if classify.classify_keyword(p)["places"]]
    no = [p for p in pool if not classify.classify_keyword(p)["places"]]
    rng.shuffle(yes)
    rng.shuffle(no)
    half = args.n // 2
    sample = yes[:half] + no[:args.n - min(half, len(yes))]
    sample = sample[:args.n]
    rng.shuffle(sample)   # mixed order so the keyword guess is not obvious while labelling

    LABELS.parent.mkdir(parents=True, exist_ok=True)
    with open(LABELS, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for p in sample:
            w.writerow({k: p.get(k, "") for k in FIELDS if k not in ("label", "notes")} | {"label": "", "notes": ""})
    print(f"Wrote {len(sample)} postings to {LABELS} ({min(half, len(yes))} keyword-yes, {len(sample) - min(half, len(yes))} keyword-no).")
    print(f"Pool: {len(pool)} postings in Northbeam's cities that pass the prefilter. Sheet made {today}.")
    print("Now fill the `label` column with 1 or 0. At least 50 labelled rows are needed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
