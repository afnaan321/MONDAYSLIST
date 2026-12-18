"""Build and check the seed list from public funding news (Exa search + the model).

Method (brief B1, "document the method"):
  1. Exa news searches for recent Series A, B and C rounds: one query per place x industry x
     round (London, Manchester, UK x fintech, healthtech, B2B SaaS x Series A, B, C = 27
     queries; New York and Boston are added with --include-us), published in the last
     24 months. Every search is cached, so running this twice on the same day is free.
  2. The model reads each article (title and the first 1,200 characters) and lists every
     funding round it reports: company, HQ city, industry, round, date, amount and, if the
     article states it, headcount. Nothing is filled in from outside the article.
  3. Code keeps the rounds that fit Northbeam (fintech, healthtech or B2B SaaS; Series A to C;
     HQ in London or Manchester, or New York and Boston with --include-us; stated headcount,
     if any, between 30 and 500), merges duplicates (the latest round wins) and compares
     them with data/seed_companies.csv.
  4. Output: data/seed_candidates.csv, one row per company with its source URL and a status:
       new                     not in the seed list yet
       in_seed                 already in the seed list; the round is a public source for its stage
       in_seed_stage_differs   in the seed list with a different stage: a human should check
     --merge then (a) appends the "new" rows to data/seed_companies.csv and (b) fills the
     stage_source column of "in_seed" rows that have none. A stage that differs is never
     changed automatically. A timestamped backup of the seed file is written first.

With no ANTHROPIC_API_KEY (or --no-llm), step 2 is done by headline rules instead of the
model: only single-company headlines such as "Acme raises $20M Series B" are read.

Usage (from the project folder; needs EXA_API_KEY; ANTHROPIC_API_KEY is optional):
    python -m monday.seed_builder --dry-run       # show the queries and the cost ceiling, spend nothing
    python -m monday.seed_builder                 # write data/seed_candidates.csv
    python -m monday.seed_builder --merge         # and update data/seed_companies.csv
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from . import classify, config, exa, progress
from .classify import cost_usd
from .db import ROOT, connect
from .seed import SEED_PATH, load_seed

A = config.AGENCY_ID
PROMPT_VERSION = "seed-v1"
CANDIDATES_PATH = ROOT / "data" / "seed_candidates.csv"
ARTICLE_CHARS = 1200
BATCH = 8                                          # articles per model call

PLACES_UK = ("London", "Manchester", "UK")
PLACES_US = ("New York", "Boston")
INDUSTRY_WORDS = {"fintech": "fintech", "healthtech": "healthtech or digital health", "b2b_saas": "B2B SaaS"}
ROUNDS = ("Series A", "Series B", "Series C")
SEED_COLUMNS = ["name", "hq", "industry", "stage_hint", "headcount", "ats_hints",
                "contact_name", "contact_title", "contact_source", "stage_source"]

Industry = Literal["fintech", "healthtech", "b2b_saas", "other"]
Round = Literal["Pre-seed", "Seed", "Series A", "Series B", "Series C", "Series D or later", "Other", "Not stated"]


class Raise(BaseModel):
    article: int
    company: str
    hq_city: str
    hq_country: str
    industry: Industry
    round: Round
    round_date: str
    amount: str
    headcount: str
    what_they_do: str


class RaiseBatch(BaseModel):
    items: list[Raise]


SYSTEM = """You read startup funding news for a recruitment agency. List every funding round the articles report, using only facts stated in the articles.

Return one item for each company whose funding round an article reports. An article can report several rounds (weekly round-ups) or none. If an article reports no funding round, return nothing for it. Investor fund launches, acquisitions and grants are not funding rounds.

Fields:
- article: the number of the article the round comes from.
- company: the company that raised, as named in the article.
- hq_city and hq_country: where the company is headquartered, only if the article says so. Otherwise empty strings. Do not guess from the investors or the news site.
- industry: fintech (payments, lending, banking, insurance, wealth, accounting or finance software), healthtech (healthcare providers using software, digital health, medtech software, life-sciences software), b2b_saas (other software sold to businesses), or other (consumer apps, hardware, drug discovery, crypto tokens, anything else).
- round: as named in the article, or "Not stated".
- round_date: when the round was announced, as YYYY-MM-DD, only if the article states it. Otherwise an empty string.
- amount: as written, for example "$40M" or "£12 million". Empty if not stated.
- headcount: the number of employees, as digits, only if the article states it. Otherwise an empty string.
- what_they_do: at most 12 words on what the company sells."""


# ---------------------------------------------------------------- searches
def queries(include_us: bool) -> list[str]:
    places = PLACES_UK + (PLACES_US if include_us else ())
    return [f"{place} {words} startup raises {rnd} funding round"
            for place in places for words in INDUSTRY_WORDS.values() for rnd in ROUNDS]


def search_jobs(run_day: date, months: int, per_query: int, include_us: bool) -> list[tuple[str, dict]]:
    start = run_day - timedelta(days=int(months * 30.44))
    return [(f"seed:{q}", exa.build_params(q, num_results=per_query, category="news", start=start, end=run_day,
                                           search_type=config.EXA_SEARCH_TYPE, text_chars=ARTICLE_CHARS))
            for q in queries(include_us)]


def collect_articles(responses: dict) -> list[dict]:
    """Every result once (by URL), with its date and the start of its text."""
    out, seen = [], set()
    for resp in responses.values():
        for r in resp.get("results") or []:
            url = (r.get("url") or "").strip()
            if not url or url in seen:
                continue
            seen.add(url)
            out.append({"url": url, "title": r.get("title") or "", "published": exa.result_day(r),
                        "text": " ".join((r.get("text") or "").split())[:ARTICLE_CHARS]})
    out.sort(key=lambda a: a["url"])              # stable batches, so re-runs hit the cache
    return out


# ---------------------------------------------------------------- reading without a model
# Used when no model is available. It only reads headlines shaped like "<Company> raises
# <amount> <round>", which is how single-company funding news is written. Round-ups and
# anything unclear are skipped, and every row still goes to a human in seed_candidates.csv.
RX_RAISE = re.compile(r"^(?P<co>.+?)\s+(?:raises?|raised|secures?|secured|lands?|landed|bags?|bagged|closes?|closed|"
                      r"nets?|netted|announces?|completes?|gets?|snags?)\b(?P<rest>.*)$", re.I)
RX_FUNDING_WORDS = re.compile(r"\b(funding|round|series [a-e]|seed|investment|backing|financing)\b|[$£€]\s?\d", re.I)
RX_SERIES = re.compile(r"\bseries\s+([a-e])\b", re.I)
RX_SEED_ROUND = re.compile(r"\b(pre-?seed|seed)\b", re.I)
RX_AMOUNT = re.compile(r"[$£€]\s?\d[\d.,]*\s?(?:m|mn|million|bn|billion|k)?\b", re.I)
RX_HEADCOUNT = re.compile(r"\b(\d{2,4})\s+(?:employees|staff|people|team members|strong team)\b", re.I)
CITY_NAMES = {"london": "London", "manchester": "Manchester", "new york": "New York", "boston": "Boston"}
INDUSTRY_WORDS_RX = {
    "fintech": re.compile(r"\b(fintech|payments?|banking|bank|lending|loans?|credit|insurtech|insurance|wealth|"
                          r"accounting|finance teams?|financial|treasury|fraud|regtech|invoic\w+|spend management)\b", re.I),
    "healthtech": re.compile(r"\b(healthtech|health ?care|health|clinical|clinicians?|clinics?|patients?|nhs|medical|"
                             r"medtech|digital health|care homes?|dental|therapy|mental health)\b", re.I),
    "b2b_saas": re.compile(r"\b(saas|b2b|enterprise|software|platform for (businesses|teams|companies|enterprises)|"
                           r"workflows?|automation|developer tools?|devtools|ai platform|data platform|"
                           r"for (businesses|companies|teams|enterprises))\b", re.I),
    "other": re.compile(r"\b(consumer|shoppers|gamers|dating|hardware|robot\w*|drug discovery|biotech|therapeutics|"
                        r"crypto|token|blockchain|web3|satellite|battery|ev charging|food|fashion|beauty)\b", re.I),
}


def _company_from(prefix: str) -> str:
    """'London-based payments startup Acme Pay' -> 'Acme Pay' (the trailing run of capitalised words)."""
    tokens = [t for t in prefix.replace("\u2019", "'").split() if t]
    keep = []
    for t in reversed(tokens):
        if (t[:1].isupper() or t[:1].isdigit() or t in ("&", "and")) and not t.endswith("'s") and "-based" not in t.lower():
            keep.insert(0, t)
            if len(keep) == 4:
                break
        else:
            break
    while keep and keep[0] in ("&", "and"):
        keep.pop(0)
    return " ".join(keep).strip(" ,:;'\"")


def _city_from(text: str) -> str:
    low = text.lower()
    for key, name in CITY_NAMES.items():
        if re.search(rf"\b{key}[- ]based\b|\bbased in {key}\b|\b{key}-headquartered\b|\bheadquartered in {key}\b", low):
            return name
    for key, name in CITY_NAMES.items():
        if re.search(rf"\b{key}\b", low[:200]):         # a city in the headline or opening words
            return name
    return ""


def _industry_from(text: str) -> str:
    scores = {k: len(rx.findall(text)) for k, rx in INDUSTRY_WORDS_RX.items()}
    best = max(scores, key=lambda k: scores[k])
    return best if scores[best] > 0 else "other"


def extract_rules(batch: list[dict]) -> list[dict]:
    """Same item shape as the model's RaiseBatch, from headline rules."""
    items = []
    for i, a in enumerate(batch, 1):
        head = " ".join((a["title"] or "").split())
        m = RX_RAISE.match(head)
        if not m or not RX_FUNDING_WORDS.search(m.group("rest") + " " + a["text"][:200]):
            continue
        company = _company_from(m.group("co"))
        if not company:
            continue
        lead = f"{head}. {a['text'][:600]}"
        series = RX_SERIES.search(head) or RX_SERIES.search(a["text"][:400])
        rnd = f"Series {series.group(1).upper()}" if series else ("Seed" if RX_SEED_ROUND.search(head) else "Not stated")
        amount = RX_AMOUNT.search(head) or RX_AMOUNT.search(a["text"][:400])
        hc = RX_HEADCOUNT.search(a["text"])
        items.append({"article": i, "company": company, "hq_city": _city_from(lead), "hq_country": "",
                      "industry": _industry_from(lead), "round": rnd, "round_date": "",
                      "amount": amount.group(0).strip() if amount else "", "headcount": hc.group(1) if hc else "",
                      "what_they_do": ""})
    return items


# ---------------------------------------------------------------- model
def model_input(batch: list[dict]) -> str:
    parts = []
    for i, a in enumerate(batch, 1):
        pub = a["published"].isoformat() if a["published"] else "not given"
        parts.append(f"Article {i}\nTitle: {a['title']}\nPublished: {pub}\nURL: {a['url']}\nText: {a['text']}")
    return "\n\n".join(parts)


def read_batch(client, batch: list[dict], model: str) -> dict:
    resp = client.messages.parse(
        model=model,
        max_tokens=6000,
        system=SYSTEM,
        output_config={"effort": "low"},
        messages=[{"role": "user", "content": model_input(batch)}],
        output_format=RaiseBatch,
    )
    read = resp.parsed_output
    items = [] if (resp.stop_reason == "refusal" or read is None) else [i.model_dump() for i in read.items]
    return {"items": items, "input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens,
            "cost_usd": cost_usd(model, resp.usage.input_tokens, resp.usage.output_tokens)}


def read_all(conn, client, articles: list[dict], model: str, max_spend: float, workers: int = 4) -> tuple[list, dict]:
    """[(article, item), ...] for every round found, reusing cached readings."""
    stats = {"batches": 0, "cached": 0, "model_calls": 0, "errors": 0, "skipped_budget": 0, "spend_usd": 0.0}
    batches = [articles[i:i + BATCH] for i in range(0, len(articles), BATCH)]
    stats["batches"] = len(batches)
    found, todo = [], []
    if client is None:                             # no model: headline rules, free and instant
        for b in batches:
            found += pair(b, extract_rules(b))
        stats["read_by"] = "rules"
        return found, stats
    for b in batches:
        h = hashlib.sha256(f"{model}|{PROMPT_VERSION}|{model_input(b)}".encode("utf-8")).hexdigest()
        row = conn.execute("SELECT output FROM news_reads WHERE agency_id=? AND read_hash=?", (A, h)).fetchone()
        if row is not None:
            stats["cached"] += 1
            found += pair(b, json.loads(row["output"]))
        else:
            todo.append((b, h))

    import anthropic
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for begin in range(0, len(todo), max(1, workers)):
            if stats["spend_usd"] >= max_spend:
                stats["skipped_budget"] = len(todo) - begin
                break
            chunk = todo[begin:begin + max(1, workers)]
            futures = {pool.submit(read_batch, client, b, model): (b, h) for b, h in chunk}
            fatal = False
            for fut in as_completed(futures):
                b, h = futures[fut]
                try:
                    res = fut.result()
                except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
                    print(f"Model unavailable ({type(e).__name__}): check ANTHROPIC_API_KEY")
                    stats["errors"] += 1
                    fatal = True
                    continue
                except Exception as e:  # noqa: BLE001 - skip this batch; it is retried next time
                    stats["errors"] += 1
                    print(f"  ! a batch failed: {type(e).__name__}: {str(e)[:120]}")
                    continue
                conn.execute(
                    """INSERT OR REPLACE INTO news_reads (agency_id, read_hash, company, output, input_tokens,
                           output_tokens, cost_usd, created_at) VALUES (?,?,?,?,?,?,?,?)""",
                    (A, h, "(seed builder)", json.dumps(res["items"]), res["input_tokens"], res["output_tokens"],
                     res["cost_usd"], datetime.now(timezone.utc).isoformat()))
                found += pair(b, res["items"])
                stats["model_calls"] += 1
                stats["spend_usd"] += res["cost_usd"]
            conn.commit()
            done = begin + len(chunk)
            if done % 20 < max(1, workers):
                print(f"  ...{done}/{len(todo)} batches read (${stats['spend_usd']:.3f})")
            if fatal:
                stats["skipped_budget"] = len(todo) - done
                break
    stats["spend_usd"] = round(stats["spend_usd"], 4)
    return found, stats


def pair(batch: list[dict], items: list[dict]) -> list[tuple[dict, dict]]:
    out = []
    for it in items:
        idx = int(it.get("article") or 0) - 1
        if 0 <= idx < len(batch):
            out.append((batch[idx], it))
    return out


# ---------------------------------------------------------------- rules
SUFFIXES = re.compile(r"\b(ltd|limited|inc|plc|llc|gmbh|corp|corporation|co|group|holdings)\b\.?", re.I)


def norm_name(name: str) -> str:
    n = SUFFIXES.sub(" ", (name or "").lower())
    n = re.sub(r"[^a-z0-9]+", " ", n)
    return " ".join(n.split())


def _day(s: str) -> date | None:
    try:
        return date.fromisoformat((s or "").strip()[:10])
    except ValueError:
        return None


def _int(s: str) -> int | None:
    digits = re.sub(r"[^\d]", "", s or "")
    return int(digits) if digits else None


def fits(item: dict, include_us: bool) -> str:
    """'' if the round fits Northbeam, otherwise the reason it was dropped."""
    if not (item.get("company") or "").strip():
        return "no company name"
    if item.get("industry") not in config.INDUSTRIES:
        return "industry"
    if item.get("round") not in ROUNDS:
        return "round"
    cities = config.UK_CITIES + (config.US_CITIES if include_us else ())
    city = (item.get("hq_city") or "").lower()
    if not city or not any(c in city for c in cities):
        return "hq not in target cities (or not stated)"
    hc = _int(item.get("headcount") or "")
    if hc is not None and not (config.MIN_HEADCOUNT <= hc <= config.MAX_HEADCOUNT):
        return "stated headcount outside 30 to 500"
    return ""


def candidates(found: list[tuple[dict, dict]], include_us: bool) -> tuple[dict, dict]:
    """{normalised name: best row}, {drop reason: count}. The latest round wins."""
    best: dict[str, dict] = {}
    dropped: dict[str, int] = {}
    for art, it in found:
        why = fits(it, include_us)
        if why:
            dropped[why] = dropped.get(why, 0) + 1
            continue
        when = _day(it.get("round_date") or "") or art["published"]
        row = {"name": it["company"].strip(), "hq": it["hq_city"].strip().title(), "industry": it["industry"],
               "stage_hint": it["round"], "headcount": _int(it.get("headcount") or "") or "",
               "round_date": when.isoformat() if when else "", "amount": (it.get("amount") or "").strip(),
               "what_they_do": (it.get("what_they_do") or "").strip(), "source_url": art["url"]}
        key = norm_name(row["name"])
        if not key:
            continue
        old = best.get(key)
        if old is None or (row["round_date"] or "") > (old["round_date"] or ""):
            best[key] = row
    return best, dropped


def compare_with_seed(best: dict, seed_rows: list[dict]) -> list[dict]:
    seed_by = {norm_name(r["name"]): r for r in seed_rows}
    out = []
    for key, row in sorted(best.items(), key=lambda kv: kv[1]["name"].lower()):
        s = seed_by.get(key)
        if s is None:
            status, note = "new", ""
        elif (s.get("stage") or "") and s["stage"] != row["stage_hint"]:
            status = "in_seed_stage_differs"
            note = f"seed list says {s['stage']}; news says {row['stage_hint']} ({row['round_date']})"
        else:
            status, note = "in_seed", ""
        out.append({"status": status, **row, "seed_name": s["name"] if s else "", "note": note})
    return out


# ---------------------------------------------------------------- files
CANDIDATE_COLUMNS = ["status", "name", "hq", "industry", "stage_hint", "headcount", "round_date", "amount",
                     "what_they_do", "source_url", "seed_name", "note"]


def write_candidates(rows: list[dict], path: Path = CANDIDATES_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CANDIDATE_COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def merge_into_seed(rows: list[dict], path: Path = SEED_PATH) -> dict:
    """Append new companies and fill blank stage_source cells. Never changes a stage. Backup first."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        existing = list(reader)
    for col in SEED_COLUMNS:
        if col not in fieldnames:
            fieldnames.append(col)
    by_name = {norm_name(r.get("name", "")): r for r in existing}
    added = sourced = 0
    for c in rows:
        key = norm_name(c["name"])
        if c["status"] == "new" and key not in by_name:
            new = {k: "" for k in fieldnames}
            new.update({"name": c["name"], "hq": c["hq"], "industry": c["industry"], "stage_hint": c["stage_hint"],
                        "headcount": c["headcount"], "stage_source": c["source_url"]})
            existing.append(new)
            by_name[key] = new
            added += 1
        elif c["status"] == "in_seed" and key in by_name and not (by_name[key].get("stage_source") or "").strip():
            by_name[key]["stage_source"] = c["source_url"]
            sourced += 1
    backup = path.with_name(f"{path.stem}.backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}{path.suffix}")
    shutil.copyfile(path, backup)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for r in existing:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in fieldnames})
    return {"added": added, "sourced": sourced, "backup": str(backup)}


def last_refresh(conn) -> datetime | None:
    """When the seed builder last bought a search (UTC), or None if it never ran.
    The review page's one-command start uses this to refresh the seed list once a week."""
    row = conn.execute("SELECT MAX(created_at) AS t FROM exa_searches WHERE agency_id=? AND purpose LIKE 'seed:%'",
                       (A,)).fetchone()
    if not row or not row["t"]:
        return None
    try:
        t = datetime.fromisoformat(row["t"])
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- command line
def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(errors="replace")
    except AttributeError:
        pass
    ap = argparse.ArgumentParser(description="Build or check the seed list from public funding news")
    ap.add_argument("--months", type=int, default=24, help="how far back to look for rounds (default 24)")
    ap.add_argument("--per-query", type=int, default=25, help="Exa results per query (default 25, max 100)")
    ap.add_argument("--include-us", action="store_true", help="add New York and Boston queries")
    ap.add_argument("--model", default=config.MODEL)
    ap.add_argument("--max-spend", type=float, default=3.00, help="US$ cap for model calls (default 3.00)")
    ap.add_argument("--max-exa-spend", type=float, default=3.00, help="US$ cap for new Exa searches (default 3.00)")
    ap.add_argument("--date", help="treat this as today, YYYY-MM-DD (default: today)")
    ap.add_argument("--merge", action="store_true", help="update data/seed_companies.csv (a backup is kept)")
    ap.add_argument("--dry-run", action="store_true", help="print the queries and cost ceiling, spend nothing")
    ap.add_argument("--no-llm", action="store_true", help="read the articles with rules even if a model key is set")
    args = ap.parse_args(argv)

    try:
        today = date.fromisoformat(args.date) if args.date else date.today()
    except ValueError:
        print("--date must look like 2026-12-18")
        return 2
    per_query = max(1, min(100, args.per_query))
    jobs = search_jobs(today, args.months, per_query, args.include_us)
    exa_ceiling = sum(exa.estimate_cost(p, per_query) for _, p in jobs)
    print(f"{len(jobs)} Exa news searches, {per_query} results each, rounds since "
          f"{(today - timedelta(days=int(args.months * 30.44))).isoformat()}.")
    print(f"Exa cost ceiling ${exa_ceiling:.2f} (cached searches are free); model cap ${args.max_spend:.2f}.")
    if args.dry_run:
        for _, p in jobs:
            print("  -", p["query"])
        return 0

    key = exa.api_key()
    if not key:
        print("EXA_API_KEY is not set. In PowerShell:  $env:EXA_API_KEY = \"your key\"")
        return 2
    client = None
    if args.no_llm or not classify.model_key_present():
        print("No model: reading the articles with headline rules (no model spend).")
    else:
        try:
            client = classify.make_client()
        except Exception as e:  # noqa: BLE001
            print(f"Model client could not start ({type(e).__name__}: {e}). Using headline rules instead.")

    conn = connect()
    try:
        budget = exa.ExaBudget(args.max_exa_spend)
        print("Searching...")
        responses = exa.search_many(conn, A, jobs, budget, exa.make_searcher(key))
        es = budget.summary()
        print(f"Exa: {es['searches']} new searches (${es['spend_usd']:.3f}), {es['cached']} cached, {es['failed']} failed")
        if es["stopped"]:
            print(f"  Exa stopped: {es['stopped']}")
        articles = collect_articles(responses)
        print(f"{len(articles)} unique articles. Reading them...")
        progress.detail(f"Reading {len(articles)} funding articles")
        found, ms = read_all(conn, client, articles, args.model, args.max_spend)
    finally:
        conn.close()
    if ms.get("read_by") == "rules":
        print(f"Read {len(articles)} articles with headline rules (no model)")
    else:
        print(f"Model: {ms['model_calls']} calls (${ms['spend_usd']:.3f}), {ms['cached']} cached batches, "
              f"{ms['errors']} errors, {ms['skipped_budget']} skipped by the cap")

    best, dropped = candidates(found, args.include_us)
    rows = compare_with_seed(best, load_seed())
    write_candidates(rows)
    counts = {s: sum(1 for r in rows if r["status"] == s) for s in ("new", "in_seed", "in_seed_stage_differs")}
    print(f"\n{len(found)} rounds found; {len(best)} companies fit Northbeam: {counts}")
    if dropped:
        print("Dropped: " + ", ".join(f"{k} {v}" for k, v in sorted(dropped.items(), key=lambda kv: -kv[1])))
    print(f"Wrote {CANDIDATES_PATH}")
    for r in rows:
        if r["status"] == "in_seed_stage_differs":
            print(f"  check stage: {r['seed_name']}: {r['note']}  {r['source_url']}")

    if args.merge:
        try:
            m = merge_into_seed(rows)
        except PermissionError:
            print("Could not write data/seed_companies.csv: close it in Excel and run again with --merge.")
            return 1
        print(f"Seed list updated: {m['added']} companies added, {m['sourced']} stages given a source. "
              f"Backup: {m['backup']}")
        progress.detail(f"{m['added']} new companies added to the seed list")
    else:
        print("Review the file, then run again with --merge to add the new companies (no extra cost: all cached).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
