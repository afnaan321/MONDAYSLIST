# The Monday List: Northbeam's weekly signal engine

Every Monday it reads the public job boards of about 180 target companies and checks the news. It sorts every company into **open role**, **other signal** or **no signal**. Then it ranks the top 20, each with an allowed contact and a first LinkedIn note in Alex's voice, on a phone-friendly page where Alex approves, sends back or rewrites each note.

## Run it (Windows PowerShell, Python 3.10+)

```powershell
python start.py
```

That one command installs anything missing, reads the Exa key from `EXA_API_KEY` or a git-ignored `.env` file (it asks once if neither exists), and opens http://127.0.0.1:5000. While this week's research runs in the background, the page shows each step with a progress bar. This takes three to five minutes, and then the page turns into the list. The seed list is refreshed from funding news once a week. The job boards, the news, the ranking, the messages and `reports/` are refreshed on every start. A start on a new day spends about $1.30 of Exa credit, and a restart on the same day reuses the cached searches. Use `--no-run` to open the last list without new research, and `--lan` to open it from a phone on the same Wi-Fi.

The same steps one at a time, plus the tests and the eval:

```powershell
python -m unittest tests.test_offline -v   # offline self-test, no keys needed
python -m monday.seed_builder --merge      # refresh the seed list from funding news
python -m monday.run                       # weekly run; safe to repeat
python -m monday.export                    # reports/: top 20, lists, client message, spend
python -m monday.app --no-run              # the review page only
python -m evals.make_label_sheet           # label evals/labels.csv by hand, then:
python -m evals.run_eval                   # writes evals/report.md
```

This submission runs with **no model key**. The classifier, the news reader, the seed reader and the message writer each have a rules version that runs locally at no cost. The Claude path (`claude-opus-5-5`) is built in and covered by the offline tests, and switches on by itself when `ANTHROPIC_API_KEY` is set.

The weekly run also takes these flags: `--no-llm` (force rules), `--no-news` (skip Exa) and `--date 2026-12-21` (run as if it were that day).

## Decisions and reasons

- **Stack: Python, SQLite and Flask.** One command, nothing to host, easy to change live.
- **The call notes win over the brief.**
  - London and Manchester first; New York and Boston from week 3 (w/c 21 Dec).
  - Data Engineer roles count only when an ML role is open. No "Head of" roles.
  - Contacts are never the talent team.
  - Protected clients are off limits for 12 months from the end of their last-fee month. Copperline is protected until Alex confirms its date.
  - Every rule lives in `monday/config.py`.
- **Safe re-runs.**
  - Postings are upserted on board and job ID, and a role that disappears is marked closed.
  - A failed board read changes nothing.
  - Every model answer and every Exa search is cached by a hash of exactly what was sent, so a re-run never pays twice.
  - The run never writes to `decisions`.
- **Classifier.** A free keyword prefilter goes first. Then `classify_rules` reads the title, department and description:
  - It finds the role family: ML, ML platform, data engineering, data science, research or other.
  - It finds the seniority from the title, or from the years of experience asked for.
  - For an "AI Engineer" title, it counts as ML work only if the description shows model work (training, fine-tuning, PyTorch, inference and so on).

  The "Northbeam places this" rule is applied in code. With a key, the model gets the same fields, never the company or location. Its prompts are in [PROMPTS.md](PROMPTS.md).
- **Signals.**
  - Open roles posted in the last 30 days.
  - Reposts: the same role 21 or more days apart.
  - Bursts: 4 or more roles in one function within 30 days.
  - News found by Exa. A headline counts only if it names the company and says what happened: a funding round, a new engineering leader or team growth. The headline itself becomes the signal line, so nothing is paraphrased. Layoffs and acquisitions only add warnings.
- **Score:** *a company ranks higher the more senior ML roles it has open (up to three count) and the newer they are, with extra points when a role was reposted, it is hiring fast or the news shows a fresh funding round or engineering leader; a named hiring manager breaks ties.*
- **Copy.**
  - A LinkedIn connection note, which Alex says works best. With no model, a template is chosen to match the signal: a new role, a repost with its gap in days, hiring fast, or a quoted news headline.
  - A checker blocks banned openers, compliments, promises, "lists or campaigns" and any number not in the facts. A plain template is the fallback.
  - Notes are rewritten only when the facts change. Old versions are kept, and the page shows "Changed since you approved it".
- **Model choice.** None for this run, because no API key was available. The rules classifier costs $0 per 100 postings, and its precision and recall against the title-only keyword baseline are in [evals/report.md](evals/report.md), on the hand-labelled `evals/labels.csv`. The report also covers the main error patterns. Where the rules fail, mostly vague titles such as "AI Engineer" or "Software Engineer, Data", is where Claude Opus 5.5 would be worth adding, at roughly a cent per posting. Model spend for Part B was **$0**, against the $25 cap.

## Seed list method

The first 178 companies were drafted with an AI assistant from general knowledge of Series A–C fintech, healthtech and B2B SaaS companies, so their stages started unverified.

`monday.seed_builder` checks and extends the list from public funding news:
1. It runs 27 Exa searches (place × industry × round, last 24 months).
2. Rules read single-company headlines such as "Acme raises $20M Series B" for the company, round, amount, city and industry. The model does this instead when a key is set.
3. Code keeps only companies that fit the ICP and records each source URL in `stage_source`.

Rows whose stage disagrees with the news are listed in `data/seed_candidates.csv` for a human to check. They are never changed automatically. Headcount has no free reliable source, so a company without one carries a "check first" note.

## 30 agencies on one database

Every row of an agency's own data (companies, postings, accounts, messages, decisions) carries `agency_id`, and every query filters on it. On Postgres, row-level security would enforce that filter in the database itself, so a faulty query still cannot read another agency's rows. Each agency's review page would open through its own signed link tied to its `agency_id`, which keeps "no login" without sharing data. Public data (job postings, news, classification results) can be shared across agencies to save cost, but lists, messages and decisions never are. Each agency's rules (geography, protected clients, ICP) would move from `config.py` into a settings table.

## What breaks first at 30 agencies

1. **The rules are in code.** A second agency means editing `config.py`.
2. **Anyone with the review page URL can approve.**
3. **SQLite has a single writer.** Thirty runs at 9:00 on Monday would queue.
4. **Exa's free tier covers about four agencies.**
5. **Job-board rate limits,** unless postings are fetched once and shared across agencies.
6. **Rules need upkeep.** The rules classifier and headline reader would need tuning per agency niche. That is where a model pays for itself.

## What was cut, and why

- **Follow-ups and email sequences.** The first touch is a LinkedIn note.
- **Reply tracking, Slack alerts, Bullhorn sync and a CV formatter.** Out of scope in the brief.
- **Hosting.** It runs locally.
- **Paid enrichment.** It isn't allowed, so a job title stands in where no public name was found.

## How AI was used

- **Building it.** Built with Claude (Anthropic) as a coding and writing partner. Claude drafted the architecture, code, tests, prompts and documents.
- **Afnaan's part.** Afnaan set the scope, did and verified the Part A research (every source was opened), ran and fixed the code, labelled the eval set by hand and reviewed the copy.
- **Inside the system.** Exa provides public search. Rules do the classifying, reading and drafting for this submission. The Claude path is built and tested offline with a fake model, but was not run: no key was available. Every output is checked by rules in code and shown to Alex before anything is sent.
