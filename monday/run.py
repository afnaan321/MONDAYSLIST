"""The weekly run: fetch -> store -> classify -> news -> signals -> lists and ranking -> messages.

Usage (from the project folder):
    python -m monday.run                      # normal Monday run, dated today
    python -m monday.run --date 2026-12-14    # run as if it were that date
    python -m monday.run --no-llm             # rules and templates only, no model spend (also the default with no ANTHROPIC_API_KEY)
    python -m monday.run --skip-fetch         # re-rank from stored postings, no network
    python -m monday.run --max-spend 2.50     # stop model calls once a run has spent $2.50
    python -m monday.run --no-news            # skip the Exa news search (no EXA_API_KEY needed)
    python -m monday.run --max-exa-spend 1.00 # stop Exa searches once a run has spent $1.00

The news search runs whenever EXA_API_KEY is set. With no model (no ANTHROPIC_API_KEY, or
--no-llm) the articles are read by rules instead. --skip-fetch skips the job boards only.

Safe to run as often as you like:
  - postings are upserted, never duplicated; a vanished role is marked closed
  - a posting already classified is never sent to the model again
  - an Exa search or a news reading already paid for is reused, never bought again
  - the run never touches the owner's decisions, comments or rewrites
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timezone

from . import classify, config, copywriter, exa, fetch, news, progress, rank, signals
from .db import connect
from .seed import load_manual_signals, load_seed

A = config.AGENCY_ID


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def to_day(value: str | None) -> str | None:
    """Any ISO date or datetime from a job board -> 'YYYY-MM-DD' (UTC), or None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        try:
            return date.fromisoformat(str(value)[:10]).isoformat()
        except ValueError:
            return None
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc)
    return dt.date().isoformat()


# ---------------------------------------------------------------- step 1: companies
def upsert_companies(conn, seed_rows: list[dict]) -> None:
    for c in seed_rows:
        conn.execute(
            """INSERT INTO companies (agency_id, name, hq, industry, stage, headcount,
                                      contact_name, contact_title, contact_source)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT (agency_id, name) DO UPDATE SET
                 hq=excluded.hq, industry=excluded.industry, stage=excluded.stage,
                 headcount=excluded.headcount, contact_name=excluded.contact_name,
                 contact_title=excluded.contact_title, contact_source=excluded.contact_source""",
            (A, c["name"], c["hq"], c["industry"], c["stage"], c["headcount"],
             c["contact_name"], c["contact_title"], c["contact_source"]))


# ---------------------------------------------------------------- step 2: fetch and store
def store_board(conn, company: str, read: dict, run_id: int, run_day: str) -> dict:
    """Upsert this company's postings and close the ones that disappeared. Returns counts."""
    counts = {"new": 0, "updated": 0, "closed": 0, "reopened": 0}
    prev = conn.execute("SELECT board_source FROM companies WHERE agency_id=? AND name=?", (A, company)).fetchone()
    source = read["board_source"]
    if source == "previous_run" and prev and prev["board_source"]:
        source = prev["board_source"]            # keep 'guess' flagged until a human adds a hint
    if not read["ok"]:
        conn.execute("UPDATE companies SET last_fetch_ok=0, last_fetch_error=? WHERE agency_id=? AND name=?",
                     (read["error"][:500], A, company))
        return counts                            # failed read: touch nothing else
    conn.execute("""UPDATE companies SET ats=?, board=?, board_source=?, last_fetch_ok=1, last_fetch_error=NULL
                    WHERE agency_id=? AND name=?""", (read["ats"], read["board"], source, A, company))

    seen_ids = set()
    for j in read["jobs"]:
        if not j.get("ats_job_id") or not j.get("title"):
            continue
        key = (j["ats"], j["ats_job_id"])
        if key in seen_ids:
            continue                             # a board listing the same job twice
        seen_ids.add(key)
        pub = to_day(j.get("published"))
        existing = conn.execute("SELECT * FROM postings WHERE agency_id=? AND ats=? AND ats_job_id=?",
                                (A, j["ats"], j["ats_job_id"])).fetchone()
        if existing is None:
            conn.execute(
                """INSERT INTO postings (agency_id, ats, ats_job_id, company, title, location, department, url,
                       description, first_published, latest_published, published_source,
                       first_seen_run, last_seen_run, status)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'open')""",
                (A, j["ats"], j["ats_job_id"], company, j["title"], j["location"], j["department"], j["url"],
                 j["description"], pub or run_day, pub or run_day, "ats" if pub else "first_seen", run_id, run_id))
            counts["new"] += 1
            continue
        first, latest, src = existing["first_published"], existing["latest_published"], existing["published_source"]
        if pub:
            if src != "ats":                      # the board now gives a real date: trust it
                first, latest, src = pub, pub, "ats"
            else:
                first = min(first, pub) if first else pub
                latest = max(latest, pub) if latest else pub
        if existing["status"] == "closed":
            counts["reopened"] += 1
        conn.execute(
            """UPDATE postings SET company=?, title=?, location=?, department=?, url=?, description=?,
                   first_published=?, latest_published=?, published_source=?,
                   last_seen_run=?, status='open', closed_at=NULL
               WHERE agency_id=? AND ats=? AND ats_job_id=?""",
            (company, j["title"], j["location"], j["department"], j["url"], j["description"],
             first, latest, src, run_id, A, j["ats"], j["ats_job_id"]))
        counts["updated"] += 1

    # Close what disappeared. Only reached after a successful read of this company's board.
    open_rows = conn.execute("SELECT ats, ats_job_id FROM postings WHERE agency_id=? AND company=? AND status='open'",
                             (A, company)).fetchall()
    for r in open_rows:
        if (r["ats"], r["ats_job_id"]) not in seen_ids:
            conn.execute("UPDATE postings SET status='closed', closed_at=? WHERE agency_id=? AND ats=? AND ats_job_id=?",
                         (run_day, A, r["ats"], r["ats_job_id"]))
            counts["closed"] += 1
    return counts


def fetch_all(conn, seed_rows, run_id, run_day, reader=fetch.read_company, workers=8) -> dict:
    known = {r["name"]: r for r in conn.execute("SELECT name, ats, board FROM companies WHERE agency_id=?", (A,))}
    totals = {"boards_ok": 0, "boards_failed": 0, "new": 0, "updated": 0, "closed": 0, "reopened": 0}
    failed = []

    def task(c):
        k = known.get(c["name"])
        return c["name"], reader(c["name"], c["ats_hints"], k["ats"] if k else None, k["board"] if k else None)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(task, c) for c in seed_rows]
        for i, fut in enumerate(as_completed(futures), 1):
            try:
                name, read = fut.result()
            except Exception as e:  # noqa: BLE001 - one company must not stop the run
                totals["boards_failed"] += 1
                failed.append(f"(unknown company): {type(e).__name__}")
                continue
            counts = store_board(conn, name, read, run_id, run_day)   # database writes stay on this thread
            totals["boards_ok" if read["ok"] else "boards_failed"] += 1
            if not read["ok"]:
                failed.append(f"{name}: {read['error']}")
            for k, v in counts.items():
                totals[k] += v
            progress.count(i, len(seed_rows))
            if i % 25 == 0:
                print(f"  ...{i}/{len(seed_rows)} companies read")
    conn.commit()
    totals["failed_examples"] = failed[:10]
    return totals


# ---------------------------------------------------------------- step 3: classify
def classify_open_postings(conn, run_date: date, client, model: str, max_spend: float, workers: int = 4) -> dict:
    """Classify open postings in this week's geography that pass the free prefilter.
    Anything already classified (same model, prompt and fields) is reused at no cost."""
    stats = {"candidates": 0, "cached": 0, "model_calls": 0, "errors": 0, "skipped_budget": 0, "spend_usd": 0.0}
    rows = conn.execute("SELECT * FROM postings WHERE agency_id=? AND status='open'", (A,)).fetchall()
    todo = []
    for r in rows:
        p = dict(r)
        if not config.in_geography(p["location"], run_date) or not classify.prefilter(p["title"]):
            continue
        stats["candidates"] += 1
        h = classify.classify_hash(p, model)
        if p["classify_hash"] == h:
            stats["cached"] += 1
            continue
        if conn.execute("SELECT 1 FROM classifications WHERE classify_hash=?", (h,)).fetchone():
            # Same content already classified (e.g. the same ad on two job ids): reuse it.
            conn.execute("UPDATE postings SET classify_hash=? WHERE agency_id=? AND ats=? AND ats_job_id=?",
                         (h, A, p["ats"], p["ats_job_id"]))
            stats["cached"] += 1
            continue
        todo.append((p, h))
    conn.commit()
    if not client or not todo:
        stats["pending"] = len(todo)
        if not client:
            stats["by_rules"] = len(todo)          # no model: these are answered by classify_rules
        return stats

    import anthropic
    stop_reason = None
    batch_size = max(1, workers)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for start in range(0, len(todo), batch_size):
            if stats["spend_usd"] >= max_spend:
                stats["skipped_budget"] = len(todo) - start
                stop_reason = f"spend cap ${max_spend:.2f} reached"
                break
            batch = todo[start:start + batch_size]
            futures = {pool.submit(classify.classify_llm, client, p, model): (p, h) for p, h in batch}
            fatal = False
            for fut in as_completed(futures):
                p, h = futures[fut]
                try:
                    res = fut.result()
                except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
                    stop_reason = f"model unavailable ({type(e).__name__}): check ANTHROPIC_API_KEY"
                    fatal = True
                    stats["errors"] += 1
                    continue
                except Exception as e:  # noqa: BLE001 - skip this posting; it is retried next run
                    stats["errors"] += 1
                    print(f"  ! classify failed for '{p['title']}' at {p['company']}: {type(e).__name__}: {str(e)[:120]}")
                    continue
                conn.execute(
                    """INSERT OR IGNORE INTO classifications (classify_hash, model, prompt_version, role_family,
                           seniority, places, reason, input_tokens, output_tokens, cost_usd, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (h, res["model"], res["prompt_version"], res["role_family"], res["seniority"], res["places"],
                     res["reason"], res["input_tokens"], res["output_tokens"], res["cost_usd"], res["created_at"]))
                conn.execute("UPDATE postings SET classify_hash=? WHERE agency_id=? AND ats=? AND ats_job_id=?",
                             (h, A, p["ats"], p["ats_job_id"]))
                stats["model_calls"] += 1
                stats["spend_usd"] += res["cost_usd"]
            conn.commit()
            if fatal:
                stats["skipped_budget"] = len(todo) - start - len(batch)
                break
    stats["spend_usd"] = round(stats["spend_usd"], 4)
    stats["pending"] = len(todo) - stats["model_calls"]
    if stop_reason:
        stats["stopped"] = stop_reason
    return stats


def postings_with_classes(conn, company: str, run_date: date, model: str, use_keyword_fallback: bool) -> list[dict]:
    """Every posting for a company with role_family/seniority/places attached.
    Source of each answer: model (cached), rules (classify_rules, when the model was not used), prefilter."""
    out = []
    for r in conn.execute("SELECT * FROM postings WHERE agency_id=? AND company=?", (A, company)):
        p = dict(r)
        cls = None
        if p["classify_hash"]:
            cls = conn.execute("SELECT * FROM classifications WHERE classify_hash=?", (p["classify_hash"],)).fetchone()
        current = cls is not None and p["classify_hash"] == classify.classify_hash(p, model)
        if cls is not None and (current or p["status"] == "closed"):
            p.update(role_family=cls["role_family"], seniority=cls["seniority"], places=cls["places"],
                     reason=cls["reason"], class_source="model")
        elif not classify.prefilter(p["title"]):
            p.update(role_family="other", seniority="unknown", places=0, reason="no technical words in title",
                     class_source="prefilter")
        elif use_keyword_fallback:
            k = classify.classify_rules(p)
            p.update(role_family=k["role_family"], seniority=k["seniority"], places=k["places"],
                     reason=k["reason"], class_source="rules")
        else:
            p.update(role_family=None, seniority=None, places=0, reason="not classified yet", class_source="pending")
        out.append(p)
    return out


# ---------------------------------------------------------------- the whole run
def run_weekly(conn, run_date: date, *, client=None, model: str = config.MODEL, max_spend: float = config.MAX_SPEND_PER_RUN_USD,
               skip_fetch: bool = False, reader=fetch.read_company, seed_rows=None, manual=None, workers: int = 8,
               searcher=None, exa_cap: float = config.MAX_EXA_SPEND_PER_RUN_USD) -> dict:
    """searcher: a function params -> Exa response (exa.make_searcher(key)), or None to skip the news."""
    seed_rows = load_seed() if seed_rows is None else seed_rows
    manual = load_manual_signals() if manual is None else manual
    run_day = run_date.isoformat()
    run_id = conn.execute("INSERT INTO runs (agency_id, run_date, started_at) VALUES (?,?,?)",
                          (A, run_day, now_iso())).lastrowid
    conn.commit()
    stats = {"run_id": run_id, "run_date": run_day, "pilot_week": config.pilot_week(run_date),
             "us_in_scope": config.us_in_scope(run_date), "companies": len(seed_rows), "model": model if client else None}

    upsert_companies(conn, seed_rows)
    conn.commit()

    if not skip_fetch:
        print(f"Reading {len(seed_rows)} job boards...")
        progress.step("boards", f"{len(seed_rows)} companies on the seed list")
        stats["fetch"] = fetch_all(conn, seed_rows, run_id, run_day, reader=reader, workers=workers)
        progress.detail(f"{stats['fetch']['boards_ok']} boards read, {stats['fetch']['new']} new postings")
    else:
        progress.skip("boards", "Skipped: using the postings already stored")

    print("Classifying new postings...")
    progress.step("classify", "Matching job titles to the roles Northbeam places")
    cstats = classify_open_postings(conn, run_date, client, model, max_spend)
    stats["classify"] = cstats
    progress.detail(f"{cstats['candidates']} roles in Northbeam's cities checked")
    if str(cstats.get("stopped", "")).startswith("model unavailable"):
        client = None                            # no point trying the model again for the messages
    # Use the rules classifier for anything the model has not answered this week (all of it with no key).
    keyword_fallback = client is None or cstats.get("pending", 0) > 0

    seed_names = [c["name"] for c in seed_rows]
    companies = {r["name"]: dict(r) for r in conn.execute("SELECT * FROM companies WHERE agency_id=?", (A,))}

    news_found: dict[str, dict] = {}
    news_spend = 0.0
    if searcher is None:
        stats["news"] = {"skipped": "no Exa key, or --no-news"}
        progress.skip("news", "Skipped: no Exa key")
    else:
        in_scope = [companies[n] for n in seed_names
                    if not rank.excluded_reason(companies[n], run_date) and news.in_scope(companies[n], run_date)]
        print(f"Searching the news for {len(in_scope)} companies...")
        progress.step("news", f"Funding, leadership and expansion news for {len(in_scope)} companies")
        llm_left = max(0.0, max_spend - cstats.get("spend_usd", 0))
        nstats, news_found = news.collect(conn, A, in_scope, run_date, searcher, client, model,
                                          exa_cap=exa_cap, llm_cap=llm_left)
        news_spend = nstats.get("spend_usd", 0.0)
        stats["news"] = nstats
        progress.detail(f"{nstats.get('with_articles', 0)} companies in the news, {nstats.get('signals', 0)} signals found")
        if (nstats.get("exa") or {}).get("stopped"):
            progress.warn(f"News search stopped early: {nstats['exa']['stopped']}")

    print("Finding signals and ranking...")
    progress.step("rank", f"Scoring {len(seed_names)} companies")
    results = []
    for name in seed_names:
        c = companies[name]
        found = news_found.get(name, {})
        extra_notes = []
        if not c.get("contact_name"):
            leader = news.choose_leader(c, found.get("leaders", []))
            if leader:
                c = dict(c, contact_name=leader["name"], contact_title=leader["title"], contact_source=leader["url"])
                extra_notes.append(f"Contact taken from news dated {news.fmt(leader['date'])}: confirm they are still in the role")
        ps = postings_with_classes(conn, name, run_date, model, keyword_fallback)
        sig = signals.compute(ps, run_date, manual.get(name.lower(), []) + found.get("signals", []))
        reason = rank.excluded_reason(c, run_date)
        contact, why, contact_notes = rank.pick_contact(c, sig)
        line, sdate, url = rank.signal_summary(sig)
        lst = "excluded" if reason else rank.pick_list(sig)
        named = "(name to find)" not in contact
        sc = 0.0 if lst in ("excluded", "no_signal") else rank.score(sig, run_date, named)
        notes = [] if reason else rank.check_first_notes(c, sig, run_date) + contact_notes
        if not reason:
            for m in sig.manual:
                if m.get("source") == "news":
                    notes.append(f"News signal found by web search and read by the model: open {m['url']} and confirm it")
            notes += found.get("warnings", []) + extra_notes
        role_title = sig.fresh_roles[0]["title"] if sig.fresh_roles else ""
        results.append({"company": name, "list": lst, "excluded_reason": reason, "score": sc,
                        "signal_line": line, "signal_date": sdate, "source_url": url,
                        "contact": contact, "contact_why": why, "notes": notes, "role_title": role_title})

    ranked = sorted([r for r in results if r["list"] in ("open_role", "other_signal")],
                    key=lambda r: (-r["score"], -(r["signal_date"].toordinal() if r["signal_date"] else 0), r["company"]))
    for i, r in enumerate(ranked[:config.TOP_N], 1):
        r["rank"] = i

    print("Writing first messages for the top accounts...")
    n_top = min(config.TOP_N, len(ranked))
    progress.step("messages", f"One note for each of the top {n_top} accounts")
    copy_spend = 0.0
    written = 0
    for r in results:
        if r.get("rank"):
            written += 1
            progress.count(written, n_top)
            facts = copywriter.build_facts(r["company"], r["contact"], r["signal_line"], r["signal_date"],
                                           r["list"], r["role_title"])
            remaining = max_spend - cstats.get("spend_usd", 0) - news_spend - copy_spend
            msg, spent = copywriter.ensure_message(conn, r["company"], facts, run_id,
                                                   client if remaining > 0 else None, model)
            copy_spend += spent
            if msg.get("rule_issues"):
                r["notes"].append(f"Message breaks a copy rule: {msg['rule_issues']}")
        conn.execute(
            """INSERT INTO accounts (agency_id, run_id, company, list, excluded_reason, score, rank, signal_line,
                   signal_date, source_url, contact, contact_why, check_first)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (A, run_id, r["company"], r["list"], r["excluded_reason"], r["score"], r.get("rank"), r["signal_line"],
             r["signal_date"].isoformat() if r["signal_date"] else None, r["source_url"], r["contact"],
             r["contact_why"], json.dumps(r["notes"])))
    conn.commit()

    stats["lists"] = {k: sum(1 for r in results if r["list"] == k) for k in ("open_role", "other_signal", "no_signal", "excluded")}
    stats["copy_spend_usd"] = round(copy_spend, 4)
    stats["total_spend_usd"] = round(cstats.get("spend_usd", 0) + news_spend + copy_spend, 4)
    conn.execute("UPDATE runs SET finished_at=?, stats=? WHERE id=?", (now_iso(), json.dumps(stats, default=str), run_id))
    conn.commit()
    stats["top"] = [(r["rank"], r["company"], r["list"], r["score"], r["signal_line"]) for r in ranked[:config.TOP_N]]
    return stats


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(errors="replace")   # Windows consoles: never crash on a name with an accent
    except AttributeError:
        pass
    ap = argparse.ArgumentParser(description="Northbeam weekly signal run")
    ap.add_argument("--date", help="run date YYYY-MM-DD (default: today)")
    ap.add_argument("--no-llm", action="store_true", help="no model calls: rules classifier, rules news reading, templates")
    ap.add_argument("--skip-fetch", action="store_true", help="do not read job boards; re-rank stored postings")
    ap.add_argument("--model", default=config.MODEL)
    ap.add_argument("--max-spend", type=float, default=config.MAX_SPEND_PER_RUN_USD, help="US$ cap for model calls in this run")
    ap.add_argument("--no-news", action="store_true", help="skip the Exa news search")
    ap.add_argument("--max-exa-spend", type=float, default=config.MAX_EXA_SPEND_PER_RUN_USD,
                    help="US$ cap for new Exa searches in this run (cached searches are free)")
    args = ap.parse_args(argv)

    try:
        run_date = date.fromisoformat(args.date) if args.date else date.today()
    except ValueError:
        print("--date must look like 2026-12-14")
        return 2

    client = None
    if args.no_llm:
        print("--no-llm: rules classifier, rules news reading and message templates (no model spend).")
    elif not classify.model_key_present():
        print("No ANTHROPIC_API_KEY: rules classifier, rules news reading and message templates (no model spend).")
    else:
        try:
            client = classify.make_client()
        except Exception as e:  # noqa: BLE001
            print(f"Model client could not start ({type(e).__name__}: {e}). Running with --no-llm behaviour.")

    searcher = None
    if not args.no_news:
        key = exa.api_key()
        if key:
            searcher = exa.make_searcher(key)
        else:
            print("EXA_API_KEY is not set: skipping the news search (job boards and manual signals only).")

    conn = connect()
    try:
        stats = run_weekly(conn, run_date, client=client, model=args.model, max_spend=args.max_spend,
                           skip_fetch=args.skip_fetch, searcher=searcher, exa_cap=args.max_exa_spend)
    finally:
        conn.close()

    f = stats.get("fetch", {})
    c = stats["classify"]
    print("\n=== Run summary ===")
    print(f"Run {stats['run_id']} for {stats['run_date']} (pilot week {stats['pilot_week']}; US in scope: {stats['us_in_scope']})")
    if f:
        print(f"Boards read: {f['boards_ok']} ok, {f['boards_failed']} failed | postings new {f['new']}, "
              f"updated {f['updated']}, closed {f['closed']}, reopened {f['reopened']}")
    if c.get("by_rules") is not None:
        print(f"Classifier: {c['candidates']} candidates, {c['by_rules']} classified by rules (no model, no cost), "
              f"{c['cached']} already classified by the model earlier")
    else:
        print(f"Classifier: {c['candidates']} candidates, {c['cached']} already classified (no cost), "
              f"{c['model_calls']} model calls, {c['errors']} errors, {c.get('pending', 0)} left to the rules")
    if c.get("stopped"):
        print(f"  Model calls stopped: {c['stopped']}")
    n = stats.get("news", {})
    if "skipped" in n:
        print(f"News search: skipped ({n['skipped']})")
    else:
        e = n.get("exa", {})
        print(f"News search: {n['companies']} companies, {e.get('searches', 0)} new Exa searches "
              f"(${e.get('spend_usd', 0):.3f}), {e.get('cached', 0)} cached, {e.get('failed', 0)} failed | "
              f"{n['with_articles']} with articles, {n['model_calls']} model reads, {n['cached_reads']} cached | "
              f"{n['signals']} signals, {n['warnings']} warnings, {n['leaders']} leaders named")
        if e.get("stopped"):
            print(f"  Exa stopped: {e['stopped']}")
        if n.get("stopped"):
            print(f"  News reading stopped: {n['stopped']}")
    print(f"Spend this run: ${stats['total_spend_usd']:.4f}")
    print(f"Lists: {stats['lists']}")
    print("\nTop accounts:")
    for rk, name, lst, sc, line in stats["top"]:
        print(f"{rk:>2}. {name:<24} {lst:<13} {sc:>6}  {line[:90]}")
    print("\nReview page:  python start.py   (or  python -m monday.app --no-run  for the page only)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
