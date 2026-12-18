"""The review page, and the one-command start.

    python start.py                    the usual way: checks the setup, then runs this file
    python -m monday.app               opens the page and runs this week's research in the background
    python -m monday.app --no-run      opens the page with the last finished list, no research
    python -m monday.app --lan         also reachable from a phone on the same Wi-Fi
    other options: --port 5001, --no-browser, --no-news

While the research runs, the page shows a loading screen with each step (seed list, job
boards, sorting roles, news, ranking, messages, reports). When it finishes, the page
turns into this week's list by itself.

Per company: the signal, the contact, the message, and three actions: approve, send
back with a comment, or write your own version. Every decision is a new row in
`decisions` (who, when, what); nothing is overwritten, so the history can always be
read back at /decisions and /decisions.json.
"""
from __future__ import annotations

import argparse
import json
import logging
import socket
import sqlite3
import sys
import threading
import traceback
import webbrowser
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlparse

from flask import Flask, abort, jsonify, redirect, render_template_string, request, url_for

from . import config, exa, progress
from .copywriter import MAX_CHARS
from .db import connect
from .rank import SCORE_SENTENCE

A = config.AGENCY_ID
app = Flask(__name__)
NAME_COOKIE = "reviewer"
SEED_REFRESH_DAYS = 7          # the one-command start refreshes the seed list once a week
FILTERS = [("all", "All"), ("pending", "Waiting"), ("approved", "Approved"), ("sent_back", "Sent back"),
           ("rewritten", "Own version"), ("changed", "Changed since approved")]
LIST_LABEL = {"open_role": "Open role", "other_signal": "Other signal"}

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


def nice_date(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        d = date.fromisoformat(str(iso)[:10])
    except ValueError:
        return str(iso)
    return f"{d.day} {d.strftime('%b %Y')}"


def host_of(url: str | None) -> str:
    if not url:
        return ""
    h = urlparse(url).netloc or url
    return h[4:] if h.startswith("www.") else h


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
        return {"status": "pending", "label": "Waiting for review"}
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


def run_facts(run) -> dict:
    """Short facts about a finished run for the page header, from its stored stats."""
    try:
        st = json.loads(run["stats"] or "{}")
    except (TypeError, ValueError):
        st = {}
    parts = []
    if st.get("companies"):
        parts.append(f"{st['companies']} companies")
    f = st.get("fetch") or {}
    if f:
        parts.append(f"{f.get('boards_ok', 0)} job boards read")
    c = st.get("classify") or {}
    if c.get("candidates") is not None:
        parts.append(f"{c['candidates']} roles checked")
    n = st.get("news") or {}
    if "signals" in n:
        parts.append(f"{n['signals']} news signals")
    spend = (n.get("exa") or {}).get("spend_usd")
    if spend is not None:
        parts.append(f"Exa ${float(spend):.2f}")
    cities = "London, Manchester, New York and Boston" if st.get("us_in_scope") else "London and Manchester"
    return {"parts": parts, "pilot_week": st.get("pilot_week"), "cities": cities,
            "finished": uk_time(run["finished_at"]), "run_date": nice_date(run["run_date"])}


# ---------------------------------------------------------------- the research run in the background
_job_lock = threading.Lock()
_job_thread: threading.Thread | None = None


def research_job(opts: dict) -> None:
    """Seed list (once a week) -> weekly run -> reports. Runs in a background thread."""
    from . import export, run, seed_builder       # imported here so the page starts fast
    try:
        if opts.get("no_seed"):
            progress.skip("seed", "Skipped")
        elif not exa.api_key():
            progress.skip("seed", "Skipped: no Exa key")
        else:
            conn = connect()
            try:
                last = seed_builder.last_refresh(conn)
            finally:
                conn.close()
            if last is not None and datetime.now(timezone.utc) - last < timedelta(days=SEED_REFRESH_DAYS):
                progress.skip("seed", f"Up to date: refreshed {uk_time(last.isoformat())}")
            else:
                progress.step("seed", "Searching funding news for Series A to C companies")
                rc = seed_builder.main(["--merge"])
                if rc != 0:
                    progress.warn("The seed list was not refreshed (the console says why). "
                                  "This week's run used the current list.")

        rc = run.main(["--no-news"] if opts.get("no_news") else [])
        if rc != 0:
            raise RuntimeError(f"the weekly run stopped with code {rc}; the console window says why")

        progress.step("reports", "Top 20, lists, client message and spend, in the reports folder")
        try:
            if export.main([]) != 0:
                progress.warn("The reports were not written; the console window says why.")
        except PermissionError:
            progress.warn("A file in the reports folder is open in another program (Excel?). "
                          "Close it and press Run research again to rewrite the reports.")
        progress.finish(ok=True)
    except BaseException as e:  # noqa: BLE001 - the page must show the failure, whatever it was
        traceback.print_exc()
        progress.finish(ok=False, error=f"{type(e).__name__}: {e}")


def start_job(opts: dict) -> bool:
    """Start the research in the background unless it is already running."""
    global _job_thread
    with _job_lock:
        if _job_thread is not None and _job_thread.is_alive():
            return False
        progress.begin()                          # before the thread starts, so the first page shows the loader
        _job_thread = threading.Thread(target=research_job, args=(dict(opts),), name="research", daemon=True)
        _job_thread.start()
        return True


# ---------------------------------------------------------------- templates
CSS = """
:root{
  --bg:#f7f7f7; --surface:#fff; --subtle:#f2f2f2; --line:#e4e4e4; --line-2:#d0d0d0;
  --text:#161616; --text-2:#4d4d4d; --text-3:#7a7a7a;
  --go:#1e7a46; --go-hover:#17643a;          /* approve */
  --back:#b45309; --back-hover:#92400e;      /* send back */
  --primary:#1f4fd1; --primary-hover:#1a41ad;/* run, save */
  --radius:8px;
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--text);
  font:14px/1.5 "Segoe UI",system-ui,-apple-system,Roboto,"Helvetica Neue",Arial,sans-serif;
  font-variant-numeric:tabular-nums}
a{color:inherit;text-decoration:underline;text-decoration-color:var(--line-2);text-underline-offset:2px}
a:hover{text-decoration-color:var(--text)}
.wrap{max-width:1160px;margin:0 auto;padding:0 24px}
.topbar{background:var(--surface);border-bottom:1px solid var(--line)}
.topbar .wrap{display:flex;align-items:center;justify-content:space-between;gap:16px;min-height:56px;flex-wrap:wrap;padding-top:8px;padding-bottom:8px}
.brand{display:flex;align-items:center;gap:10px;text-decoration:none}
.mark{width:26px;height:26px;border-radius:6px;background:var(--text);color:#fff;display:grid;place-items:center;font-weight:700;font-size:13px}
.brand b{font-weight:600}
.brand span{color:var(--text-3)}
.tools{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.who{display:flex;align-items:center;gap:6px}
.who label{color:var(--text-3);font-size:13px}
input[type=text],textarea{font:inherit;color:var(--text);background:var(--surface);border:1px solid var(--line-2);border-radius:6px;padding:7px 10px}
input[type=text]:focus,textarea:focus{outline:2px solid var(--text);outline-offset:-1px;border-color:var(--text)}
.who input{width:150px}
textarea{width:100%;min-height:120px;resize:vertical;line-height:1.55}
.btn{font:inherit;font-weight:600;display:inline-flex;align-items:center;justify-content:center;gap:6px;
  height:34px;padding:0 14px;border-radius:6px;border:1px solid transparent;cursor:pointer;text-decoration:none;white-space:nowrap;
  list-style:none;user-select:none}
.btn::-webkit-details-marker{display:none}
.btn:focus-visible{outline:2px solid var(--text);outline-offset:2px}
.btn-go{background:var(--go);color:#fff}.btn-go:hover{background:var(--go-hover)}
.btn-back{background:var(--surface);color:var(--back);border-color:var(--back)}.btn-back:hover{background:#fdf6ee}
.btn-back-solid{background:var(--back);color:#fff}.btn-back-solid:hover{background:var(--back-hover)}
.btn-primary{background:var(--primary);color:#fff}.btn-primary:hover{background:var(--primary-hover)}
.btn-quiet{background:var(--surface);color:var(--text);border-color:var(--line-2)}.btn-quiet:hover{background:var(--subtle)}
.btn-text{background:none;border:0;color:var(--text-3);font-weight:500;padding:0 6px}.btn-text:hover{color:var(--text)}
.head{padding:28px 0 8px}
.eyebrow{font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--text-3);font-weight:600}
h1{font-size:24px;line-height:1.25;font-weight:650;margin:4px 0 6px;letter-spacing:-.01em}
.meta{color:var(--text-2);font-size:13px}
.meta .dot{color:var(--line-2);padding:0 6px}
.facts{margin-top:4px;color:var(--text-3);font-size:13px}
.tabs{display:flex;gap:0;margin:20px 0 16px;border-bottom:1px solid var(--line);overflow-x:auto}
.tabs a{display:inline-flex;gap:8px;align-items:center;padding:10px 14px;margin-bottom:-1px;text-decoration:none;color:var(--text-3);
  border-bottom:2px solid transparent;white-space:nowrap;font-weight:500}
.tabs a:hover{color:var(--text)}
.tabs a.on{color:var(--text);border-bottom-color:var(--text)}
.tabs .n{font-size:12px;background:var(--subtle);border:1px solid var(--line);border-radius:10px;padding:0 7px;color:var(--text-2)}
.notice{border:1px solid var(--line-2);background:var(--surface);border-radius:var(--radius);padding:12px 14px;margin:0 0 16px;
  display:flex;gap:12px;align-items:flex-start;justify-content:space-between}
.notice.dark{background:var(--text);color:#fff;border-color:var(--text)}
.notice.dark a{color:#fff}
.notice ul{margin:4px 0 0;padding-left:18px}
.notice .t{font-weight:600}
.card{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);margin:0 0 12px;scroll-margin-top:16px}
.card:target{border-color:var(--text)}
.card-h{display:flex;align-items:center;gap:12px;padding:14px 18px;border-bottom:1px solid var(--line)}
.rank{font-size:13px;color:var(--text-3);font-weight:600;width:26px}
.co{font-size:16px;font-weight:650;letter-spacing:-.005em}
.tag{font-size:12px;color:var(--text-2);border:1px solid var(--line-2);border-radius:999px;padding:1px 9px;white-space:nowrap}
.score{margin-left:auto;font-size:13px;color:var(--text-3);white-space:nowrap}
.score b{color:var(--text);font-weight:600}
.card-b{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.1fr)}
.col{padding:16px 18px}
.col+.col{border-left:1px solid var(--line)}
.f{margin:0 0 14px}
.f:last-child{margin-bottom:0}
.k{display:block;font-size:11.5px;letter-spacing:.05em;text-transform:uppercase;color:var(--text-3);font-weight:600;margin-bottom:3px}
.v{color:var(--text)}
.sm{font-size:13px;color:var(--text-2)}
.xs{font-size:12.5px;color:var(--text-3)}
details.checks summary{cursor:pointer;font-size:13px;color:var(--text-2);list-style:none;display:inline-flex;gap:6px;align-items:center}
details.checks summary::-webkit-details-marker{display:none}
details.checks summary::before{content:"";width:0;height:0;border-left:5px solid var(--text-3);border-top:4px solid transparent;border-bottom:4px solid transparent;transition:transform .15s}
details.checks[open] summary::before{transform:rotate(90deg)}
details.checks ul{margin:8px 0 0;padding-left:18px;color:var(--text-2);font-size:13px}
details.checks li{margin:2px 0}
.msg-h{display:flex;justify-content:space-between;gap:8px;align-items:baseline;margin-bottom:6px}
.msg{white-space:pre-wrap;border:1px solid var(--line);background:var(--subtle);border-radius:6px;padding:12px 14px;font-size:14.5px;line-height:1.6}
.msg.muted{background:var(--surface);color:var(--text-2)}
.status{display:inline-flex;align-items:center;gap:7px;font-size:12.5px;color:var(--text-2);margin:10px 0 0}
.status i{width:8px;height:8px;border-radius:50%;background:var(--line-2);display:inline-block}
.status.approved i{background:var(--go)} .status.sent_back i{background:var(--back)} .status.rewritten i{background:var(--primary)}
.status.changed{color:#fff;background:var(--text);border-radius:999px;padding:2px 10px 2px 8px}
.status.changed i{background:#fff}
.history{margin-top:10px}
.actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px;align-items:flex-start}
.actions form{margin:0}
.actions details{order:0}
.actions details[open]{order:2;flex-basis:100%;border:1px solid var(--line-2);border-radius:var(--radius);padding:12px;background:var(--surface)}
.actions details[open] > summary{display:flex;width:100%;height:auto;padding:0;margin:0 0 10px;border:0;background:none;color:var(--text);justify-content:flex-start}
.actions details[open] > summary::after{content:"Cancel";margin-left:auto;font-weight:500;color:var(--text-3);font-size:13px}
.form-row{display:flex;justify-content:flex-end;gap:8px;margin-top:8px}
.empty{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);padding:40px 24px;text-align:center;color:var(--text-2)}
.empty h2{font-size:17px;color:var(--text);margin:0 0 6px}
.foot{padding:16px 0 40px;color:var(--text-3);font-size:13px;display:flex;gap:16px;flex-wrap:wrap}
code{font:12.5px/1.4 Consolas,"SFMono-Regular",Menlo,monospace;background:var(--subtle);border:1px solid var(--line);border-radius:4px;padding:1px 5px}
@media (max-width:860px){
  .wrap{padding:0 14px}
  .card-b{grid-template-columns:1fr}
  .col+.col{border-left:0;border-top:1px solid var(--line)}
  .card-h{flex-wrap:wrap;padding:12px 14px}
  .col{padding:14px}
  .who input{width:120px}
  h1{font-size:21px}
}
"""

LIST_PAGE = """<!doctype html>
<html lang="en-GB"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><link rel="icon" href="data:,">
<title>Monday List · Northbeam</title>
<style>__CSS__</style></head><body>
<div class="topbar"><div class="wrap">
  <a class="brand" href="{{ url_for('list_view') }}"><span class="mark">N</span><b>Northbeam</b><span>Monday List</span></a>
  <div class="tools">
    <form class="who" method="post" action="{{ url_for('set_name') }}">
      <label for="who">Reviewing as</label>
      <input id="who" type="text" name="name" placeholder="Your name" value="{{ reviewer }}" required maxlength="60">
      <button class="btn btn-quiet" type="submit">Save</button>
    </form>
    {% if not job.running %}
    <form method="post" action="{{ url_for('refresh') }}"><button class="btn btn-primary" type="submit">Run research again</button></form>
    {% else %}
    <a class="btn btn-quiet" href="{{ url_for('index') }}">Research running…</a>
    {% endif %}
  </div>
</div></div>

<div class="wrap">
  <div class="head">
    <div class="eyebrow">This week's list</div>
    {% if run %}
    <h1>{{ cards_all|length }} accounts to review</h1>
    <div class="meta">Researched {{ facts.finished }} (London time)
      {% if facts.pilot_week %}<span class="dot">·</span>Pilot week {{ facts.pilot_week }}{% endif %}
      <span class="dot">·</span>{{ facts.cities }}</div>
    {% if facts.parts %}<div class="facts">{{ facts.parts|join(' · ') }}</div>{% endif %}
    {% else %}
    <h1>No list yet</h1>
    {% endif %}
  </div>

  {% if flash %}<div class="notice {{ 'dark' if flash_ok else '' }}"><div>{{ flash }}</div></div>{% endif %}

  {% if job.status == 'failed' %}
  <div class="notice"><div><div class="t">The research stopped before it finished</div>
    <div class="sm">{{ job.error }}</div>
    <div class="xs">The console window has the details.{% if run %} The list below is from the last finished run.{% endif %}</div></div>
    <form method="post" action="{{ url_for('refresh') }}"><button class="btn btn-primary" type="submit">Try again</button></form></div>
  {% elif job.running %}
  <div class="notice"><div><div class="t">Research is running</div>
    <div class="sm">The list below is from the last finished run. It updates when the new run is done.</div></div>
    <a class="btn btn-quiet" href="{{ url_for('index') }}">See progress</a></div>
  {% elif job.status == 'done' and job.warnings %}
  <div class="notice"><div><div class="t">Finished, with {{ job.warnings|length }} note{{ '' if job.warnings|length == 1 else 's' }}</div>
    <ul class="sm">{% for w in job.warnings %}<li>{{ w }}</li>{% endfor %}</ul></div></div>
  {% endif %}

  {% if not run %}
  <div class="empty">
    {% if job.running %}<h2>Research is running</h2><p><a href="{{ url_for('index') }}">See progress</a></p>
    {% else %}<h2>No finished run yet</h2><p>Run this week's research to build the list. It takes a few minutes.</p>
    <form method="post" action="{{ url_for('refresh') }}"><button class="btn btn-primary" type="submit">Run research now</button></form>{% endif %}
  </div>
  {% else %}

  <nav class="tabs">
    {% for key, label in filters %}{% if key != 'changed' or counts.changed %}
    <a class="{{ 'on' if show == key else '' }}" href="{{ url_for('list_view', show=key) }}">{{ label }} <span class="n">{{ counts[key] }}</span></a>
    {% endif %}{% endfor %}
  </nav>

  {% if not cards %}<div class="empty"><h2>Nothing here</h2><p>No account in this view. <a href="{{ url_for('list_view') }}">Show all</a></p></div>{% endif %}

  {% for c in cards %}
  <section class="card" id="c{{ c.rank }}">
    <div class="card-h">
      <span class="rank">{{ '%02d'|format(c.rank) }}</span>
      <span class="co">{{ c.company }}</span>
      <span class="tag">{{ list_label.get(c.list, c.list) }}</span>
      <span class="score">Score <b>{{ '%.1f'|format(c.score or 0) }}</b></span>
    </div>
    <div class="card-b">
      <div class="col">
        <div class="f"><span class="k">Signal</span>
          <div class="v">{{ c.signal_line }}</div>
          <div class="xs">{{ c.signal_day or 'No date' }}{% if c.source_url %} · <a href="{{ c.source_url }}" target="_blank" rel="noopener">{{ c.source_host }} ↗</a>{% endif %}</div>
        </div>
        <div class="f"><span class="k">Contact</span>
          <div class="v">{{ c.contact }}</div>
          {% if c.contact_why %}<div class="xs">{{ c.contact_why }}</div>{% endif %}
        </div>
        {% if c.check_first %}
        <div class="f"><details class="checks"><summary>Check before sending ({{ c.check_first|length }})</summary>
          <ul>{% for n in c.check_first %}<li>{{ n }}</li>{% endfor %}</ul></details></div>
        {% endif %}
      </div>
      <div class="col">
        {% if c.msg %}
        <div class="msg-h"><span class="k">{{ c.msg['channel'] or 'First message' }} · draft v{{ c.msg['version'] }}</span>
          <span class="xs">{{ c.msg['body']|length }} / {{ max_chars }}</span></div>
        <div class="msg">{{ c.msg['body'] }}</div>
        {% else %}
        <div class="sm">No message drafted for this account.</div>
        {% endif %}

        <div class="status {{ c.state.status }}"><i></i>{{ c.state.label }}</div>
        {% if c.state.status == 'changed' %}
          <div class="history"><span class="k">You approved v{{ c.state.decided_version }}</span><div class="msg muted">{{ c.state.decided_body }}</div></div>
        {% endif %}
        {% if c.state.decision and c.state.decision['comment'] %}
          <div class="history"><span class="k">Your comment</span><div class="sm">{{ c.state.decision['comment'] }}</div></div>
        {% endif %}
        {% if c.state.decision and c.state.decision['rewrite_body'] %}
          <div class="history"><span class="k">Your version</span><div class="msg muted">{{ c.state.decision['rewrite_body'] }}</div></div>
        {% endif %}

        {% if c.msg %}
        <div class="actions">
          <form method="post" action="{{ url_for('decide') }}">
            <input type="hidden" name="company" value="{{ c.company }}"><input type="hidden" name="message_id" value="{{ c.msg['id'] }}">
            <input type="hidden" name="action" value="approve"><input type="hidden" name="anchor" value="c{{ c.rank }}"><input type="hidden" name="show" value="{{ show }}">
            <button class="btn btn-go" type="submit">Approve</button>
          </form>
          <details><summary class="btn btn-back">Send back</summary>
            <form method="post" action="{{ url_for('decide') }}">
              <input type="hidden" name="company" value="{{ c.company }}"><input type="hidden" name="message_id" value="{{ c.msg['id'] }}">
              <input type="hidden" name="action" value="send_back"><input type="hidden" name="anchor" value="c{{ c.rank }}"><input type="hidden" name="show" value="{{ show }}">
              <textarea name="comment" required maxlength="2000" placeholder="What should change in this message?"></textarea>
              <div class="form-row"><button class="btn btn-back-solid" type="submit">Send back</button></div>
            </form></details>
          <details><summary class="btn btn-quiet">Edit</summary>
            <form method="post" action="{{ url_for('decide') }}">
              <input type="hidden" name="company" value="{{ c.company }}"><input type="hidden" name="message_id" value="{{ c.msg['id'] }}">
              <input type="hidden" name="action" value="rewrite"><input type="hidden" name="anchor" value="c{{ c.rank }}"><input type="hidden" name="show" value="{{ show }}">
              <textarea name="rewrite_body" required maxlength="2000">{{ c.state.decision['rewrite_body'] if c.state.decision and c.state.decision['rewrite_body'] else c.msg['body'] }}</textarea>
              <div class="form-row"><button class="btn btn-primary" type="submit">Save my version</button></div>
            </form></details>
        </div>
        {% endif %}
      </div>
    </div>
  </section>
  {% endfor %}
  {% endif %}

  <div class="foot">
    {% if run %}<span>How the order is set: {{ score_sentence }}</span>{% endif %}
  </div>
  <div class="foot" style="padding-top:0">
    <a href="{{ url_for('decisions') }}">All decisions</a><a href="{{ url_for('decisions_json') }}">Decisions as JSON</a>
    <span>Nothing is sent from this page. Approved notes are sent by hand.</span>
  </div>
</div>
</body></html>"""

LOADING_PAGE = """<!doctype html>
<html lang="en-GB"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><link rel="icon" href="data:,">
<title>Preparing the list · Northbeam</title>
<noscript><meta http-equiv="refresh" content="3"></noscript>
<style>__CSS__
.stage{min-height:calc(100vh - 57px);display:grid;place-items:start center;padding:56px 16px}
.panel{width:100%;max-width:560px;background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:28px 28px 20px}
.spin{width:36px;height:36px;border-radius:50%;border:3px solid var(--line);border-top-color:var(--text);animation:r .9s linear infinite}
.spin.sm{width:14px;height:14px;border-width:2px}
@keyframes r{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion:reduce){.spin{animation-duration:2.4s}}
.lead{display:flex;gap:16px;align-items:center;margin-bottom:6px}
.lead h1{margin:0;font-size:20px}
.intro{color:var(--text-2);margin:8px 0 20px}
.steps{list-style:none;margin:0;padding:0;border-top:1px solid var(--line)}
.step{display:grid;grid-template-columns:20px 1fr auto;gap:12px;align-items:start;padding:11px 0;border-bottom:1px solid var(--line)}
.ic{width:16px;height:16px;margin-top:2px;border-radius:50%;border:1.5px solid var(--line-2);display:grid;place-items:center}
.step .label{color:var(--text-3)}
.step .detail{font-size:12.5px;color:var(--text-3);margin-top:1px}
.step .count{font-size:12.5px;color:var(--text-2);white-space:nowrap;margin-top:1px}
.bar{height:3px;background:var(--subtle);border-radius:2px;margin-top:7px;overflow:hidden}
.bar span{display:block;height:100%;background:var(--text);width:0;transition:width .4s}
.step.active .label,.step.done .label,.step.failed .label{color:var(--text)}
.step.active .label{font-weight:600}
.step.active .ic{border:2px solid var(--line);border-top-color:var(--text);animation:r .9s linear infinite}
.step.done .ic{background:var(--text);border-color:var(--text)}
.step.done .ic::after{content:"";width:6px;height:3px;border-left:1.5px solid #fff;border-bottom:1.5px solid #fff;transform:translateY(-1px) rotate(-45deg)}
.step.skipped .ic{border-style:dashed}
.step.failed .ic{background:var(--text);border-color:var(--text)}
.step.failed .ic::after{content:"!";color:#fff;font-size:11px;font-weight:700;line-height:1}
.panel-f{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-top:16px;color:var(--text-3);font-size:13px;flex-wrap:wrap}
</style></head><body>
<div class="topbar"><div class="wrap">
  <span class="brand"><span class="mark">N</span><b>Northbeam</b><span>Monday List</span></span>
  <div class="tools">{% if has_run %}<a class="btn btn-quiet" href="{{ url_for('list_view') }}">Open the last finished list</a>{% endif %}</div>
</div></div>
<div class="stage"><div class="panel">
  <div class="lead"><div class="spin" aria-hidden="true"></div>
    <div><div class="eyebrow">Researching</div><h1>Preparing this week's list</h1></div></div>
  <p class="intro">Reading job boards and the news for every company on the seed list. This usually takes three to five minutes. The list opens by itself when it is ready.</p>
  <ol class="steps" aria-live="polite">
    {% for s in job.steps %}
    <li class="step {{ s.state }}" id="step-{{ s.key }}">
      <span class="ic" aria-hidden="true"></span>
      <div><div class="label">{{ s.label }}</div><div class="detail">{{ s.detail }}</div>
        <div class="bar" {% if s.pct is none or s.state != 'active' %}hidden{% endif %}><span style="width:{{ s.pct or 0 }}%"></span></div></div>
      <span class="count">{% if s.total and s.state == 'active' %}{{ s.done }} of {{ s.total }}{% endif %}</span>
    </li>
    {% endfor %}
  </ol>
  <div class="panel-f"><span>Elapsed <b id="elapsed">{{ '%d:%02d'|format(job.elapsed_s // 60, job.elapsed_s % 60) }}</b></span>
    <span>Leave this tab open. Progress is also printed in the console window.</span></div>
</div></div>
<script>
(function () {
  var statusUrl = {{ url_for('status_json')|tojson }}, homeUrl = {{ url_for('index')|tojson }}, stopped = false;
  function mmss(s) { var m = Math.floor(s / 60), r = s % 60; return m + ":" + (r < 10 ? "0" : "") + r; }
  function paint(st) {
    document.getElementById("elapsed").textContent = mmss(st.elapsed_s || 0);
    (st.steps || []).forEach(function (s) {
      var li = document.getElementById("step-" + s.key);
      if (!li) return;
      li.className = "step " + s.state;
      li.querySelector(".detail").textContent = s.detail || "";
      var showBar = s.state === "active" && s.pct !== null && s.pct !== undefined;
      var bar = li.querySelector(".bar");
      bar.hidden = !showBar;
      bar.firstElementChild.style.width = (showBar ? s.pct : 0) + "%";
      li.querySelector(".count").textContent = (s.state === "active" && s.total) ? (s.done + " of " + s.total) : "";
    });
  }
  function tick() {
    fetch(statusUrl, { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (st) {
        if (st.status !== "running") { stopped = true; window.location.replace(homeUrl); return; }
        paint(st);
      })
      .catch(function () {})
      .then(function () { if (!stopped) setTimeout(tick, 1500); });
  }
  setTimeout(tick, 1000);
})();
</script>
</body></html>"""

DECISIONS_PAGE = """<!doctype html>
<html lang="en-GB"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><link rel="icon" href="data:,">
<title>Decisions · Northbeam</title>
<style>__CSS__
.row{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);padding:14px 16px;margin:0 0 10px}
.row-h{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap}
.row-h .when{margin-left:auto}
</style></head><body>
<div class="topbar"><div class="wrap">
  <a class="brand" href="{{ url_for('list_view') }}"><span class="mark">N</span><b>Northbeam</b><span>Monday List</span></a>
  <div class="tools"><a class="btn btn-quiet" href="{{ url_for('list_view') }}">Back to the list</a></div>
</div></div>
<div class="wrap">
  <div class="head"><div class="eyebrow">History</div><h1>All decisions ({{ rows|length }})</h1>
    <div class="meta">Every approve, send-back and rewrite, newest first. Nothing here is ever overwritten.</div></div>
  <div style="height:16px"></div>
  {% if not rows %}<div class="empty"><h2>No decisions yet</h2><p>Approve, send back or edit a message on the list and it shows here.</p></div>{% endif %}
  {% for d in rows %}
  <div class="row">
    <div class="row-h"><b>{{ d['company'] }}</b>
      <span class="status {{ d['status_class'] }}"><i></i>{{ d['action_label'] }}</span>
      <span class="xs">message v{{ d['version'] }}</span>
      <span class="xs when">{{ d['decided_by'] }} · {{ d['when'] }}</span></div>
    {% if d['comment'] %}<div class="history"><span class="k">Comment</span><div class="sm">{{ d['comment'] }}</div></div>{% endif %}
    {% if d['rewrite_body'] %}<div class="history"><span class="k">Their version</span><div class="msg muted">{{ d['rewrite_body'] }}</div></div>{% endif %}
  </div>
  {% endfor %}
  <div class="foot"><a href="{{ url_for('decisions_json') }}">Decisions as JSON</a></div>
</div>
</body></html>"""

LIST_PAGE = LIST_PAGE.replace("__CSS__", CSS)
LOADING_PAGE = LOADING_PAGE.replace("__CSS__", CSS)
DECISIONS_PAGE = DECISIONS_PAGE.replace("__CSS__", CSS)
ACTION_LABEL = {"approve": ("Approved", "approved"), "send_back": ("Sent back", "sent_back"),
                "rewrite": ("Own version", "rewritten")}


# ---------------------------------------------------------------- routes
def job_view() -> dict:
    snap = progress.snapshot()
    snap["running"] = snap["status"] == "running"
    return snap


def render_list():
    conn = connect()
    try:
        run = latest_run(conn)
        cards = []
        counts = {k: 0 for k, _ in FILTERS}
        if run:
            rows = conn.execute("SELECT * FROM accounts WHERE agency_id=? AND run_id=? AND rank IS NOT NULL ORDER BY rank",
                                (A, run["id"])).fetchall()
            for r in rows:
                msg = current_message(conn, r["company"])
                state = card_state(conn, r["company"], msg)
                counts[state["status"]] += 1
                counts["all"] += 1
                try:
                    checks = json.loads(r["check_first"] or "[]")
                except ValueError:
                    checks = []
                cards.append({**dict(r), "check_first": checks, "msg": dict(msg) if msg else None, "state": state,
                              "signal_day": nice_date(r["signal_date"]), "source_host": host_of(r["source_url"])})
        show = request.args.get("show", "all")
        if show not in counts:
            show = "all"
        shown = cards if show == "all" else [c for c in cards if c["state"]["status"] == show]
        return render_template_string(
            LIST_PAGE, run=run, facts=run_facts(run) if run else {}, cards=shown, cards_all=cards, counts=counts,
            show=show, filters=FILTERS, list_label=LIST_LABEL, max_chars=MAX_CHARS,
            reviewer=request.cookies.get(NAME_COOKIE, ""), score_sentence=SCORE_SENTENCE, job=job_view(),
            flash=request.args.get("flash", ""), flash_ok=request.args.get("ok") == "1")
    finally:
        conn.close()


@app.get("/")
def index():
    """The loading screen while the research runs, otherwise the list."""
    job = job_view()
    if job["running"]:
        conn = connect()
        try:
            has_run = latest_run(conn) is not None
        finally:
            conn.close()
        return render_template_string(LOADING_PAGE, job=job, has_run=has_run)
    return render_list()


@app.get("/list")
def list_view():
    """Always the list (the last finished run), even while new research is running."""
    return render_list()


@app.get("/status.json")
def status_json():
    resp = jsonify(job_view())
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.post("/refresh")
def refresh():
    start_job(app.config.get("RESEARCH_OPTS", {}))
    return redirect(url_for("index"))


@app.post("/name")
def set_name():
    name = (request.form.get("name") or "").strip()[:60]
    resp = redirect(url_for("list_view"))
    if name:
        resp.set_cookie(NAME_COOKIE, name, max_age=60 * 60 * 24 * 365, samesite="Lax")
    return resp


@app.post("/decide")
def decide():
    reviewer = (request.cookies.get(NAME_COOKIE) or "").strip()
    company = (request.form.get("company") or "").strip()
    action = request.form.get("action")
    anchor = (request.form.get("anchor") or "").strip()
    show = request.form.get("show") or "all"
    comment = (request.form.get("comment") or "").strip()[:2000]
    rewrite = (request.form.get("rewrite_body") or "").strip()[:2000]

    def back(text, ok=False):
        params = {"flash": text}
        if ok:
            params["ok"] = "1"
        if show in dict(FILTERS) and show != "all":
            params["show"] = show
        return redirect(url_for("list_view", **params) + (f"#{anchor}" if anchor.isalnum() else ""))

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
    except sqlite3.OperationalError as e:
        if "locked" not in str(e).lower():
            raise
        return back("The research run is saving to the database right now. Nothing was saved; try again in a minute.")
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
        rows = []
        for r in _decision_rows(conn):
            label, cls = ACTION_LABEL.get(r["action"], (r["action"], ""))
            rows.append({**dict(r), "when": uk_time(r["decided_at"]), "action_label": label, "status_class": cls})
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


# ---------------------------------------------------------------- command line
def port_free(host: str, port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def lan_address() -> str:
    """This computer's address on the local network (no packet is sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "<this-computer-ip>"
    finally:
        s.close()


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(errors="replace")   # Windows consoles: never crash on a name with an accent
    except AttributeError:
        pass
    ap = argparse.ArgumentParser(description="Northbeam Monday List: this week's research and the review page")
    ap.add_argument("--no-run", action="store_true", help="open the page with the last finished list; no research")
    ap.add_argument("--no-news", action="store_true", help="run without the Exa news search")
    ap.add_argument("--lan", action="store_true", help="listen on the local network so a phone on the same Wi-Fi can open it")
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--no-browser", action="store_true", help="do not open the browser")
    args = ap.parse_args(argv)

    host = "0.0.0.0" if args.lan else "127.0.0.1"
    local = f"http://127.0.0.1:{args.port}/"
    if not port_free(host, args.port):
        print(f"Port {args.port} is already in use. The page may already be open at {local}")
        print(f"Close the other window, or start on another port:  python start.py --port {args.port + 1}")
        return 1

    logging.getLogger("werkzeug").setLevel(logging.WARNING)   # keep the console for the research progress
    app.config["RESEARCH_OPTS"] = {"no_news": args.no_news}
    print("\nNorthbeam Monday List")
    print(f"  Page:  {local}")
    if args.lan:
        print(f"  Phone: http://{lan_address()}:{args.port}/  (same Wi-Fi)")
    print("  Stop:  Ctrl+C in this window\n")
    if args.no_run:
        print("--no-run: showing the last finished list; no research this time.")
    else:
        if not exa.api_key() and not args.no_news:
            print("EXA_API_KEY is not set: the seed refresh and the news search are skipped this time.")
        start_job(app.config["RESEARCH_OPTS"])
    if not args.no_browser:
        threading.Timer(1.0, webbrowser.open, args=(local,)).start()
    app.run(host=host, port=args.port, debug=False, threaded=True, use_reloader=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
