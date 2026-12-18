"""Read open roles from public Greenhouse, Lever and Ashby job boards.

Standard library only. Each board returns its jobs as public JSON; no login,
no scraping of HTML pages.

Reliability rules:
  - A board that answers 200 is a successful read, even with zero jobs.
  - Anything else (404, timeout, bad JSON) is a failed read. The weekly run
    never closes postings for a company whose board could not be read, so a
    network blip cannot wipe out a week of open roles.
  - A slug that was only guessed is accepted only if it returns at least one job,
    and it is flagged for a human to confirm.
"""
from __future__ import annotations

import html
import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

UA = {"User-Agent": "monday-list/1.0 (reads public job boards)", "Accept": "application/json"}
TIMEOUT = 20
RETRIES = 2


@dataclass
class BoardRead:
    ok: bool                      # True only if the board answered 200 with valid JSON
    jobs: list = field(default_factory=list)
    error: str = ""


def get_json(url: str) -> tuple[int, object]:
    """Returns (http_status, parsed_json). Status 0 means a network or parsing failure."""
    last_error = None
    for attempt in range(RETRIES + 1):
        req = urllib.request.Request(url, headers=UA)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < RETRIES:
                time.sleep(1.5 * (attempt + 1))
                continue
            return e.code, None
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError, UnicodeDecodeError) as e:
            last_error = e
            if attempt < RETRIES:
                time.sleep(1.5 * (attempt + 1))
                continue
    return 0, str(last_error)


def strip_html(s: str | None) -> str:
    if not s:
        return ""
    s = html.unescape(s)              # Greenhouse sends HTML-escaped HTML
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def iso_from_ms(ms) -> str | None:
    if not ms:
        return None
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def read_greenhouse(slug: str) -> BoardRead:
    status, data = get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true")
    if status != 200 or not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        return BoardRead(False, error=f"greenhouse:{slug} http {status}")
    jobs = []
    for j in data["jobs"]:
        jobs.append({
            "ats": "greenhouse", "ats_job_id": str(j["id"]),
            "title": (j.get("title") or "").strip(),
            "location": ((j.get("location") or {}).get("name") or "").strip(),
            "department": ", ".join(d.get("name", "") for d in (j.get("departments") or [])),
            "url": j.get("absolute_url") or "",
            # first_published = when the job first went live. updated_at moves on any edit, so it is not used.
            "published": j.get("first_published"),
            "description": strip_html(j.get("content"))[:4000],
        })
    return BoardRead(True, jobs)


def read_lever(slug: str) -> BoardRead:
    for host in ("api.lever.co", "api.eu.lever.co"):
        status, data = get_json(f"https://{host}/v0/postings/{slug}?mode=json")
        if status == 200 and isinstance(data, list):
            jobs = []
            for j in data:
                cats = j.get("categories") or {}
                loc = cats.get("location") or ", ".join(cats.get("allLocations") or [])
                jobs.append({
                    "ats": "lever", "ats_job_id": str(j["id"]),
                    "title": (j.get("text") or "").strip(),
                    "location": (loc or "").strip(),
                    "department": cats.get("team") or cats.get("department") or "",
                    "url": j.get("hostedUrl") or "",
                    "published": iso_from_ms(j.get("createdAt")),
                    "description": (j.get("descriptionPlain") or "")[:4000],
                })
            return BoardRead(True, jobs)
    return BoardRead(False, error=f"lever:{slug} not found on US or EU host")


def read_ashby(slug: str) -> BoardRead:
    status, data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=false")
    if status != 200 or not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        return BoardRead(False, error=f"ashby:{slug} http {status}")
    jobs = []
    for j in data["jobs"]:
        if j.get("isListed") is False:
            continue
        locs = [j.get("location") or ""] + [(s or {}).get("location", "") for s in (j.get("secondaryLocations") or [])]
        jobs.append({
            "ats": "ashby", "ats_job_id": str(j["id"]),
            "title": (j.get("title") or "").strip(),
            "location": "; ".join(l for l in locs if l),
            "department": j.get("department") or j.get("team") or "",
            "url": j.get("jobUrl") or "",
            "published": j.get("publishedAt"),
            "description": (j.get("descriptionPlain") or "")[:4000],
        })
    return BoardRead(True, jobs)


READERS = {"greenhouse": read_greenhouse, "lever": read_lever, "ashby": read_ashby}


def slug_guesses(name: str) -> list[str]:
    base = re.sub(r"[^a-z0-9 ]", "", name.lower()).strip()
    words = base.split()
    if not words:
        return []
    guesses = ["".join(words), "-".join(words)]
    return list(dict.fromkeys(g for g in guesses if g))   # de-duplicate, keep order


def parse_hints(hints: str | None) -> list[tuple[str, str]]:
    out = []
    for h in (hints or "").split(";"):
        if ":" in h:
            ats, slug = h.split(":", 1)
            ats, slug = ats.strip().lower(), slug.strip()
            if ats in READERS and slug:
                out.append((ats, slug))
    return out


def read_company(name: str, hints: str | None, known_ats: str | None, known_board: str | None) -> dict:
    """Find and read one company's board.

    Order: boards named in the seed file, then the board found on an earlier run,
    then guessed slugs. Returns ats, board, board_source, ok, jobs, error.
    """
    trusted = parse_hints(hints)
    if known_ats in READERS and known_board and (known_ats, known_board) not in trusted:
        trusted.append((known_ats, known_board))

    errors = []
    for ats, slug in trusted:
        read = READERS[ats](slug)
        if read.ok:     # a trusted board counts even with zero jobs: the company simply has none open
            source = "hint" if (ats, slug) in parse_hints(hints) else "previous_run"
            return {"ats": ats, "board": slug, "board_source": source, "ok": True, "jobs": read.jobs, "error": ""}
        errors.append(read.error)

    if trusted:
        # A board we trusted failed to answer. Do not guess other slugs (that could attach the
        # wrong company), and report a failed read so no postings get closed this week.
        return {"ats": None, "board": None, "board_source": None, "ok": False, "jobs": [], "error": "; ".join(errors)}

    for slug in slug_guesses(name):
        for ats, reader in READERS.items():
            read = reader(slug)
            if read.ok and read.jobs:
                return {"ats": ats, "board": slug, "board_source": "guess", "ok": True, "jobs": read.jobs, "error": ""}
            time.sleep(0.05)
    return {"ats": None, "board": None, "board_source": None, "ok": False, "jobs": [], "error": "no public board found"}


# ---------------------------------------------------------------- stand-alone use (Part A research helper)
def _cli(seed_path: str, out_path: str) -> None:
    """python monday/fetch.py data/seed_companies.csv out/postings.jsonl
    Reads every board in the seed file and writes one JSON line per posting."""
    import csv
    import os
    from concurrent.futures import ThreadPoolExecutor

    with open(seed_path, newline="", encoding="utf-8-sig") as f:
        rows = [r for r in csv.DictReader(f) if (r.get("name") or "").strip()]

    def task(r):
        return r["name"].strip(), read_company(r["name"].strip(), r.get("ats_hints"), None, None)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(task, rows))

    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    n = 0
    with open(out_path, "w", encoding="utf-8") as f:
        for name, read in results:
            for j in read["jobs"]:
                f.write(json.dumps(j | {"company": name, "first_published": j.get("published")}) + "\n")
                n += 1
    found = sum(1 for _, r in results if r["ok"])
    print(f"{found}/{len(rows)} companies have a readable public board; {n} postings -> {out_path}")


if __name__ == "__main__":
    import sys
    _cli(sys.argv[1] if len(sys.argv) > 1 else "data/seed_companies.csv",
         sys.argv[2] if len(sys.argv) > 2 else "out/postings.jsonl")
