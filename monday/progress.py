"""Live progress of the research run, for the loading screen on the review page.

The weekly run, the seed builder and the Exa client call step() and count() as they
work. Run from the command line, nobody reads this state and the calls cost nothing.
Run from the review page (python start.py), the page reads snapshot() every couple of
seconds and shows which step is running.

Thread-safe: the run works in a background thread while the page reads.
"""
from __future__ import annotations

import copy
import threading
import time

STEPS = [
    ("seed", "Refreshing the seed list"),
    ("boards", "Reading job boards"),
    ("classify", "Sorting the roles"),
    ("news", "Searching the news"),
    ("rank", "Ranking and choosing contacts"),
    ("messages", "Drafting first messages"),
    ("reports", "Writing the reports"),
]
_KEYS = [k for k, _ in STEPS]

_lock = threading.Lock()


def _fresh() -> dict:
    return {
        "status": "idle",                  # idle | running | done | failed
        "started_at": None,                # time.time()
        "finished_at": None,
        "error": "",
        "warnings": [],
        "current": None,
        "steps": [{"key": k, "label": label, "state": "waiting", "detail": "", "done": None, "total": None}
                  for k, label in STEPS],
    }


_state = _fresh()


def _step(key: str) -> dict | None:
    for s in _state["steps"]:
        if s["key"] == key:
            return s
    return None


def reset() -> None:
    """Back to idle, as if no run had started (used by the tests)."""
    global _state
    with _lock:
        _state = _fresh()


def begin() -> None:
    """A new run starts: every step back to waiting."""
    global _state
    with _lock:
        _state = _fresh()
        _state["status"] = "running"
        _state["started_at"] = time.time()


def is_running() -> bool:
    with _lock:
        return _state["status"] == "running"


def step(key: str, detail: str = "") -> None:
    """Mark `key` as the step now running. The step before it is done; any step
    between them that never ran is marked skipped."""
    if key not in _KEYS:
        return
    with _lock:
        idx = _KEYS.index(key)
        for s in _state["steps"][:idx]:
            if s["state"] == "active":
                s["state"] = "done"
            elif s["state"] == "waiting":
                s["state"] = "skipped"
        s = _step(key)
        s.update(state="active", detail=detail, done=None, total=None)
        _state["current"] = key


def detail(text: str) -> None:
    """Change the one-line description of the running step."""
    with _lock:
        s = _step(_state["current"]) if _state["current"] else None
        if s is not None:
            s["detail"] = text


def count(done: int, total: int) -> None:
    """How far the running step has got, for the progress bar."""
    with _lock:
        s = _step(_state["current"]) if _state["current"] else None
        if s is not None and total > 0:
            s["done"], s["total"] = max(0, min(done, total)), total


def skip(key: str, why: str = "") -> None:
    """A step that will not run this time (no key, refreshed recently, ...)."""
    if key not in _KEYS:
        return
    with _lock:
        s = _step(key)
        if s["state"] in ("waiting", "active"):
            s.update(state="skipped", detail=why, done=None, total=None)
        if _state["current"] == key:
            _state["current"] = None


def warn(text: str) -> None:
    """Something the owner should know about, shown on the page after the run."""
    with _lock:
        if text and text not in _state["warnings"]:
            _state["warnings"].append(text)


def finish(ok: bool = True, error: str = "") -> None:
    with _lock:
        for s in _state["steps"]:
            if s["state"] == "active":
                s["state"] = "done" if ok else "failed"
            elif s["state"] == "waiting" and ok:
                s["state"] = "skipped"
        _state["status"] = "done" if ok else "failed"
        _state["error"] = error
        _state["finished_at"] = time.time()
        _state["current"] = None


def snapshot() -> dict:
    """A copy of the state, with the elapsed time worked out."""
    with _lock:
        snap = copy.deepcopy(_state)
    start, end = snap["started_at"], snap["finished_at"]
    snap["elapsed_s"] = int((end or time.time()) - start) if start else 0
    for s in snap["steps"]:
        s["pct"] = int(100 * s["done"] / s["total"]) if s["done"] is not None and s["total"] else None
    return snap
