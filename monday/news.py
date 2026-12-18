"""Weekly "other signal" from public news, found with Exa and read by the model.

For each company that is in scope this week (not excluded, HQ in this week's geography):
  1. One Exa news search, limited to the last 30 days (cached by its exact parameters).
  2. Free filter: keep articles that carry a date inside the window and name the company.
  3. One model call reads up to 3 of those articles and says, per article, whether it is
     really about this company and what happened (cached by a hash of what was sent).
     With no model, read_rules() reads the headlines instead (company named in the
     headline, and a headline that says what happened), at no cost.
  4. Code applies the rules: funding rounds, new engineering or data leaders and stated
     engineering growth become an "other signal"; layoffs and acquisitions become a
     "check first" note; an event older than 30 days is ignored even if the article is new.

A named leader hired in the news can become the contact when the seed list has none,
with the article as the public source. Every news signal carries a "check first" note,
because a model read it and a human should open the source before anything is sent.
"""
from __future__ import annotations

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel

from . import config, exa
from .classify import cost_usd

PROMPT_VERSION = "news-v1"

INDUSTRY_LABEL = {"fintech": "fintech", "healthtech": "healthtech", "b2b_saas": "B2B software"}

NewsKind = Literal["funding", "leader_hire", "expansion", "layoffs", "acquired", "other", "none"]


class NewsItem(BaseModel):
    article: int
    about_this_company: bool
    kind: NewsKind
    event_date: str
    signal: str
    person_name: str
    person_title: str


class NewsRead(BaseModel):
    items: list[NewsItem]


SYSTEM = """You read news articles for a recruitment agency that places senior machine learning and data engineers with startups.

For each article, decide whether it is about the named company, and what kind of event it reports:
- funding: the company raised a funding round.
- leader_hire: the company hired or appointed a CTO, VP or Head of Engineering, Director of Engineering, Head of Data, Head of ML or AI, or Chief Data Officer.
- expansion: the company says it will grow its engineering, data or AI team, or is opening a new office or tech hub.
- layoffs: the company is cutting staff or closing a team.
- acquired: the company was acquired or agreed to be acquired.
- other: about the company, but none of the above (product launches, partnerships, awards, customer wins).
- none: not about this company.

Fields:
- article: the article number you were given.
- about_this_company: true only if the article is clearly about the named company. Use the description you are given (industry and city) to tell apart companies with similar names. If unsure, false.
- kind: one of the kinds above. Use "none" when about_this_company is false.
- event_date: when the event happened or was announced, as YYYY-MM-DD, only if the article states it. Otherwise an empty string.
- signal: one plain sentence of at most 25 words saying what happened, using only facts stated in the article, for example "Raised a $40M Series B led by Accel to hire engineers in London." No opinions, no adjectives, no guesses.
- person_name and person_title: for leader_hire only, the person appointed and their title exactly as written. Otherwise empty strings.

Return one item per article, in the order given. Use only what the articles say."""


# ---------------------------------------------------------------- search
def in_scope(company: dict, run_date: date) -> bool:
    """HQ in this week's geography (a blank HQ is searched, so nothing is silently dropped)."""
    hq = company.get("hq") or ""
    return not hq or config.in_geography(hq, run_date)


def news_query(company: dict) -> str:
    industry = INDUSTRY_LABEL.get(company.get("industry") or "", "technology")
    where = company.get("hq") or "the UK"
    return (f"{company['name']}, the {industry} company in {where}: funding round, new CTO or "
            f"engineering leader, or plans to grow its engineering team")


def search_params(company: dict, run_date: date) -> dict:
    start = run_date - timedelta(days=config.SIGNAL_MAX_AGE_DAYS)
    return exa.build_params(news_query(company), num_results=config.NEWS_RESULTS_PER_COMPANY, category="news",
                            start=start, end=run_date, search_type=config.EXA_SEARCH_TYPE,
                            text_chars=config.NEWS_TEXT_CHARS * 2)


def name_pattern(name: str) -> re.Pattern:
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(name.strip())}(?![A-Za-z0-9])", re.I)


def pick_articles(name: str, resp: dict | None, start: date, end: date) -> list[dict]:
    """Free filter: dated inside the window, names the company, no duplicate URLs."""
    if not resp:
        return []
    pat = name_pattern(name)
    out, seen = [], set()
    for r in resp.get("results") or []:
        url = (r.get("url") or "").strip()
        d = exa.result_day(r)
        if not url or url in seen or d is None or not (start <= d <= end):
            continue
        title = r.get("title") or ""
        text = " ".join((r.get("text") or "").split())
        if not (pat.search(title) or pat.search(text)):
            continue
        seen.add(url)
        out.append({"url": url, "title": title, "published": d, "text": text[:config.NEWS_TEXT_CHARS]})
        if len(out) >= config.NEWS_ARTICLES_TO_READ:
            break
    return out


# ---------------------------------------------------------------- model
def model_input(company: dict, articles: list[dict]) -> str:
    industry = INDUSTRY_LABEL.get(company.get("industry") or "", "technology")
    parts = [f"Company: {company['name']} ({industry}, {company.get('hq') or 'location not given'})"]
    for i, a in enumerate(articles, 1):
        parts.append(f"\nArticle {i}\nTitle: {a['title']}\nPublished: {a['published'].isoformat()}\n"
                     f"URL: {a['url']}\nText: {a['text']}")
    return "\n".join(parts)


def read_hash(company: dict, articles: list[dict], model: str) -> str:
    return hashlib.sha256(f"{model}|{PROMPT_VERSION}|{model_input(company, articles)}".encode("utf-8")).hexdigest()


def read_llm(client, company: dict, articles: list[dict], model: str) -> dict:
    """One model call for one company's articles. Raises on API errors (the caller skips the company)."""
    resp = client.messages.parse(
        model=model,
        max_tokens=3000,
        system=SYSTEM,
        output_config={"effort": "low"},
        messages=[{"role": "user", "content": model_input(company, articles)}],
        output_format=NewsRead,
    )
    read = resp.parsed_output
    items = [] if (resp.stop_reason == "refusal" or read is None) else [i.model_dump() for i in read.items]
    return {"items": items, "input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens,
            "cost_usd": cost_usd(model, resp.usage.input_tokens, resp.usage.output_tokens)}


# ---------------------------------------------------------------- reading without a model
# Used when no model is available. Strict on purpose: the company must be named in the
# headline, and the headline must say what happened. Anything unclear becomes "other",
# which never counts as a signal. The headline itself is the signal line (a fact from
# the source, never a paraphrase), and the article's publication date is the event date.
RX_ACQUIRED = re.compile(r"\b(acquired by|to be acquired|agrees? to be (acquired|sold)|sold to|snapped up by)\b", re.I)
RX_LAYOFFS = re.compile(r"\b(layoffs?|lays off|laid off|job cuts|cuts? \d+\s*(jobs|roles|staff|employees)|redundanc\w+|"
                        r"restructur\w+|shuts? down|enters? administration)\b", re.I)
RX_FUNDING = re.compile(r"\b(raises?|raised|raising|secures?|secured|closes?|closed|lands?|landed|bags?|bagged|nets?|"
                        r"announces?|completes?)\b.{0,80}?(funding|round|series [a-e]\b|seed\b|investment|[$£€]\s?\d)|"
                        r"\bseries [a-e] (funding|round|raise)\b|[$£€]\s?\d[\d.,]*\s?(m|mn|million|bn|billion|k)\b.{0,40}?\b(round|funding|raise)\b",
                        re.I)
RX_LEADER_TITLE = re.compile(r"\b(cto|chief technology officer|chief data officer|cdo|vp (of )?engineering|"
                             r"vice president (of )?engineering|head of (engineering|data|ml|machine learning|ai)|"
                             r"director of engineering|chief ai officer)\b", re.I)
RX_LEADER_VERB = re.compile(r"\b(appoints?|appointed|hires?|hired|names?|named|joins?|joined|welcomes?|promotes?|"
                            r"promoted|taps?|brings? in|new)\b", re.I)
RX_EXPANSION = re.compile(r"\b(opens?|opening|launch(es|ing)?)\b.{0,30}\b(office|hub|engineering (centre|center|hub)|"
                          r"tech (centre|center|hub))\b|\b(to |will )?(hire|hiring|recruit\w*|add|create)\s+\d+\s+"
                          r"(engineers|staff|people|jobs|roles)\b|\bexpand\w*\b.{0,30}\b(engineering|tech|data|ai|product) team\b|"
                          r"\bdoubl\w+ (its )?(headcount|team)\b", re.I)
RX_PERSON_AS = re.compile(r"\b(?:appoints?|names?|hires?|welcomes?|promotes?|taps?)\s+(?:former\s+[\w&.'-]+(?:\s+[\w&.'-]+){0,3}\s+)?"
                          r"([A-Z][a-zA-Z'’-]+(?:\s+[A-Z][a-zA-Z'’-]+){1,2})\s+as\s+(?:its\s+|new\s+|the\s+)*"
                          r"([A-Za-z][A-Za-z ,&/]+?)\s*(?:$|[.;:|(]|\s[-–—]\s|\sto\s|\sat\s|\sand\s)")
RX_SITE_SUFFIX = re.compile(r"\s+[|\-–—]\s+[^|\-–—]{2,40}$")


def clean_headline(title: str) -> str:
    t = " ".join((title or "").split())
    t = RX_SITE_SUFFIX.sub("", t)                    # "... | TechCrunch", "... - UKTN"
    return t.rstrip(" .")


def read_rules(company: dict, articles: list[dict]) -> list[dict]:
    """Same answer shape as the model's NewsRead items, from headline rules."""
    pat = name_pattern(company["name"])
    items = []
    for i, a in enumerate(articles, 1):
        head = clean_headline(a["title"])
        lead = f"{head}. {a['text'][:300]}"
        item = {"article": i, "about_this_company": bool(pat.search(head)), "kind": "none", "event_date": "",
                "signal": head, "person_name": "", "person_title": ""}
        if item["about_this_company"]:
            if RX_ACQUIRED.search(head):
                item["kind"] = "acquired"
            elif RX_LAYOFFS.search(head):
                item["kind"] = "layoffs"
            elif RX_FUNDING.search(head):
                item["kind"] = "funding"
            elif RX_LEADER_TITLE.search(head) and RX_LEADER_VERB.search(head):
                item["kind"] = "leader_hire"
                m = RX_PERSON_AS.search(head) or RX_PERSON_AS.search(lead)
                if m and RX_LEADER_TITLE.search(m.group(2)):
                    item["person_name"], item["person_title"] = m.group(1).strip(), m.group(2).strip(" ,")
            elif RX_EXPANSION.search(head):
                item["kind"] = "expansion"
            else:
                item["kind"] = "other"
        items.append(item)
    return items


# ---------------------------------------------------------------- rules
def _day(s: str) -> date | None:
    try:
        return date.fromisoformat((s or "").strip()[:10])
    except ValueError:
        return None


def fmt(d: date) -> str:
    return f"{d.day} {d.strftime('%b %Y')}"


def interpret(articles: list[dict], items: list[dict], start: date, end: date) -> dict:
    """The model's reading -> signals, warnings and leaders. All the rules live here, in code."""
    out = {"signals": [], "warnings": [], "leaders": []}
    seen_kinds = set()
    for it in items:
        idx = int(it.get("article") or 0) - 1
        if not (0 <= idx < len(articles)) or not it.get("about_this_company"):
            continue
        a = articles[idx]
        kind = it.get("kind")
        text = " ".join((it.get("signal") or "").split())[:220].rstrip(".")
        if not text:
            continue
        when = _day(it.get("event_date") or "")
        if when is None or when > end:
            when = a["published"]                 # no date stated, or a date in the future: use publication
        if when < start:
            continue                              # an old event in a new article is not a fresh signal
        if kind in config.NEWS_KINDS_THAT_COUNT and kind not in seen_kinds:
            seen_kinds.add(kind)                  # several articles on the same round count once
            out["signals"].append({"signal": text, "date": when, "url": a["url"], "kind": "other_signal",
                                   "source": "news", "news_kind": kind})
        elif kind in config.NEWS_KINDS_TO_WARN:
            out["warnings"].append(f"News, {fmt(when)}: {text}. Check before contacting ({a['url']})")
        if kind == "leader_hire" and (it.get("person_name") or "").strip() and (it.get("person_title") or "").strip():
            out["leaders"].append({"name": it["person_name"].strip(), "title": it["person_title"].strip(),
                                   "url": a["url"], "date": when})
    return out


LEADER_TITLES = re.compile(r"\b(cto|chief technology|chief data|vp|vice president|head of|director of)\b", re.I)
TECH_SCOPE = re.compile(r"\b(cto|chief technology|chief data|engineering|data|machine learning|ml|ai|technology|platform)\b", re.I)
TALENT = re.compile(r"\b(talent|recruit\w*|people|hr|human resources|acquisition)\b", re.I)
CTO_TITLE = re.compile(r"\b(cto|chief technology)\b", re.I)


def choose_leader(company: dict, leaders: list[dict]) -> dict | None:
    """A leader from the news who is an allowed contact under the intake form and call notes."""
    hc = company.get("headcount")
    for p in leaders:
        title = p["title"]
        if TALENT.search(title) or not (LEADER_TITLES.search(title) and TECH_SCOPE.search(title)):
            continue
        if hc is not None and hc < config.CTO_BELOW_HEADCOUNT and not CTO_TITLE.search(title):
            continue                              # under 100 staff the CTO is the decision maker
        return p
    return None


# ---------------------------------------------------------------- the weekly pass
def collect(conn, agency_id: str, companies: list[dict], run_date: date, searcher, client, model: str,
            exa_cap: float, llm_cap: float, workers: int = 4) -> tuple[dict, dict]:
    """Returns (stats, {company name: {"signals": [...], "warnings": [...], "leaders": [...]}})."""
    start = run_date - timedelta(days=config.SIGNAL_MAX_AGE_DAYS)
    budget = exa.ExaBudget(exa_cap)
    stats = {"companies": len(companies), "with_articles": 0, "articles": 0, "model_calls": 0, "cached_reads": 0,
             "rule_reads": 0,
             "errors": 0, "skipped_budget": 0, "spend_usd": 0.0, "signals": 0, "warnings": 0, "leaders": 0}
    by_company: dict[str, dict] = {}
    if not companies:
        stats["exa"] = budget.summary()
        return stats, by_company

    params = {c["name"]: search_params(c, run_date) for c in companies}
    responses = exa.search_many(conn, agency_id, [(f"news:{n}", p) for n, p in params.items()], budget, searcher,
                                workers=workers)
    stats["exa"] = budget.summary()

    reads: dict[str, dict] = {}                   # company -> stored model output
    todo = []
    for c in companies:
        resp = responses.get(exa.cache_key(agency_id, params[c["name"]]))
        arts = pick_articles(c["name"], resp, start, run_date)
        if not arts:
            continue
        stats["with_articles"] += 1
        stats["articles"] += len(arts)
        if client is None:                        # no model: read the headlines with rules (free)
            reads[c["name"]] = {"articles": arts, "items": read_rules(c, arts)}
            stats["rule_reads"] += 1
            continue
        h = read_hash(c, arts, model)
        row = conn.execute("SELECT output FROM news_reads WHERE agency_id=? AND read_hash=?", (agency_id, h)).fetchone()
        if row is not None:
            stats["cached_reads"] += 1
            reads[c["name"]] = {"articles": arts, "items": json.loads(row["output"])}
        else:
            todo.append((c, arts, h))

    if todo and client is not None:
        import anthropic
        stop = ""
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            for begin in range(0, len(todo), max(1, workers)):
                if stats["spend_usd"] >= llm_cap:
                    stats["skipped_budget"] = len(todo) - begin
                    stop = f"model spend cap reached (${llm_cap:.2f} left for news this run)"
                    break
                batch = todo[begin:begin + max(1, workers)]
                futures = {pool.submit(read_llm, client, c, arts, model): (c, arts, h) for c, arts, h in batch}
                fatal = False
                for fut in as_completed(futures):
                    c, arts, h = futures[fut]
                    try:
                        res = fut.result()
                    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
                        stats["errors"] += 1
                        stop, fatal = f"model unavailable ({type(e).__name__})", True
                        continue
                    except Exception as e:  # noqa: BLE001 - skip this company; it is retried next run
                        stats["errors"] += 1
                        print(f"  ! news read failed for {c['name']}: {type(e).__name__}: {str(e)[:120]}")
                        continue
                    conn.execute(
                        """INSERT OR REPLACE INTO news_reads (agency_id, read_hash, company, output, input_tokens,
                               output_tokens, cost_usd, created_at) VALUES (?,?,?,?,?,?,?,?)""",
                        (agency_id, h, c["name"], json.dumps(res["items"]), res["input_tokens"], res["output_tokens"],
                         res["cost_usd"], datetime.now(timezone.utc).isoformat()))
                    reads[c["name"]] = {"articles": arts, "items": res["items"]}
                    stats["model_calls"] += 1
                    stats["spend_usd"] += res["cost_usd"]
                conn.commit()
                if fatal:
                    stats["skipped_budget"] = len(todo) - begin - len(batch)
                    break
        if stop:
            stats["stopped"] = stop

    for name, r in reads.items():
        found = interpret(r["articles"], r["items"], start, run_date)
        by_company[name] = found
        stats["signals"] += len(found["signals"])
        stats["warnings"] += len(found["warnings"])
        stats["leaders"] += len(found["leaders"])
    stats["spend_usd"] = round(stats["spend_usd"], 4)
    return stats, by_company
