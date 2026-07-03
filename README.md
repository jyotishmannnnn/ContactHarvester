# ContactHarvester

A **completely free, open-source** desktop **lead-intelligence platform** that
discovers and *ranks* public contacts — emails, phones, names, positions,
LinkedIn, locations — for companies and people, using only publicly available
information.

The goal is **quality over quantity**: instead of dumping every `info@` it can
find, ContactHarvester scores each contact 0-100, prioritizes decision makers
(CEO/Founder/CTO/HR/BizDev), profiles the company behind each domain, and tells
you *why* a lead is worth contacting.

No paid APIs. No premium services. No subscriptions. Works offline for the
parsing/NLP/scoring/validation stages (only the web fetch needs internet).

> ⚖️ **Use responsibly.** Only collect publicly available data and respect each
> site's Terms of Service and applicable privacy laws (GDPR, etc.). Inferred
> email addresses are guesses and are clearly labelled as such.

---

## Features

| # | Feature | How |
|---|---------|-----|
| 1 | Search companies/people | `"robotics startups India"`, `"Professors IIT Bombay"`, … |
| 2 | Ranked multi-engine search | DuckDuckGo + Bing, merged, then **re-ranked** to prefer company/startup-DB/official sources and drop blogs/news/social |
| 3 | **Smart crawl** | Follows only high-value pages (contact/about/team/leadership/careers) + PDFs; skips blog/news/tag/archive |
| 3b | **Directory-following** | When a page is a listicle/directory ("Top 20 AI Companies…", Crunchbase, builtin) it is **followed out to the real company sites it links** — turns useless listing-only searches into real leads |
| 4 | Email discovery | Regex, `mailto:`, PDFs, de-obfuscation (`name (at) x (dot) com`) |
| 5 | Pattern + role inference | Learns `first.last@` and infers `ceo@`/`founder@`/`hr@`… — all clearly flagged, never mixed with verified |
| 6 | **Contact scoring (0-100)** | Weighted model: title, email prefix, page type, validation, domain match, depth |
| 7 | **Decision-maker detection** | Priority buckets: Decision Maker / HR / BizDev / Relevant / Generic / Low |
| 8 | **Page classification** | company / news / blog / directory / forum / gov / university / docs / github / personal → lowers confidence for non-company sources |
| 9 | **Domain intelligence** | Company name, industry, country, employee estimate, technologies, LinkedIn/GitHub/careers, HQ, description |
| 10 | **150-word company summary** | Structured, offline NLP, with a suggested outreach reason |
| 11 | Multi-stage validation | Regex → DNS → MX → SMTP → pattern/domain consistency → **Very High / High / Medium / Low / Unknown** |
| 12 | Relational model | Company → People → Emails/Phones/LinkedIn/Department, source-preserving dedup |
| 13 | Export | CSV, Excel, JSON, SQLite, **+ nested company→contacts JSON** |
| 14 | Analytics | Pages crawled/skipped, decision makers, verified/inferred, dedup reduction, avg score, validation rate |
| 15 | Resume support | SQLite-backed frontier; interrupted crawls resume exactly (auto-migrates v1 DBs) |
| 16 | Modern GUI | Dark mode, lead-score table, stat cards, quick filters, company view, preview panel, pause/resume/cancel, settings |
| 17 | Clean reusable API | `search_companies` · `crawl_company` · `discover_contacts` · `score_contact` · `validate_email` · `export_results` |
| 18 | Performance | Thread pool, per-domain rate limiting + cache, retries, UA rotation, robots.txt, no double-fetch |

---

## Architecture

```
ContactHarvester/
├── main.py                     # entry point (GUI + CLI)
├── config.yaml                 # all settings
├── requirements.txt
└── contactharvester/
    ├── api.py                  # ★ clean reusable facade (search/crawl/discover/score/validate/export)
    ├── core/
    │   ├── config.py           # typed config load/save
    │   ├── models.py           # Contact / Company / EmailRecord / PageResult + enums
    │   ├── scoring.py          # ★ 0-100 lead scoring, priority, validation confidence
    │   ├── domain_profile.py   # ★ company profiler + 150-word summary (offline)
    │   ├── analytics.py        # ★ run statistics
    │   ├── pipeline.py         # HarvestController: search→crawl→classify→(follow directories)→extract→score→profile→dedup
    │   ├── dedup.py            # source-preserving merge of duplicate contacts
    │   └── state.py            # SQLite: jobs, frontier, visited, companies, contacts (+ v1→v2 migration)
    ├── scrapers/
    │   ├── fetcher.py          # HTTP: retries, rate-limit + cache, UA rotation, robots.txt
    │   ├── classifier.py       # ★ page-type detection + listicle/aggregator + non-company domain check
    │   ├── extractor.py        # HTML/PDF → emails, phones, contacts, links, department
    │   ├── pdf_extractor.py    # pypdf text extraction
    │   └── nlp.py              # spaCy PERSON/ORG/GPE (regex fallback)
    ├── search/
    │   └── engines.py          # DuckDuckGo + Bing adapters + ranked SearchManager
    ├── email_tools/
    │   ├── validator.py        # DNS/MX/SMTP validation
    │   └── inference.py        # pattern learning + role/common mailbox inference
    ├── export/
    │   └── exporters.py        # CSV / XLSX / JSON / SQLite / nested company JSON
    ├── ui/
    │   └── app.py              # customtkinter dark GUI: scores, stat cards, filters, preview
    └── utils/
        ├── logging_conf.py     # logging + GUI log queue
        └── normalize.py        # URL/email/phone/name normalization
```

★ = added/upgraded in v2.0 (lead-intelligence release).

## Reusable API

```python
from contactharvester import api

# Ranked search
results = api.search_companies("robotics startups India")

# Full harvest (blocks until done): contacts + company profiles + analytics
outcome = api.discover_contacts("AI companies Germany", max_sites=10, validate=True)
print(outcome.analytics.decision_makers, "decision makers")
for c in outcome.contacts[:5]:
    print(c.contact_score, c.priority.value, c.email)

# Profile one company
company, pages = api.crawl_company("https://example.com")
print(company.industry, company.summary)

# Score / validate individual items
scored = api.score_contact(contact)
status, confidence = api.validate_email("jane@example.com")

# Export
api.export_results(outcome.contacts, "leads.xlsx", "xlsx")
api.export_company_json(outcome.companies, outcome.contacts, "leads.json")
```

The `HarvestController` (in `core/pipeline.py`) offers the same pipeline with
live pause/resume/cancel and progress callbacks — that's what the GUI uses.

---

## Installation

Requires **Python 3.12+**.

```bash
cd D:\Projects\ContactHarvester
python -m venv .venv
.venv\Scripts\activate           # Windows
# source .venv/bin/activate      # macOS / Linux

pip install -r requirements.txt

# Optional but recommended — enables high-quality NLP name/title extraction:
python -m spacy download en_core_web_sm
```

If the spaCy model is not installed the app still works using a regex
name/title fallback.

---

## How to use

### GUI (default) — step by step

```bash
python main.py
```

1. **Enter a query** in the left sidebar, e.g. `robotics startups India`,
   `AI companies Germany`, `Professors IIT Bombay`, `Hospitals Assam`.
2. Leave **Resume unfinished job** ticked to continue an interrupted run for the
   same query, or untick it to start fresh.
3. Press **▶ Start**. The run goes through: *search → crawl → classify →
   extract → validate → score → profile → dedup*.
4. Watch it live:
   - **Progress bar + status line** (top) show the current stage/URL.
   - **Stat cards** (contacts, decision makers, companies, verified, inferred,
     avg score, valid %, dedup) populate as it finishes.
   - **Live Logs** tab streams every fetch, skip and error.
5. **Pause / Resume / Cancel** anytime — crawl state is saved to SQLite, so
   nothing is lost.
6. **Read the results** (Results tab):
   - Sorted by **lead score** (0-100). Green = elite (≥70), grey = weak, amber =
     inferred email.
   - Click any row → the **preview panel** on the right shows the full contact
     (score, reason, department, sources) *and* its company profile + summary.
   - Click a column header to sort by it.
7. **Narrow with quick filters** (left sidebar):
   - Toggles: *Only decision makers*, *Only HR / recruiters*, *Only verified*,
     *Only company pages*, *Has email only*, *Hide inferred emails*.
   - **Min score** slider, **Country contains** box, **Text / topic** box.
8. **Companies tab**: one card per profiled company — industry, country, size,
   technologies, LinkedIn/careers links, and the 150-word summary.
9. **Export** (left sidebar): pick a format and click **Export table**
   (CSV / Excel / JSON / SQLite) or **Export nested JSON** for the
   `company → contacts` tree. Exports respect the current filters.
10. **Settings tab**: change timeouts, concurrency, crawl depth, ranking,
    "company pages only", validation and inference — **Save settings** writes
    them back to `config.yaml`.

### CLI (headless)

```bash
python main.py --cli "Manufacturing companies Chennai"
python main.py --cli "Hospitals Assam" --format xlsx --output hospitals.xlsx
python main.py --cli "AI companies Germany" --max-sites 8 --depth 1 --format nested
python main.py --cli "Professors IIT Bombay" --depth 2 --smtp
```

The CLI runs the identical pipeline and prints progress + an analytics summary,
then exports.

| Flag | Meaning |
|------|---------|
| `--format {csv,xlsx,json,sqlite,nested}` | export format (`nested` = company→contacts JSON) |
| `--output PATH` | output file (defaults to `exports/`) |
| `--depth N` | crawl depth (priority-page hops per site) |
| `--max-sites N` | cap on sites seeded from search results |
| `--no-validate` | skip email validation (faster) |
| `--smtp` | enable SMTP handshake check (slower, often blocked) |
| `--fresh` | start a new job instead of resuming |
| `--config PATH` | use an alternate `config.yaml` |

An interrupted CLI run (`Ctrl+C`) resumes by re-running the same query (omit
`--fresh`).

### Getting the best results

- **Phrase queries around companies/people**, not topics: `"AI companies
  Germany"` works; `"what is AI"` does not.
- Some queries return mostly *listicles* ("Top 20 …"). ContactHarvester detects
  these and **follows them to the real company sites** automatically — so you
  still get real leads. This can discover many companies from a few searches;
  the total is capped by `crawl.max_external_companies` (default 40).
- Install the spaCy model (`python -m spacy download en_core_web_sm`) for much
  cleaner person-name and organization extraction.
- Turn on `--smtp` (CLI) or SMTP check (Settings) only when you need
  **Very High** verification and your network/IP isn't blocked on port 25.

---

## Configuration

All behaviour is controlled by `config.yaml` (most of it also editable in the
GUI's **Settings** tab). Key knobs:

| Section | Key | Meaning |
|---------|-----|---------|
| `network` | `timeout`, `max_retries`, `retry_backoff` | HTTP resilience |
| | `rate_limit_per_domain` | min seconds between hits to one domain |
| | `global_concurrency` | max simultaneous fetches |
| | `respect_robots`, `verify_ssl` | politeness / TLS |
| | `user_agents` | rotation pool |
| `search` | `engines` | order/priority (`duckduckgo`, `bing`) |
| | `results_per_engine`, `max_sites_to_visit` | breadth caps |
| | `crawl_depth` | priority-page hops per site |
| | `rank_results`, `prefer_sources`, `avoid_sources`, `min_result_score` | result re-ranking |
| `crawl` | `priority_keywords` | pages worth following (about/team/…) |
| | `skip_keywords`, `company_pages_only` | pages to skip (blog/news/tag) |
| | `follow_directories` | follow listicles out to real company sites |
| | `max_external_companies` | global cap on directory-discovered sites (default 40) |
| | `follow_pdfs`, `max_pages_per_site` | PDF + per-site page caps |
| `email` | `validate`, `smtp_check`, `smtp_timeout`, `smtp_from` | validation |
| | `infer_patterns`, `common_mailboxes`, `role_mailboxes` | inference (`ceo@`, `info@`, …) |
| `logging` | `level`, `file`, `console` | logging |
| `export` | `default_format`, `output_dir` | export defaults |

Data (SQLite DB + rotating log) is written to `data/`; exports default to
`exports/`. Both are created automatically and are git-ignored.

---

## Lead score & validation legend

**Lead quality score (0-100)** blends role/title, email prefix, page type,
validation, domain match and crawl depth. Decision makers on a company's own
site score highest; `info@`/`press@` on a news article score lowest. The GUI
colors elite (≥70) green, mid amber/grey, and shows the score reason in the
preview panel.

**Validation confidence** combines every stage into one tier:

| Tier | Meaning |
|------|---------|
| **Very High** | SMTP-verified, non-inferred address |
| **High**      | Verified-inferred, or non-inferred with MX + on-domain |
| **Medium**    | Valid syntax + MX, some consistency signal |
| **Low**       | Weak/inferred, or invalid syntax |
| **Unknown**   | Not checked / no signal |

The underlying mechanical status (verified / likely / unknown / invalid) is
still recorded. Inferred addresses are always flagged `(inf)` and never mixed
with verified ones.

---

## What changed (v1 → v2)

v1 was a generic email scraper. v2 is a **lead-intelligence platform** focused
on *quality*:

- **Scoring & decision-maker detection** — every contact ranked 0-100 with a
  priority bucket and a human-readable reason.
- **Page classification** — company vs news/blog/directory/forum/…; non-company
  sources are down-weighted.
- **Directory-following** — listicles and directories (Crunchbase, builtin,
  "Top N companies…") are followed out to the real company sites, so
  listing-heavy searches still produce real leads (bounded by
  `crawl.max_external_companies`).
- **Domain intelligence** — per-company profile + 150-word offline summary +
  suggested outreach reason.
- **Relational model & source-preserving dedup** — Company → People, every
  source URL retained.
- **Role/pattern email inference** — `first.last@`, `ceo@`, `founder@`, only on
  real company domains, always flagged and never mixed with verified.
- **Richer validation tiers** — Very High / High / Medium / Low / Unknown.
- **Nested JSON export, analytics, reusable `api.py`**, and a redesigned GUI
  (score table, stat cards, quick filters, company view, preview panel).
- **Quality hardening** — name sanitization (drops "Managing Partner"-style
  false people), listicle/aggregator detection, de-ambiguated country and
  technology extraction.

Existing v1 SQLite databases are migrated automatically on first open.

---

## License

MIT — see `LICENSE`. Provided as-is; you are responsible for lawful use.
