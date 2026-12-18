"""Exa web search: public news for "other signal" and for building the seed list.

Exa is used on its free tier with a personal key (the brief allows any public, free source).
Standard library only, like fetch.py.

    Key:   set EXA_API_KEY in the environment. It is never written to the database or a file.
    Docs:  POST https://api.exa.ai/search  (x-api-key header; dates as 2026-12-01T00:00:00.000Z)

Reliability and cost rules:
  - Every search is cached in the database by a hash of its exact parameters, so a re-run
    with the same date never pays Exa twice and returns the same results.
  - A per-run budget (ExaBudget) stops new searches once the cap is reached; cached
    searches are always free. Searches run in parallel; the database is only touched
    from the calling thread.
  - 401/403 (bad key) and 402 (out of credits) stop all further searches in the run.
    429 and 5xx are retried with a back-off. Any other failure skips that one search.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timezone

from . import progress

SEARCH_URL = "https://api.exa.ai/search"
TIMEOUT = 45
RETRIES = 2

# US$ per search with up to 10 results, and per extra result / per page of text (Exa pricing page, Dec 2026).
# Only used when a response does not report its own cost in costDollars.total.
PRICE_PER_SEARCH = {"lite": 0.004, "instant": 0.004, "fast": 0.007, "auto": 0.007, "deep-lite": 0.012, "deep": 0.012}
PRICE_PER_EXTRA_RESULT = 0.001
PRICE_PER_TEXT_PAGE = 0.001


class ExaError(Exception):
    """A search failed; the caller skips it."""


class ExaStop(ExaError):
    """Searching cannot continue this run (bad key, no credits)."""


def api_key() -> str | None:
    key = (os.environ.get("EXA_API_KEY") or "").strip()
    return key or None


def iso_start(d: date) -> str:
    return f"{d.isoformat()}T00:00:00.000Z"


def iso_end(d: date) -> str:
    return f"{d.isoformat()}T23:59:59.999Z"


def build_params(query: str, *, num_results: int = 10, category: str | None = None,
                 start: date | None = None, end: date | None = None, search_type: str = "auto",
                 text_chars: int = 1500, include_domains: list[str] | None = None,
                 exclude_domains: list[str] | None = None) -> dict:
    """The request body. Kept as a plain dict so it can be hashed for the cache."""
    body = {"query": query, "type": search_type, "numResults": int(num_results),
            "contents": {"text": {"maxCharacters": int(text_chars)}}}
    if category:
        body["category"] = category
    if start:
        body["startPublishedDate"] = iso_start(start)
    if end:
        body["endPublishedDate"] = iso_end(end)
    if include_domains:
        body["includeDomains"] = list(include_domains)
    if exclude_domains:
        body["excludeDomains"] = list(exclude_domains)
    return body


def estimate_cost(params: dict, n_results: int) -> float:
    base = PRICE_PER_SEARCH.get(params.get("type", "auto"), 0.007)
    extra = max(0, int(params.get("numResults", 10)) - 10) * PRICE_PER_EXTRA_RESULT
    text = n_results * PRICE_PER_TEXT_PAGE if params.get("contents", {}).get("text") else 0.0
    return base + extra + text


def search_http(params: dict, key: str) -> dict:
    """One POST to Exa. Returns the parsed JSON. Raises ExaStop or ExaError."""
    data = json.dumps(params).encode("utf-8")
    headers = {"x-api-key": key, "Content-Type": "application/json", "Accept": "application/json",
               "User-Agent": "monday-list/1.0"}
    last = ""
    for attempt in range(RETRIES + 1):
        req = urllib.request.Request(SEARCH_URL, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:  # noqa: BLE001
                pass
            if e.code in (401, 403):
                raise ExaStop(f"Exa rejected the key (HTTP {e.code}): check EXA_API_KEY") from None
            if e.code == 402:
                raise ExaStop("Exa says the account is out of credits (HTTP 402)") from None
            if e.code in (429, 500, 502, 503, 504) and attempt < RETRIES:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise ExaError(f"HTTP {e.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError, UnicodeDecodeError) as e:
            last = f"{type(e).__name__}: {e}"
            if attempt < RETRIES:
                time.sleep(2.0 * (attempt + 1))
                continue
    raise ExaError(last or "unknown network error")


class ExaBudget:
    """Counts what this run spent on Exa and refuses new searches past the cap. Thread-safe."""

    def __init__(self, cap_usd: float):
        self.cap = float(cap_usd)
        self.spent = 0.0
        self.searches = 0
        self.cached = 0
        self.failed = 0
        self.stopped = ""
        self._lock = threading.Lock()

    def can_spend(self) -> bool:
        with self._lock:
            return not self.stopped and self.spent < self.cap

    def add(self, cost: float) -> None:
        with self._lock:
            self.spent += cost
            self.searches += 1

    def summary(self) -> dict:
        return {"searches": self.searches, "cached": self.cached, "failed": self.failed,
                "spend_usd": round(self.spent, 4), "cap_usd": self.cap, "stopped": self.stopped or None}


def cache_key(agency_id: str, params: dict) -> str:
    return hashlib.sha256((agency_id + "|" + json.dumps(params, sort_keys=True)).encode("utf-8")).hexdigest()


def search_many(conn, agency_id: str, jobs: list[tuple[str, dict]], budget: ExaBudget, searcher,
                workers: int = 4) -> dict[str, dict]:
    """Run many searches: cached ones are read straight away, the rest go out in parallel.

    jobs: [(purpose, params), ...]. Returns {cache_key: response} for every search that
    succeeded or was cached. Database reads and writes stay on the calling thread.
    The budget is checked before each new search is sent, so a run can overshoot the cap
    by a few searches (a few cents) while the last ones are in flight.
    """
    from concurrent.futures import ThreadPoolExecutor

    out: dict[str, dict] = {}
    todo: list[tuple[str, str, dict]] = []
    seen: set[str] = set()
    for purpose, params in jobs:
        key = cache_key(agency_id, params)
        if key in seen:
            continue
        seen.add(key)
        row = conn.execute("SELECT response FROM exa_searches WHERE agency_id=? AND cache_key=?",
                           (agency_id, key)).fetchone()
        if row is not None:
            budget.cached += 1
            out[key] = json.loads(row["response"])
        else:
            todo.append((key, purpose, params))

    def call(item):
        key, purpose, params = item
        if not budget.can_spend():
            return key, purpose, params, None, "skipped"
        try:
            return key, purpose, params, searcher(params), ""
        except ExaStop as e:
            budget.stopped = str(e)
            return key, purpose, params, None, str(e)
        except ExaError as e:
            return key, purpose, params, None, str(e)

    skipped = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for i, (key, purpose, params, resp, err) in enumerate(pool.map(call, todo), 1):
            progress.count(i, len(todo))
            if resp is None:
                if err == "skipped":
                    skipped += 1
                elif err:
                    budget.failed += 1
                    if not budget.stopped:
                        print(f"  ! Exa search failed ({purpose}): {err[:150]}")
                continue
            results = resp.get("results") or []
            try:
                cost = float((resp.get("costDollars") or {}).get("total"))
            except (TypeError, ValueError):
                cost = estimate_cost(params, len(results))
            budget.add(cost)
            conn.execute(
                """INSERT OR REPLACE INTO exa_searches (agency_id, cache_key, purpose, params, response, n_results,
                       cost_usd, created_at) VALUES (?,?,?,?,?,?,?,?)""",
                (agency_id, key, purpose, json.dumps(params, sort_keys=True), json.dumps(resp), len(results), cost,
                 datetime.now(timezone.utc).isoformat()))
            out[key] = resp
            if i % 25 == 0:
                conn.commit()
                print(f"  ...{i}/{len(todo)} Exa searches done (${budget.spent:.3f} so far)")
    conn.commit()
    if skipped and not budget.stopped:
        budget.stopped = f"Exa spend cap ${budget.cap:.2f} reached; {skipped} searches skipped"
    return out


def make_searcher(key: str):
    return lambda params: search_http(params, key)


def result_day(r: dict) -> date | None:
    """An Exa result's publishedDate as a date, or None."""
    v = r.get("publishedDate")
    if not v:
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None
