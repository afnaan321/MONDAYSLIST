"""The review page: one page for the owner, built for a phone.

Run:  python -m monday.app            (this computer only: http://127.0.0.1:5000)
      python -m monday.app --lan      (also reachable from a phone on the same Wi-Fi)

Per company: the signal, the contact, the message, and three actions: approve,
send back with a comment, or write your own version. Every decision is a new row
in `decisions` (who, when, what); nothing is overwritten, so the history can always
be read back at /decisions and /decisions.json.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone

from flask import Flask, abort, jsonify, redirect, render_template_string, request, url_for

from . import config
from .db import connect
from .rank import SCORE_SENTENCE

A = config.AGENCY_ID
app = Flask(__name__)
NAME_COOKIE = "reviewer"

try:
    from zoneinfo import ZoneInfo
    UK_TZ = ZoneInfo("Europe/London")
except Exception:  # noqa: BLE001 - Windows without the tzdata package: fall back to UTC
    UK_TZ = timezone.utc


def uk_time(iso: str | None) -> str:
    if not iso:
        return ""
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(UK_TZ).strftime("%a %d %b, %H:%M")


def latest_run(conn):
    return conn.execute("SELECT * FROM runs WHERE agency_id=? AND finished_at IS NOT NULL ORDER BY id DESC LIMIT 1",
                        (A,)).fetchone()


def current_message(conn, company):
    return conn.execute("SELECT * FROM messages WHERE agency_id=? AND company=? ORDER BY version DESC LIMIT 1",
                        (A, company)).fetchone()


def card_state(conn, company: str, msg) -> dict:
    """What the owner sees about their last decision on this company."""
    d = conn.execute("SELECT * FROM decisions WHERE agency_id=? AND company=? ORDER BY id DESC LIMIT 1",
                     (A, company)).fetchone()
    if d is None:
        return {"status": "pending", "label": "Waiting for you"}
    decided_msg = conn.execute("SELECT * FROM messages WHERE id=?", (d["message_id"],)).fetchone()
    changed = msg is not None and d["message_id"] != msg["id"]
    who = f"{d['decided_by']}, {uk_time(d['decided_at'])}"
    state = {"decision": dict(d), "who": who, "changed": changed,
             "decided_body": decided_msg["body"] if decided_msg else "",
             "decided_version": decided_msg["version"] if decided_msg else None}
    if d["action"] == "approve":
        state.update(status="changed" if changed else "approved",
                     label="Changed since you approved it" if changed else f"Approved by {who}")
    elif d["action"] == "send_back":
        state.update(status="sent_back", label=f"Sent back by {who}" + (" (new draft since)" if changed else ""))
    else:
        state.update(status="rewritten", label=f"Your own version, {who}" + (" (a new draft exists; yours is kept)" if changed else ""))
    return state


PAGE = """<!doctype html>
<html lang="en-GB"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Monday list · Northbeam</title>
<style>
  :root { --ink:#1d2433; --muted:#5b6475; --line:#e3e6ec; --bg:#f6f7f9; --ok:#1f7a4d; --warn:#a15c00; --bad:#b42318; --accent:#2f5bd3; }
  * { box-sizing:border-box; }
  body { margin:0; font:16px/1.45 -apple-system, "Segoe UI", Roboto, sans-serif; color:var(--ink); background:var(--bg); }
  header { padding:16px; background:#fff; border-bottom:1px solid var(--line); position:sticky; top:0; z-index:2; }
  h1 { font-size:19px; margin:0 0 4px; }
  .sub { color:var(--muted); font-size:14px; }
  .counts { display:flex; gap:8px; flex-wrap:wrap; margin-top:8px; font-size:13px; }
  .pill { padding:2px 10px; border-radius:99px; background:#eef1f6; }
  main { padding:12px; max-width:720px; margin:0 auto; }
  .card { background:#fff; border:1px solid var(--line); border-radius:12px; padding:14px; margin:0 0 14px; }
  .top { display:flex; justify-content:space-between; gap:8px; align-items:baseline; }
  .co { font-weight:650; font-size:18px; }
  .rank { color:var(--muted); font-size:14px; }
  .tag { font-size:12px; padding:2px 8px; border-radius:99px; white-space:nowrap; }
  .open_role { background:#e7f5ee; color:var(--ok); } .other_signal { background:#fff4e0; color:var(--warn); }
  .row { margin-top:8px; font-size:15px; } .k { color:var(--muted); font-size:13px; display:block; }
  .msg { white-space:pre-wrap; background:#f3f5fa; border-radius:8px; padding:10px; margin-top:8px; font-size:15px; }
  .chars { color:var(--muted); font-size:12px; text-align:right; }
  .status { margin-top:10px; font-size:14px; padding:8px 10px; border-radius:8px; }
  .pending { background:#eef1f6; } .approved { background:#e7f5ee; color:var(--ok); }
  .sent_back { background:#fff4e0; color:var(--warn); } .rewritten { background:#eaf0ff; color:var(--accent); }
  .changed { background:#fdecea; color:var(--bad); font-weight:600; }
  .notes { margin:8px 0 0; padding-left:18px; color:var(--warn); font-size:14px; }
  .actions { display:grid; grid-template-columns:1fr; gap:8px; margin-top:12px; }
  button, .btn { font:inherit; border:0; border-radius:10px; padding:12px; width:100%; cursor:pointer; }
  .approve { background:var(--ok); color:#fff; font-weight:600; }
  details { border:1px solid var(--line); border-radius:10px; }
  summary { padding:12px; cursor:pointer; font-weight:600; list-style:none; text-align:center; }
  details[open] summary { border-bottom:1px solid var(--line); }
  details form { padding:10px; }
  textarea, input[type=text] { width:100%; font:inherit; padding:10px; border:1px solid #c9ced8; border-radius:8px; }
  textarea { min-height:110px; }
  .secondary { background:#eef1f6; color:var(--ink); margin-top:8px; }
  .flash { background:#fdecea; color:var(--bad); padding:10px 12px; border-radius:8px; margin-bottom:12px; }
  .flash.ok { background:#e7f5ee; color:var(--ok); }
  .namebar { display:flex; gap:8px; margin-top:8px; } .namebar input { flex:1; } .namebar button { width:auto; padding:10px 14px; }
  a { color:var(--accent); }
  .old { margin-top:6px; font-size:14px; color:var(--muted); }
</style></head><body>
<header>
  <h1>This week's list</h1>
  <div class="sub">{% if run %}Run {{ run['run_date'] }} · {{ cards|length }} accounts · reviewing as <b>{{ reviewer or 'nobody yet' }}</b>{% else %}No run yet{% endif %}</div>
  {% if cards %}<div class="counts">
    <span class="pill">Waiting: {{ counts.pending }}</span><span class="pill">Approved: {{ counts.approved }}</span>
    <span class="pill">Sent back: {{ counts.sent_back }}</span><span class="pill">Own version: {{ counts.rewritten }}</span>
    {% if counts.changed %}<span class="pill" style="background:#fdecea;color:#b42318">Changed since approved: {{ counts.changed }}</span>{% endif %}
  </div>{% endif %}
  <form class="namebar" method="post" action="{{ url_for('set_name') }}">
    <input type="text" name="name" placeholder="Your name" value="{{ reviewer }}" required maxlength="60" aria-label="Your name">
    <button class="secondary" type="submit">Save name</button>
  </form>
</header>
<main>
  {% if flash %}<div class="flash {{ 'ok' if flash_ok else '' }}">{{ flash }}</div>{% endif %}
  {% if not run %}<p>No finished run yet. Run <code>python -m monday.run</code> first.</p>{% endif %}
  {% if cards %}<p class="old">How the order is set: {{ score_sentence }}</p>{% endif %}
  {% for c in cards %}
  <section class="card" id="c{{ loop.index }}">
    <div class="top"><span class="co">{{ c.company }}</span><span class="tag {{ c.list }}">{{ 'Open role' if c.list == 'open_role' else 'Other signal' }}</span></div>
    <div class="rank">#{{ c.rank }} · score {{ c.score }}</div>
    <div class="row"><span class="k">Signal · {{ c.signal_date or 'no date' }}</span>{{ c.signal_line }}
      {% if c.source_url %} · <a href="{{ c.source_url }}" target="_blank" rel="noopener">source</a>{% endif %}</div>
    <div class="row"><span class="k">Contact</span>{{ c.contact }}<div class="sub">{{ c.contact_why }}</div></div>
    {% if c.check_first %}<ul class="notes">{% for n in c.check_first %}<li>Check first: {{ n }}</li>{% endfor %}</ul>{% endif %}
    {% if c.msg %}
      <div class="row"><span class="k">{{ c.msg['channel'] }} · draft v{{ c.msg['version'] }}</span></div>
      <div class="msg">{{ c.msg['body'] }}</div><div class="chars">{{ c.msg['body']|length }} / 300 characters</div>
    {% endif %}
    <div class="status {{ c.state.status }}">{{ c.state.label }}
      {% if c.state.status == 'changed' %}<div class="old">You approved v{{ c.state.decided_version }}:</div><div class="msg">{{ c.state.decided_body }}</div>{% endif %}
      {% if c.state.decision and c.state.decision['comment'] %}<div class="old">Comment: {{ c.state.decision['comment'] }}</div>{% endif %}
      {% if c.state.decision and c.state.decision['rewrite_body'] %}<div class="old">Your version:</div><div class="msg">{{ c.state.decision['rewrite_body'] }}</div>{% endif %}
    </div>
    {% if c.msg %}
    <div class="actions">
      <form method="post" action="{{ url_for('decide') }}">
        <input type="hidden" name="company" value="{{ c.company }}"><input type="hidden" name="message_id" value="{{ c.msg['id'] }}">
        <input type="hidden" name="action" value="approve"><input type="hidden" name="anchor" value="c{{ loop.index }}">
        <button class="approve" type="submit">Approve</button>
      </form>
      <details><summary>Send back with a comment</summary>
        <form method="post" action="{{ url_for('decide') }}">
          <input type="hidden" name="company" value="{{ c.company }}"><input type="hidden" name="message_id" value="{{ c.msg['id'] }}">
          <input type="hidden" name="action" value="send_back"><input type="hidden" name="anchor" value="c{{ loop.index }}">
          <textarea name="comment" required maxlength="2000" placeholder="What should change?"></textarea>
          <button class="secondary" type="submit">Send back</button>
        </form></details>
      <details><summary>Write my own version</summary>
        <form method="post" action="{{ url_for('decide') }}">
          <input type="hidden" name="company" value="{{ c.company }}"><input type="hidden" name="message_id" value="{{ c.msg['id'] }}">
          <input type="hidden" name="action" value="rewrite"><input type="hidden" name="anchor" value="c{{ loop.index }}">
          <textarea name="rewrite_body" required maxlength="2000">{{ c.state.decision['rewrite_body'] if c.state.decision and c.state.decision['rewrite_body'] else c.msg['body'] }}</textarea>
          <button class="secondary" type="submit">Save my version</button>
        </form></details>
    </div>
    {% endif %}
  </section>
  {% endfor %}
  <p class="sub"><a href="{{ url_for('decisions') }}">All decisions</a> · <a href="{{ url_for('decisions_json') }}">as JSON</a></p>
</main></body></html>"""

DECISIONS_PAGE = """<!doctype html><html lang="en-GB"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Decisions</title>
<style>body{font:15px/1.4 -apple-system,"Segoe UI",Roboto,sans-serif;margin:12px;color:#1d2433}
.d{border:1px solid #e3e6ec;border-radius:10px;padding:10px;margin-bottom:10px;background:#fff}
.m{color:#5b6475;font-size:13px}pre{white-space:pre-wrap;font:inherit;background:#f3f5fa;padding:8px;border-radius:6px}</style>
</head><body><p><a href="{{ url_for('index') }}">Back to the list</a></p><h1>Decisions ({{ rows|length }})</h1>
{% for d in rows %}<div class="d"><b>{{ d['company'] }}</b> · {{ d['action'] }} · message v{{ d['version'] }}
<div class="m">{{ d['decided_by'] }} · {{ d['when'] }}</div>
{% if d['comment'] %}<div>Comment: {{ d['comment'] }}</div>{% endif %}
{% if d['rewrite_body'] %}<pre>{{ d['rewrite_body'] }}</pre>{% endif %}</div>{% endfor %}
</body></html>"""


@app.get("/")
def index():
    conn = connect()
    try:
        run = latest_run(conn)
        cards, counts = [], {"pending": 0, "approved": 0, "sent_back": 0, "rewritten": 0, "changed": 0}
        if run:
            rows = conn.execute("SELECT * FROM accounts WHERE agency_id=? AND run_id=? AND rank IS NOT NULL ORDER BY rank",
                                (A, run["id"])).fetchall()
            for r in rows:
                msg = current_message(conn, r["company"])
                state = card_state(conn, r["company"], msg)
                counts[state["status"]] += 1
                cards.append({**dict(r), "check_first": json.loads(r["check_first"] or "[]"),
                              "msg": dict(msg) if msg else None, "state": state})
        flash = request.args.get("flash", "")
        return render_template_string(PAGE, run=run, cards=cards, counts=counts, reviewer=request.cookies.get(NAME_COOKIE, ""),
                                      score_sentence=SCORE_SENTENCE,
                                      flash=flash, flash_ok=request.args.get("ok") == "1")
    finally:
        conn.close()


@app.post("/name")
def set_name():
    name = (request.form.get("name") or "").strip()[:60]
    resp = redirect(url_for("index"))
    if name:
        resp.set_cookie(NAME_COOKIE, name, max_age=60 * 60 * 24 * 365, samesite="Lax")
    return resp


@app.post("/decide")
def decide():
    reviewer = (request.cookies.get(NAME_COOKIE) or "").strip()
    company = (request.form.get("company") or "").strip()
    action = request.form.get("action")
    anchor = (request.form.get("anchor") or "").strip()
    comment = (request.form.get("comment") or "").strip()[:2000]
    rewrite = (request.form.get("rewrite_body") or "").strip()[:2000]

    def back(text, ok=False):
        params = {"flash": text, "ok": "1"} if ok else {"flash": text}
        return redirect(url_for("index", **params) + (f"#{anchor}" if anchor.isalnum() else ""))

    if not reviewer:
        return back("Add your name at the top first, so every decision records who made it.")
    if action not in ("approve", "send_back", "rewrite"):
        abort(400)
    if action == "send_back" and not comment:
        return back("A send-back needs a comment.")
    if action == "rewrite" and not rewrite:
        return back("Your version is empty.")
    try:
        message_id = int(request.form.get("message_id", ""))
    except ValueError:
        abort(400)

    conn = connect()
    try:
        msg = current_message(conn, company)
        if msg is None:
            return back("That company has no message.")
        if msg["id"] != message_id:
            # The draft changed while the page was open: never record a decision on a draft you did not see.
            return back(f"The message for {company} changed while you were reviewing. Nothing was saved; read the new draft.")
        conn.execute(
            """INSERT INTO decisions (agency_id, company, message_id, action, comment, rewrite_body, decided_by, decided_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (A, company, message_id, action, comment or None, rewrite if action == "rewrite" else None,
             reviewer, datetime.now(timezone.utc).isoformat()))
        conn.commit()
    finally:
        conn.close()
    done = {"approve": "Approved", "send_back": "Sent back", "rewrite": "Your version saved"}[action]
    return back(f"{done}: {company}.", ok=True)


def _decision_rows(conn):
    return conn.execute(
        """SELECT d.*, m.version, m.body AS message_body FROM decisions d JOIN messages m ON m.id = d.message_id
           WHERE d.agency_id=? ORDER BY d.id DESC""", (A,)).fetchall()


@app.get("/decisions")
def decisions():
    conn = connect()
    try:
        rows = [{**dict(r), "when": uk_time(r["decided_at"])} for r in _decision_rows(conn)]
        return render_template_string(DECISIONS_PAGE, rows=rows)
    finally:
        conn.close()


@app.get("/decisions.json")
def decisions_json():
    conn = connect()
    try:
        return jsonify([dict(r) for r in _decision_rows(conn)])
    finally:
        conn.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Northbeam review page")
    ap.add_argument("--lan", action="store_true", help="listen on the local network so a phone on the same Wi-Fi can open it")
    ap.add_argument("--port", type=int, default=5000)
    args = ap.parse_args(argv)
    host = "0.0.0.0" if args.lan else "127.0.0.1"
    print(f"Review page: http://{'<this-computer-ip>' if args.lan else '127.0.0.1'}:{args.port}")
    app.run(host=host, port=args.port, debug=False)


if __name__ == "__main__":
    main()
