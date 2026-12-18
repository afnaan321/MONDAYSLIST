"""Write this week's deliverables from the latest finished run into reports/.

    python -m monday.export

reports/top20.md          the top 20 (brief B4): score and why, signal, date, source URL,
                          contact and why, the current first message, check-first notes
reports/top20.csv         the same, one row per account
reports/lists.csv         every company and the list it is in (open role, other signal,
                          no signal, excluded) with the reason
reports/client_message.md the weekly note to Alex (brief B6), with this run's numbers
reports/spend.md          model and Exa spend to date, from the database

Read-only: it never changes the database.
"""
from __future__ import annotations

import csv
import json
import sys
from datetime import date, timedelta

from . import config
from .db import ROOT, connect
from .rank import SCORE_SENTENCE

A = config.AGENCY_ID
OUT = ROOT / "reports"
LIST_LABEL = {"open_role": "Open role", "other_signal": "Other signal", "no_signal": "No signal", "excluded": "Excluded"}


def latest_run(conn):
    return conn.execute("SELECT * FROM runs WHERE agency_id=? AND finished_at IS NOT NULL ORDER BY id DESC LIMIT 1",
                        (A,)).fetchone()


def current_message(conn, company):
    return conn.execute("SELECT * FROM messages WHERE agency_id=? AND company=? ORDER BY version DESC LIMIT 1",
                        (A, company)).fetchone()


def last_decision(conn, company):
    return conn.execute("SELECT * FROM decisions WHERE agency_id=? AND company=? ORDER BY id DESC LIMIT 1",
                        (A, company)).fetchone()


def nice_date(iso: str | None) -> str:
    if not iso:
        return ""
    d = date.fromisoformat(iso[:10])
    return f"{d.day} {d.strftime('%b %Y')}"


def top_accounts(conn, run_id: int) -> list[dict]:
    out = []
    for r in conn.execute("SELECT * FROM accounts WHERE agency_id=? AND run_id=? AND rank IS NOT NULL ORDER BY rank",
                          (A, run_id)):
        a = dict(r)
        msg = current_message(conn, a["company"])
        d = last_decision(conn, a["company"])
        a["message"] = msg["body"] if msg else ""
        a["message_version"] = msg["version"] if msg else None
        a["rule_issues"] = msg["rule_issues"] if msg else None
        a["notes"] = json.loads(a["check_first"] or "[]")
        if d is None:
            a["decision"] = "waiting for Alex"
        else:
            a["decision"] = f"{d['action'].replace('_', ' ')} by {d['decided_by']} at {d['decided_at'][:16].replace('T', ' ')} UTC"
            if msg and d["message_id"] != msg["id"]:
                a["decision"] += " (message changed since)"
        out.append(a)
    return out


def write_top20(run, rows: list[dict]) -> None:
    lines = [f"# Top {len(rows)} accounts, week of {nice_date(run['run_date'])}", "",
             f"**How the score works:** {SCORE_SENTENCE}", "",
             "Every message below is a draft. Nothing is sent without Alex's approval on the review page.", ""]
    for a in rows:
        lines += [f"## {a['rank']}. {a['company']}  ·  {LIST_LABEL.get(a['list'], a['list'])}  ·  score {a['score']}", "",
                  f"- **Signal:** {a['signal_line'] or '(none)'}",
                  f"- **Signal date:** {nice_date(a['signal_date'])}",
                  f"- **Source:** {a['source_url'] or '(none)'}",
                  f"- **Contact:** {a['contact']}",
                  f"- **Why this contact:** {a['contact_why']}",
                  f"- **First message** (LinkedIn connection note, {len(a['message'])} characters, version {a['message_version']}):", "",
                  "  > " + (a["message"] or "(no message)").replace("\n", "\n  > "), ""]
        if a["notes"]:
            lines.append("- **Check first:**")
            lines += [f"  - {n}" for n in a["notes"]]
        else:
            lines.append("- **Check first:** nothing flagged")
        lines += [f"- **Review status:** {a['decision']}", ""]
    (OUT / "top20.md").write_text("\n".join(lines), encoding="utf-8")

    cols = ["rank", "company", "list", "score", "signal_line", "signal_date", "source_url", "contact", "contact_why",
            "message", "check_first", "review_status"]
    with open(OUT / "top20.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for a in rows:
            w.writerow([a["rank"], a["company"], a["list"], a["score"], a["signal_line"], a["signal_date"],
                        a["source_url"], a["contact"], a["contact_why"], a["message"], " | ".join(a["notes"]),
                        a["decision"]])


def write_lists(conn, run) -> dict:
    rows = conn.execute("SELECT * FROM accounts WHERE agency_id=? AND run_id=? ORDER BY list, rank IS NULL, rank, company",
                        (A, run["id"])).fetchall()
    with open(OUT / "lists.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["company", "list", "rank", "score", "signal_line", "signal_date", "source_url", "excluded_reason"])
        for r in rows:
            w.writerow([r["company"], r["list"], r["rank"] or "", r["score"], r["signal_line"], r["signal_date"] or "",
                        r["source_url"], r["excluded_reason"] or ""])
    return {k: sum(1 for r in rows if r["list"] == k) for k in LIST_LABEL}


def client_message(run, counts: dict, n_top: int) -> str:
    run_day = date.fromisoformat(run["run_date"])
    places = "London, Manchester, New York and Boston" if config.us_in_scope(run_day) else "London and Manchester"
    review_by = run_day + timedelta(days=(1 - run_day.weekday()) % 7)        # the Tuesday on or after the run
    total = sum(counts.values())
    text = f"""Alex,

This week's list is ready on your review page.

We checked {total} target companies for roles and news in {places}. {counts['open_role']} have an open role you place. {counts['other_signal']} have another signal: a reposted role, a funding round or a new engineering leader. {counts['no_signal']} show nothing this week. {counts['excluded']} are left out as outside your brief or protected clients. Copperline stays protected until you confirm its last-fee date.

The top {n_top} each have a hiring-manager contact (never the talent team), why they made the list, and a first LinkedIn note in your voice. Cards flag anything that needs a human look.

Nothing is sent without your approval.

The one thing I need: please approve, send back or rewrite each note on the review page by noon on Tuesday {review_by.day} {review_by.strftime('%B')}. It works on your phone.

Afnaan"""
    return text


def spend_report(conn) -> str:
    def one(sql, *args):
        v = conn.execute(sql, args).fetchone()[0]
        return float(v or 0)
    classify_usd = one("SELECT SUM(cost_usd) FROM classifications")
    news_usd = one("SELECT SUM(cost_usd) FROM news_reads WHERE agency_id=? AND company != '(seed builder)'", A)
    seed_usd = one("SELECT SUM(cost_usd) FROM news_reads WHERE agency_id=? AND company = '(seed builder)'", A)
    copy_usd = 0.0
    for r in conn.execute("SELECT stats FROM runs WHERE agency_id=? AND stats IS NOT NULL", (A,)):
        try:
            copy_usd += float(json.loads(r["stats"]).get("copy_spend_usd") or 0)
        except (ValueError, TypeError):
            pass
    exa_usd = one("SELECT SUM(cost_usd) FROM exa_searches WHERE agency_id=?", A)
    n_class = one("SELECT COUNT(*) FROM classifications")
    runs = one("SELECT COUNT(*) FROM runs WHERE agency_id=? AND finished_at IS NOT NULL", A)
    model_total = classify_usd + news_usd + seed_usd + copy_usd
    per100 = (classify_usd / n_class * 100) if n_class else 0.0
    who = (f"Model: `{config.MODEL}` unless a run said otherwise." if model_total > 0 else
           "No model calls were made (no API key): the rules versions did the classifying, reading and drafting.")
    return "\n".join([
        "# Spend to date (from the database)", "",
        f"{int(runs)} finished weekly runs. {who}", "",
        "| Item | US$ |", "|---|---:|",
        f"| Role classifier ({int(n_class)} postings, ${per100:.2f} per 100) | {classify_usd:.2f} |",
        f"| News reading (weekly runs) | {news_usd:.2f} |",
        f"| Seed builder reading | {seed_usd:.2f} |",
        f"| First messages | {copy_usd:.2f} |",
        f"| **Model total** (brief cap: $25) | **{model_total:.2f}** |",
        f"| Exa searches (free tier credits) | {exa_usd:.2f} |", "",
        "The eval's own spend is in evals/report.md.", ""])


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(errors="replace")
    except AttributeError:
        pass
    OUT.mkdir(parents=True, exist_ok=True)
    conn = connect()
    try:
        run = latest_run(conn)
        if run is None:
            print("No finished run yet. Run  python -m monday.run  first.")
            return 1
        rows = top_accounts(conn, run["id"])
        write_top20(run, rows)
        counts = write_lists(conn, run)
        msg = client_message(run, counts, len(rows))
        (OUT / "client_message.md").write_text(msg + "\n", encoding="utf-8")
        (OUT / "spend.md").write_text(spend_report(conn), encoding="utf-8")
    finally:
        conn.close()
    words = len(msg.split())
    print(f"Run {run['id']} ({run['run_date']}): {len(rows)} top accounts; lists {counts}")
    print(f"Wrote reports/top20.md, top20.csv, lists.csv, client_message.md ({words} words), spend.md")
    if words > 150:
        print("  ! The client message is over 150 words: shorten it before sending.")
    missing = [a["company"] for a in rows if not a["message"]]
    if missing:
        print(f"  ! No message for: {', '.join(missing)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
