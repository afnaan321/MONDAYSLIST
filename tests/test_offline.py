"""Offline self-test for the weekly-run rules (brief B2) and the core logic.

No network and no API key needed: job boards and the model are faked.
Run from the project folder:
    python -m unittest tests.test_offline -v
"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

from monday import app as review_app
from monday import classify, copywriter, db, news, progress, run, seed_builder, signals
from monday.config import AGENCY_ID as A

RUN1 = date(2026, 12, 14)
RUN2 = date(2026, 12, 21)


def seed(name, **kw):
    base = {"name": name, "hq": "London", "industry": "fintech", "stage": "Series B", "headcount": 120,
            "ats_hints": f"greenhouse:{name.lower()}", "contact_name": "", "contact_title": "", "contact_source": ""}
    return base | kw


def job(i, title, published, location="London, UK"):
    return {"ats": "greenhouse", "ats_job_id": str(i), "title": title, "location": location,
            "department": "Engineering", "url": f"https://example.com/{i}", "published": published,
            "description": f"{title} description"}


class FakeBoards:
    """Stands in for fetch.read_company. boards[name] is a job list, or None for a failed read."""
    def __init__(self, boards):
        self.boards = boards

    def __call__(self, name, hints, known_ats, known_board):
        jobs = self.boards.get(name)
        if jobs is None:
            return {"ats": None, "board": None, "board_source": None, "ok": False, "jobs": [], "error": "timeout"}
        return {"ats": "greenhouse", "board": name.lower(), "board_source": "hint", "ok": True, "jobs": jobs, "error": ""}


class FakeClient:
    """Stands in for anthropic.Anthropic: answers by title keywords and counts calls."""
    def __init__(self):
        self.calls = 0
        self.messages = SimpleNamespace(parse=self.parse)

    def parse(self, *, model, max_tokens, system, output_config, messages, output_format):
        self.calls += 1
        content = messages[0]["content"]
        usage = SimpleNamespace(input_tokens=500, output_tokens=60)
        if output_format is copywriter.Draft:
            # Like a real model, the draft depends on the facts: new facts give new words.
            facts = json.JSONDecoder().raw_decode(content[len("Facts:\n"):])[0]
            when = f" on {facts['signal_date']}" if facts["signal_date"] else ""
            note = (f"{facts['company']} posted a {facts['role_title'] or 'new'} role{when}. "
                    f"I place senior ML engineers in London. Worth connecting? Alex")
            return SimpleNamespace(parsed_output=copywriter.Draft(note=note), stop_reason="end_turn", usage=usage)
        if output_format is news.NewsRead:
            items = []
            titles = [line[len("Title: "):] for line in content.split("\n") if line.startswith("Title: ")]
            for i, t in enumerate(titles, 1):
                if "raises" in t:
                    items.append(news.NewsItem(article=i, about_this_company=True, kind="funding", event_date="2026-12-10",
                                               signal="Raised a $20M Series B to grow its London engineering team.",
                                               person_name="", person_title=""))
                elif "appoints" in t:
                    items.append(news.NewsItem(article=i, about_this_company=True, kind="leader_hire", event_date="",
                                               signal="Appointed Jane Doe as CTO.", person_name="Jane Doe", person_title="CTO"))
                else:
                    items.append(news.NewsItem(article=i, about_this_company=False, kind="none", event_date="",
                                               signal="", person_name="", person_title=""))
            return SimpleNamespace(parsed_output=news.NewsRead(items=items), stop_reason="end_turn", usage=usage)
        title = content.split("\n")[0].lower()
        fam = "ml_engineer" if "machine learning" in title else ("data_engineer" if "data engineer" in title else "software_engineer")
        sen = "staff" if "staff" in title else ("senior" if "senior" in title else "mid")
        if "head of" in title:
            sen = "head_or_above"
        call = classify.RoleCall(role_family=fam, seniority=sen, reason="fake")
        return SimpleNamespace(parsed_output=call, stop_reason="end_turn", usage=usage)


class FakeExa:
    """Stands in for the Exa search call. Only Quietco is in the news; counts calls and queries."""
    def __init__(self):
        self.calls = 0
        self.queries = []

    def __call__(self, params):
        self.calls += 1
        self.queries.append(params["query"])
        results = []
        if params["query"].startswith("Quietco,"):
            results = [
                {"url": "https://news.example.com/quietco-series-b", "title": "Quietco raises $20M Series B",
                 "publishedDate": "2026-12-10T00:00:00.000Z", "text": "Quietco, the London fintech, raised $20M."},
                {"url": "https://news.example.com/quietco-cto", "title": "Quietco appoints Jane Doe as CTO",
                 "publishedDate": "2026-12-05T00:00:00.000Z", "text": "Quietco has appointed Jane Doe as CTO."},
                {"url": "https://news.example.com/old", "title": "Quietco raises seed round",
                 "publishedDate": "2026-10-01T00:00:00.000Z", "text": "Too old for the window."},
            ]
        return {"results": results, "costDollars": {"total": 0.012}}


class WeeklyRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "test.db"
        self.conn = db.connect(self.path)
        self.client = FakeClient()
        self.seed = [seed("Lumenco"), seed("Datacorp"), seed("Orbit Freight"), seed("Flaky")]
        self.boards = {
            "Lumenco": [job(1, "Senior Machine Learning Engineer", "2026-11-10T09:00:00Z"),
                        job(2, "Senior Machine Learning Engineer", "2026-12-08T09:00:00Z"),   # repost, 28 days later
                        job(3, "Account Executive", "2026-12-01T09:00:00Z")],
            "Datacorp": [job(10, "Senior Data Engineer", "2026-12-10T09:00:00Z")],             # DE with no ML role
            "Orbit Freight": [job(20, "Staff Machine Learning Engineer", "2026-12-10T09:00:00Z")],
            "Flaky": [job(30, "Senior Machine Learning Engineer", "2026-12-11T09:00:00Z")],
        }

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def weekly(self, d, boards=None, searcher=None, seed_rows=None):
        return run.run_weekly(self.conn, d, client=self.client, model="claude-opus-5-5", max_spend=5.0,
                              reader=FakeBoards(boards or self.boards), seed_rows=seed_rows or self.seed, manual={},
                              workers=2, searcher=searcher)

    def count(self, sql, *args):
        return self.conn.execute(sql, args).fetchone()[0]

    def test_rerun_no_duplicates_and_no_second_payment(self):
        self.weekly(RUN1)
        rows, calls = self.count("SELECT COUNT(*) FROM postings"), self.client.calls
        stats = self.weekly(RUN1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM postings"), rows)
        self.assertEqual(stats["classify"]["model_calls"], 0)
        self.assertEqual(self.client.calls, calls, "a re-run must not call the model again")

    def test_disappeared_role_is_closed_not_deleted(self):
        self.weekly(RUN1)
        boards = dict(self.boards, Lumenco=[j for j in self.boards["Lumenco"] if j["ats_job_id"] != "3"])
        self.weekly(RUN2, boards)
        r = self.conn.execute("SELECT status, closed_at FROM postings WHERE ats_job_id='3'").fetchone()
        self.assertEqual((r["status"], r["closed_at"]), ("closed", RUN2.isoformat()))

    def test_failed_board_read_closes_nothing(self):
        self.weekly(RUN1)
        self.weekly(RUN2, dict(self.boards, Flaky=None))
        self.assertEqual(self.conn.execute("SELECT status FROM postings WHERE ats_job_id='30'").fetchone()[0], "open")

    def test_protected_client_excluded(self):
        self.weekly(RUN1)
        r = self.conn.execute("SELECT list, excluded_reason FROM accounts WHERE company='Orbit Freight'").fetchone()
        self.assertEqual(r["list"], "excluded")
        self.assertIn("Protected", r["excluded_reason"])

    def test_data_engineer_needs_an_ml_role(self):
        self.weekly(RUN1)
        self.assertEqual(self.conn.execute("SELECT list FROM accounts WHERE company='Datacorp'").fetchone()[0], "no_signal")

    def test_repost_detected(self):
        self.weekly(RUN1)
        line = self.conn.execute("SELECT signal_line FROM accounts WHERE company='Lumenco'").fetchone()[0]
        self.assertIn("posted again 28 days later", line)

    def test_decisions_survive_reruns_and_change_is_flagged(self):
        self.weekly(RUN1)
        msg = self.conn.execute("SELECT * FROM messages WHERE company='Lumenco'").fetchone()
        self.conn.execute("""INSERT INTO decisions (agency_id, company, message_id, action, comment, rewrite_body,
                             decided_by, decided_at) VALUES (?,?,?,?,?,?,?,?)""",
                          (A, "Lumenco", msg["id"], "approve", None, None, "Alex", "2026-12-15T10:00:00+00:00"))
        self.conn.commit()
        before = [tuple(r) for r in self.conn.execute("SELECT * FROM decisions")]
        # New facts next week (a newer role) -> a new message version
        boards = dict(self.boards, Lumenco=self.boards["Lumenco"] + [job(4, "Staff Machine Learning Engineer", "2026-12-18T09:00:00Z")])
        self.weekly(RUN2, boards)
        after = [tuple(r) for r in self.conn.execute("SELECT * FROM decisions")]
        self.assertEqual(before, after, "a run must never change the owner's decisions")
        current = review_app.current_message(self.conn, "Lumenco")
        self.assertGreater(current["version"], msg["version"])
        state = review_app.card_state(self.conn, "Lumenco", current)
        self.assertEqual(state["status"], "changed")

    def test_news_signal_contact_and_no_second_payment(self):
        exa = FakeExa()
        seeds = self.seed + [seed("Quietco")]
        boards = dict(self.boards, Quietco=[])                     # no open roles: news is the only signal
        stats = self.weekly(RUN1, boards, exa, seeds)
        self.assertEqual(stats["news"]["signals"], 2)
        r = self.conn.execute("SELECT * FROM accounts WHERE company='Quietco'").fetchone()
        self.assertEqual(r["list"], "other_signal")
        self.assertIn("Raised a $20M Series B", r["signal_line"])
        self.assertEqual(r["signal_date"], "2026-12-10")
        self.assertEqual(r["contact"], "Jane Doe, CTO")
        self.assertIn("News signal found by web search", r["check_first"])
        self.assertFalse(any(q.startswith("Orbit Freight") for q in exa.queries), "excluded companies are not searched")
        exa_calls, model_calls = exa.calls, self.client.calls
        self.weekly(RUN1, boards, exa, seeds)                      # same date again: everything cached
        self.assertEqual(exa.calls, exa_calls, "a re-run must not pay Exa again")
        self.assertEqual(self.client.calls, model_calls, "a re-run must not pay the model again")

    def test_runs_without_a_model(self):
        """No ANTHROPIC_API_KEY: rules classifier, rules news reading and templates, end to end."""
        exa = FakeExa()
        seeds = self.seed + [seed("Quietco")]
        boards = dict(self.boards, Quietco=[])
        stats = run.run_weekly(self.conn, RUN1, client=None, model="claude-opus-5-5", max_spend=5.0,
                               reader=FakeBoards(boards), seed_rows=seeds, manual={}, workers=2, searcher=exa)
        self.assertGreater(stats["classify"]["by_rules"], 0)
        self.assertEqual(self.client.calls, 0, "no model call may be made without a model")
        q = self.conn.execute("SELECT * FROM accounts WHERE company='Quietco'").fetchone()
        self.assertEqual(q["list"], "other_signal")
        self.assertTrue(q["signal_line"].startswith("Quietco raises $20M Series B"))
        self.assertEqual(q["contact"], "Jane Doe, CTO")
        lumenco = self.conn.execute("SELECT * FROM accounts WHERE company='Lumenco'").fetchone()
        self.assertEqual(lumenco["list"], "open_role")
        for m in self.conn.execute("SELECT * FROM messages"):
            self.assertIsNone(m["rule_issues"], m["body"])
            self.assertLessEqual(len(m["body"]), 300)

    def test_review_page_renders_and_records_decision(self):
        self.weekly(RUN1)
        original = db.DB_PATH
        review_app.connect = lambda: db.connect(self.path)   # point the page at the test database
        try:
            c = review_app.app.test_client()
            self.assertEqual(c.get("/").status_code, 200)
            msg = self.conn.execute("SELECT * FROM messages WHERE company='Lumenco'").fetchone()
            c.set_cookie("reviewer", "Alex")
            r = c.post("/decide", data={"company": "Lumenco", "message_id": msg["id"], "action": "send_back",
                                        "comment": "Shorter please"})
            self.assertEqual(r.status_code, 302)
            d = self.conn.execute("SELECT * FROM decisions").fetchone()
            self.assertEqual((d["action"], d["decided_by"], d["comment"]), ("send_back", "Alex", "Shorter please"))
            self.assertEqual(c.get("/decisions.json").status_code, 200)
        finally:
            review_app.connect = db.connect
            db.DB_PATH = original


    def test_loading_screen_then_list(self):
        self.weekly(RUN1)
        review_app.connect = lambda: db.connect(self.path)
        try:
            c = review_app.app.test_client()
            progress.begin()
            progress.step("boards", "3 companies")
            progress.count(1, 3)
            page = c.get("/").get_data(as_text=True)
            self.assertIn("Preparing this week's list", page)
            st = c.get("/status.json").get_json()
            self.assertEqual(st["status"], "running")
            self.assertEqual([s["state"] for s in st["steps"][:2]], ["skipped", "active"])
            self.assertEqual(st["steps"][1]["pct"], 33)
            self.assertIn("Lumenco", c.get("/list").get_data(as_text=True))   # the last list stays reachable
            progress.finish(ok=True)
            page = c.get("/").get_data(as_text=True)
            self.assertNotIn("Preparing this week's list", page)
            self.assertIn("Lumenco", page)
            progress.begin()
            progress.finish(ok=False, error="RuntimeError: boom")
            self.assertIn("The research stopped before it finished", c.get("/").get_data(as_text=True))
        finally:
            progress.reset()
            review_app.connect = db.connect


class UnitTests(unittest.TestCase):
    def test_copy_checker(self):
        facts = {"company": "Acme", "signal": "Senior ML Engineer, posted 9 Dec 2026"}
        self.assertTrue(copywriter.check_copy("I hope you're well! Acme has 45 roles. Alex", facts))
        self.assertEqual(copywriter.check_copy("Acme posted a Senior ML Engineer role on 9 Dec. Worth connecting? Alex", facts), [])

    def test_template_always_passes(self):
        facts = copywriter.build_facts("Acme", "Priya Nair, Head of Data", "Senior ML Engineer (London), posted 9 Dec 2026",
                                       date(2026, 12, 9), "open_role", "Senior ML Engineer")
        self.assertEqual(copywriter.check_copy(copywriter.template_note(facts), facts), [])

    def test_burst(self):
        d = date(2026, 12, 14)
        ps = [{"title": f"Backend Engineer {i}", "location": "London", "status": "open", "places": 0,
               "role_family": "software_engineer", "first_published": (d - timedelta(days=i)).isoformat(),
               "latest_published": (d - timedelta(days=i)).isoformat()} for i in range(1, 5)]
        self.assertEqual(len(signals.compute(ps, d).bursts), 1)

    def test_old_event_in_new_article_is_ignored(self):
        start, end = date(2026, 11, 14), date(2026, 12, 14)
        arts = [{"url": "u", "title": "t", "published": date(2026, 12, 10), "text": ""}]
        old = [{"article": 1, "about_this_company": True, "kind": "funding", "event_date": "2026-09-01",
                "signal": "Raised a Series A", "person_name": "", "person_title": ""}]
        self.assertEqual(news.interpret(arts, old, start, end)["signals"], [])
        new = [dict(old[0], event_date="")]                        # no date stated: the article's date is used
        self.assertEqual(news.interpret(arts, new, start, end)["signals"][0]["date"], date(2026, 12, 10))

    def test_news_leader_must_be_allowed_contact(self):
        leaders = [{"name": "Sam Lee", "title": "Head of Talent", "url": "u", "date": date(2026, 12, 1)},
                   {"name": "Kim Ray", "title": "VP Engineering", "url": "u", "date": date(2026, 12, 1)}]
        self.assertEqual(news.choose_leader({"headcount": 200}, leaders)["name"], "Kim Ray")
        self.assertIsNone(news.choose_leader({"headcount": 60}, leaders), "under 100 staff only the CTO")

    def test_seed_builder_rules(self):
        art = {"url": "https://example.com/a", "published": date(2026, 6, 1)}
        base = {"company": "Acme Ltd", "hq_city": "London", "hq_country": "UK", "industry": "fintech",
                "round": "Series A", "round_date": "2025-03-01", "amount": "$10M", "headcount": "",
                "what_they_do": "payments software"}
        found = [(art, base),
                 (art, dict(base, company="Acme", round="Series B", round_date="2026-05-01")),   # later round wins
                 (art, dict(base, company="Parisco", hq_city="Paris")),
                 (art, dict(base, company="Tinyco", headcount="12"))]
        best, dropped = seed_builder.candidates(found, include_us=False)
        self.assertEqual(list(best), ["acme"])
        self.assertEqual(best["acme"]["stage_hint"], "Series B")
        self.assertEqual(sum(dropped.values()), 2)
        rows = seed_builder.compare_with_seed(best, [{"name": "ACME", "stage": "Series A"}])
        self.assertEqual(rows[0]["status"], "in_seed_stage_differs")

    def test_rules_classifier(self):
        def yes(title, description=""):
            return classify.classify_rules({"title": title, "department": "Engineering", "description": description})["places"]
        self.assertEqual(yes("Senior Machine Learning Engineer"), 1)
        self.assertEqual(yes("Staff ML Platform Engineer"), 1)
        self.assertEqual(yes("Senior Data Engineer"), 1)        # the company-level DE rule is applied later
        self.assertEqual(yes("Senior Software Engineer, Machine Learning"), 1)
        self.assertEqual(yes("Senior AI Engineer", "You will train and fine-tune models in PyTorch."), 1)
        self.assertEqual(yes("Senior AI Engineer", "Build product features on top of the OpenAI API."), 0)
        self.assertEqual(yes("Head of Machine Learning"), 0)
        self.assertEqual(yes("Machine Learning Engineer II"), 0)
        self.assertEqual(yes("Senior Data Scientist"), 0)
        self.assertEqual(yes("Engineering Manager, ML"), 0)

    def test_news_rules_reader(self):
        c = {"name": "Conduct", "industry": "b2b_saas", "hq": "London"}
        arts = [{"title": t, "text": "", "published": date(2026, 12, 10), "url": f"https://example.com/{i}"}
                for i, t in enumerate(["Conduct raises $100M Series B to expand its London team | Sifted",
                                       "Conduct appoints Jane Doe as CTO",
                                       "Conductive inks market grows",
                                       "Conduct launches new AI agent"])]
        items = news.read_rules(c, arts)
        self.assertEqual([i["kind"] for i in items], ["funding", "leader_hire", "none", "other"])
        self.assertEqual(items[0]["signal"], "Conduct raises $100M Series B to expand its London team")
        self.assertEqual((items[1]["person_name"], items[1]["person_title"]), ("Jane Doe", "CTO"))

    def test_templates_follow_the_copy_rules(self):
        news_facts = copywriter.build_facts("Conduct", "Henry Thompson, CTO", "Conduct raises $100M Series B to expand its London team",
                                            date(2026, 12, 10), "other_signal", "")
        note = copywriter.template_note(news_facts)
        self.assertEqual(copywriter.check_copy(note, news_facts), [])
        self.assertTrue(note.startswith("Henry, ") and '"Conduct raises $100M Series B' in note)
        repost = copywriter.build_facts("Lumen Ledger", "Priya Nair, Head of Data Science",
                                        "Senior ML Engineer, Fraud (London), posted 2 Dec 2026; first posted 9 Nov 2026, posted again 23 days later",
                                        date(2026, 12, 2), "open_role", "Senior ML Engineer, Fraud")
        note = copywriter.template_note(repost)
        self.assertEqual(copywriter.check_copy(note, repost), [])
        self.assertIn("went back up on 2 Dec, 23 days after", note)

    def test_seed_rules_read_headlines(self):
        batch = [{"title": "London-based payments startup Acme Pay raises $20M Series B", "text": "Acme Pay builds payment and lending tools.",
                  "published": date(2026, 6, 1), "url": "u1"},
                 {"title": "The 10 biggest UK funding rounds this week", "text": "", "published": date(2026, 6, 1), "url": "u2"}]
        items = seed_builder.extract_rules(batch)
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual((it["company"], it["hq_city"], it["industry"], it["round"], it["amount"]),
                         ("Acme Pay", "London", "fintech", "Series B", "$20M"))

    def test_us_waits_for_week_3(self):
        from monday import config
        self.assertFalse(config.in_geography("New York, NY", date(2026, 12, 14)))
        self.assertTrue(config.in_geography("New York, NY", date(2026, 12, 21)))


if __name__ == "__main__":
    unittest.main()
