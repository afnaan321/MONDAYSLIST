"""SQLite storage: one file, no server, so the whole system runs with one command.

Every table carries agency_id (see the README for how this scales to many agencies).

Rules the weekly run keeps (brief B2):
  - postings are upserted on (agency_id, ats, ats_job_id): a re-run never duplicates rows
  - classifications are cached by a hash of exactly what is sent to the model:
    a re-run never pays twice for the same posting
  - a posting that disappears from its board is marked closed, never deleted
  - the weekly run never writes to `decisions`; only the review page does
  - messages are versioned: a changed message is a new row; old rows stay
  - Exa searches and the model's reading of news articles are cached the same way:
    a re-run with the same date never pays for them twice
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "monday.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agency_id TEXT NOT NULL,
    run_date TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    stats TEXT
);

CREATE TABLE IF NOT EXISTS companies (
    agency_id TEXT NOT NULL,
    name TEXT NOT NULL,
    hq TEXT, industry TEXT, stage TEXT, headcount INTEGER,
    ats TEXT, board TEXT,
    board_source TEXT,                         -- hint (from seed file) | guess (slug guessed)
    contact_name TEXT, contact_title TEXT, contact_source TEXT,
    last_fetch_ok INTEGER, last_fetch_error TEXT,
    PRIMARY KEY (agency_id, name)
);

CREATE TABLE IF NOT EXISTS postings (
    agency_id TEXT NOT NULL,
    ats TEXT NOT NULL,
    ats_job_id TEXT NOT NULL,
    company TEXT NOT NULL,
    title TEXT NOT NULL,
    location TEXT, department TEXT, url TEXT, description TEXT,
    first_published TEXT,                      -- earliest date this job id was published (YYYY-MM-DD)
    latest_published TEXT,                     -- latest publish date the board reported for this id
    published_source TEXT,                     -- ats | first_seen (board gave no date)
    first_seen_run INTEGER, last_seen_run INTEGER,
    status TEXT NOT NULL DEFAULT 'open',       -- open | closed
    closed_at TEXT,
    classify_hash TEXT,                        -- set once classified; joins to classifications
    PRIMARY KEY (agency_id, ats, ats_job_id)
);
CREATE INDEX IF NOT EXISTS postings_company ON postings (agency_id, company, status);

CREATE TABLE IF NOT EXISTS classifications (
    classify_hash TEXT PRIMARY KEY,            -- hash of model + prompt version + fields sent
    model TEXT, prompt_version TEXT,
    role_family TEXT, seniority TEXT, places INTEGER, reason TEXT,
    input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS accounts (
    agency_id TEXT NOT NULL,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    company TEXT NOT NULL,
    list TEXT NOT NULL,                        -- open_role | other_signal | no_signal | excluded
    excluded_reason TEXT,
    score REAL, rank INTEGER,
    signal_line TEXT, signal_date TEXT, source_url TEXT,
    contact TEXT, contact_why TEXT, check_first TEXT,
    PRIMARY KEY (agency_id, run_id, company)
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agency_id TEXT NOT NULL,
    company TEXT NOT NULL,
    version INTEGER NOT NULL,
    facts_hash TEXT NOT NULL,                  -- hash of the facts the draft was written from
    channel TEXT, body TEXT NOT NULL,
    rule_issues TEXT,                          -- copy-rule problems found by the checker, if any
    created_run INTEGER, created_at TEXT,
    UNIQUE (agency_id, company, version)
);

CREATE TABLE IF NOT EXISTS exa_searches (
    agency_id TEXT NOT NULL,
    cache_key TEXT NOT NULL,                   -- hash of agency + the exact request body
    purpose TEXT,                              -- e.g. "news:Xelix" or "seed:London fintech Series B"
    params TEXT, response TEXT,
    n_results INTEGER, cost_usd REAL,
    created_at TEXT,
    PRIMARY KEY (agency_id, cache_key)
);

CREATE TABLE IF NOT EXISTS news_reads (
    agency_id TEXT NOT NULL,
    read_hash TEXT NOT NULL,                   -- hash of model + prompt version + company + articles sent
    company TEXT,
    output TEXT,                               -- the model's structured answer (JSON)
    input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL,
    created_at TEXT,
    PRIMARY KEY (agency_id, read_hash)
);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agency_id TEXT NOT NULL,
    company TEXT NOT NULL,
    message_id INTEGER NOT NULL REFERENCES messages(id),
    action TEXT NOT NULL CHECK (action IN ('approve', 'send_back', 'rewrite')),
    comment TEXT,
    rewrite_body TEXT,
    decided_by TEXT NOT NULL,
    decided_at TEXT NOT NULL
);
"""


def connect(path: Path | str = DB_PATH) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")   # the review page can read while a run writes
    conn.executescript(SCHEMA)
    return conn
