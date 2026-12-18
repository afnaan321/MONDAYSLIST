"""Score the classifier against your hand labels (brief B3).

Usage:
    python -m evals.run_eval                              # default model (config.MODEL)
    python -m evals.run_eval --model claude-haiku-5-5     # compare a cheaper model
    python -m evals.run_eval --rules                      # the rules classifier (default with no ANTHROPIC_API_KEY)

Reports, on the same labelled set:
  - keyword baseline: precision, recall, F1
  - model on its own: precision, recall, F1
  - full pipeline (free prefilter, then model): what the weekly run actually does
  - cost of classifying 100 postings, from the real token counts
Writes evals/results.csv (one row per posting) and evals/report.md.

Postings already classified with the same model and prompt are reused from the
database (no new cost); their recorded cost still counts toward cost per 100.
"""
from __future__ import annotations

import argparse
import csv
import re
from collections import Counter
from datetime import datetime, timezone

from monday import classify, config
from monday.db import ROOT, connect

LABELS = ROOT / "evals" / "labels.csv"
RESULTS = ROOT / "evals" / "results.csv"
REPORT = ROOT / "evals" / "report.md"


def metrics(pairs: list[tuple[int, int]]) -> dict:
    tp = sum(1 for y, p in pairs if y == 1 and p == 1)
    fp = sum(1 for y, p in pairs if y == 0 and p == 1)
    fn = sum(1 for y, p in pairs if y == 1 and p == 0)
    tn = sum(1 for y, p in pairs if y == 0 and p == 0)
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    if precision is None or recall is None:
        f1 = None
    else:
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"tp": tp, "fp": fp, "fn": fn, "tn": tn, "precision": precision, "recall": recall, "f1": f1}


def pct(x) -> str:
    return "n/a" if x is None else f"{x * 100:.1f}%"


def pattern_of(title: str) -> str:
    t = title.lower()
    for label, rx in [("'AI Engineer' titles", r"\bai engineer"), ("Data scientist", r"scientist"),
                      ("Lead / manager wording", r"\b(lead|manager)\b"), ("Analytics", r"analytic"),
                      ("Platform / infra", r"platform|infra|mlops"), ("Research", r"research"),
                      ("Data engineer", r"data engineer"), ("Applied / forward deployed", r"applied|forward")]:
        if re.search(rx, t):
            return label
    return "Other titles"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=config.MODEL)
    ap.add_argument("--rules", action="store_true", help="score the rules classifier instead of the model")
    args = ap.parse_args(argv)
    use_rules = args.rules or not classify.model_key_present()
    model = "rules" if use_rules else args.model
    if use_rules and not args.rules:
        print("No ANTHROPIC_API_KEY: scoring the rules classifier (what the weekly run uses without a model).")

    if not LABELS.exists():
        print("No evals/labels.csv yet. Run `python -m evals.make_label_sheet` and label it first.")
        return 1
    with open(LABELS, newline="", encoding="utf-8-sig") as f:
        rows = [r for r in csv.DictReader(f) if (r.get("label") or "").strip() in ("0", "1")]
    if len(rows) < 50:
        print(f"Only {len(rows)} labelled rows (need at least 50). Label more of evals/labels.csv first.")
        if not rows:
            return 1

    conn = connect()
    client = None
    out, costs = [], []
    for r in rows:
        db = conn.execute("SELECT * FROM postings WHERE agency_id=? AND ats=? AND ats_job_id=?",
                          (config.AGENCY_ID, r["ats"], r["ats_job_id"])).fetchone()
        p = dict(db) if db else {"title": r["title"], "department": r.get("department"), "description": ""}
        if not db:
            print(f"  ! {r['company']} / {r['title']}: not in the database, classifying from the title only")
        if use_rules:
            res = dict(classify.classify_rules(p), cost_usd=0.0)
        elif conn.execute("SELECT 1 FROM classifications WHERE classify_hash=?",
                          (classify.classify_hash(p, model),)).fetchone():
            res = dict(conn.execute("SELECT * FROM classifications WHERE classify_hash=?",
                                    (classify.classify_hash(p, model),)).fetchone())
        else:
            h = classify.classify_hash(p, model)
            if client is None:
                client = classify.make_client()
            try:
                res = classify.classify_llm(client, p, model)
            except Exception as e:  # noqa: BLE001 - report and leave this row out rather than crash
                print(f"  ! {r['company']} / {r['title']}: model call failed ({type(e).__name__}); row left out")
                continue
            conn.execute(
                """INSERT OR IGNORE INTO classifications (classify_hash, model, prompt_version, role_family, seniority,
                       places, reason, input_tokens, output_tokens, cost_usd, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (h, res["model"], res["prompt_version"], res["role_family"], res["seniority"], res["places"],
                 res["reason"], res["input_tokens"], res["output_tokens"], res["cost_usd"], res["created_at"]))
            conn.commit()
        costs.append(res["cost_usd"] or 0.0)
        label = int(r["label"])
        kw = classify.classify_keyword(p)["places"]
        llm = int(res["places"])
        pipeline = llm if classify.prefilter(p["title"]) else 0
        out.append({"company": r["company"], "title": r["title"], "label": label, "keyword": kw, "model": llm,
                    "pipeline": pipeline, "role_family": res["role_family"], "seniority": res["seniority"],
                    "model_reason": res["reason"], "your_note": r.get("notes", ""), "url": r.get("url", "")})
    conn.close()
    if not out:
        print("No rows could be scored.")
        return 1

    m_kw = metrics([(o["label"], o["keyword"]) for o in out])
    m_llm = metrics([(o["label"], o["model"]) for o in out])
    m_pipe = metrics([(o["label"], o["pipeline"]) for o in out])
    per_100 = sum(costs) / len(costs) * 100 if costs else 0.0

    with open(RESULTS, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0].keys()))
        w.writeheader()
        w.writerows(out)

    errors = [o for o in out if o["model"] != o["label"]]
    by_pattern = Counter((pattern_of(o["title"]), "false yes" if o["model"] else "false no") for o in errors)
    who = "Rules classifier (title, department, description)" if use_rules else "Model"
    lines = [
        f"# Classifier eval ({datetime.now(timezone.utc).date()})", "",
        f"Labelled postings: **{len(out)}** ({sum(o['label'] for o in out)} yes, {sum(1 - o['label'] for o in out)} no). "
        + ("Classifier: the rules in `monday/classify.py` (`classify_rules`), written before labelling; no labelled posting "
           "was used to tune them." if use_rules else
           f"Model: `{model}`, prompt {classify.PROMPT_VERSION}. No labelled posting appears in the prompt (it has no examples)."),
        "",
        "| Method | Precision | Recall | F1 | TP | FP | FN | TN |", "|---|---|---|---|---|---|---|---|",
    ]
    for name, m in [("Keyword baseline (title only)", m_kw), (who, m_llm), (f"Pipeline: prefilter + {who.split(' (')[0].lower()}", m_pipe)]:
        lines.append(f"| {name} | {pct(m['precision'])} | {pct(m['recall'])} | {pct(m['f1'])} | {m['tp']} | {m['fp']} | {m['fn']} | {m['tn']} |")
    if use_rules:
        lines += ["", "**Cost of classifying 100 postings: $0.00.** The rules run locally with no model call. "
                  "The model path (`claude-opus-5-5`, about one call per posting) is built and tested offline, "
                  "but was not run because no API key was available for this submission.", ""]
    else:
        lines += ["", f"**Cost of classifying 100 postings with `{model}`: ${per_100:.3f}** "
                  f"(from real token counts: mean ${sum(costs) / max(len(costs), 1):.5f} per posting).", ""]
    lines += [f"## Where the {'rules are' if use_rules else 'model is'} wrong", ""]
    if not errors:
        lines.append("No disagreements with the labels.")
    else:
        lines.append("| Pattern | Kind | Count |")
        lines.append("|---|---|---|")
        for (pat, kind), n in by_pattern.most_common():
            lines.append(f"| {pat} | {kind} | {n} |")
        lines += ["", "| Company | Title | Label | Said | Reason given | Your note |", "|---|---|---|---|---|---|"]
        for o in errors:
            lines.append(f"| {o['company']} | {o['title']} | {o['label']} | {o['model']} "
                         f"({o['role_family']}, {o['seniority']}) | {o['model_reason']} | {o['your_note']} |")
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print("\n".join(lines[:9 + 3]))
    print(f"\nFull report: {REPORT}\nRow by row: {RESULTS}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
