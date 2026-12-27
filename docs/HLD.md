# Job Hunter Agent — High-Level Design

**Version:** 0.3 · **Updated:** 6 Nov 2026 · **Status:** Phase 0 (Validate)
Progress lives in [TODO.md](../TODO.md).

---

## 1. Problem and goals

A twice-daily system that finds new roles and startup targets that match my profile, ranks them, and emails one actionable digest with direct links and cold-email drafts ready to review.

**Goals for v1**

- Every new matching role at ~50 Tier 1 companies (India and Europe) reaches my inbox within 12 hours of posting
- A ranked list of Tier 1 startups (YC plus top SF/NYC), with or without openings, each with a reason and an outreach angle
- 3–5 "Take your shot" company suggestions per day that improve from my replies
- $0 hosting (free tiers only), LLM spend of a few cents per run; a digest I can act on in 10 minutes

**Non-goals for v1:** auto-applying, auto-sending email, scraping LinkedIn or Naukri, anything behind a login, a web UI (the email is the UI; the tracker web app comes later, Bricks 39 and 40).

---

## 2. Requirements

**Functional**

1. Crawl jobs from all registered companies twice a day (06:47 and 17:47 IST) (every tier on the same schedule)
2. Keep only jobs first seen in this run that pass the tier's location, title and experience rules
3. Score each surviving job against my CV (score 0–100, fit label, one-line reason)
4. Track Tier 1 startups as companies, with or without openings, and detect fresh signals (funding, new batch, launch, first engineering post)
5. Draft cold emails into Gmail for review; never send
6. Send one digest email per run, grouped by tier, with a "Take your shot" section
7. Learn from my actions (draft, skip, snooze, reply)

**Non-functional**

| Property | Target |
| --- | --- |
| Run time | Under 10 minutes per run |
| Freshness | New role reaches inbox within 12 h of posting |
| Cost | $0 hosting; LLM only, a few cents per run |
| Isolation | One broken source never blocks the run |
| Idempotency | A retried run never re-sends a job or a draft |
| Explainability | Every suggestion shows why it was picked |

**Scale (rough, to validate in MVP)**

| Tier | Companies | Requests per run | New jobs per run |
| --- | --- | --- | --- |
| Tier 1 | ~50 | ~100 (1–2 each, stop at first seen job) | 10–40 |
| Tier 1 Startups | 500–1,500 tracked | ~1,500 (one per job board) | 20–60 |
| Other (only if triggered, §4) | 15–20 | a few (job-alert emails first) | a handful |

LLM calls per run: about 50–150 after rule filters, plus 3–5 research briefs.

---

## 3. Architecture

A deterministic pipeline, with LLM agents only at three decision points (purple).

```mermaid
flowchart TD
    REG["Company registry<br/><small>~50 Tier 1, YC, VC lists</small>"] --> SCH["GitHub Actions run + fan-out<br/><small>One job, asyncio</small>"]
    TIMER["Azure Logic App<br/><small>06:47 + 17:47 IST</small>"] -- workflow_dispatch --> SCH
    DISC["Discovery agent<br/><small>Finds and repairs feeds</small>"] -- saves configs --> REG

    SCH --> PA["Platform adapters<br/><small>Greenhouse, Lever, Ashby, Eightfold</small>"]
    SCH --> CA["Custom adapters<br/><small>Amazon, Google, Apple, Uber</small>"]
    SCH --> EA["Email alerts + YC<br/><small>Meta alerts, YC listings</small>"]

    PA --> NORM
    CA --> NORM
    EA --> NORM
    PA -. health check fails .-> DISC
    CA -. health check fails .-> DISC

    NORM["Normalize + filter<br/><small>Dedupe, location, level</small>"] --> RANK["LLM ranker<br/><small>Score, fit, one-line reason</small>"]
    RANK --> DB[("Postgres store<br/><small>Companies, jobs, signals</small>")]
    RANK --> DIG["Digest email<br/><small>Tiered, capped</small>"]
    DB -- "nightly, and before a migration" --> BAK[("Azure Blob backups<br/><small>30 days + monthly, tested weekly</small>")]
    DB --> SUG["Take-your-shot agent<br/><small>3–5 startups per run</small>"]
    SUG --> DIG
    RES["Research agent<br/><small>Briefs + Gmail drafts</small>"] --> DIG
    DIG --> ME["My inbox<br/><small>Reply commands</small>"]
    ME -- next run --> SUG
    ME -- next run --> RES

    classDef agent fill:#EEEDFE,stroke:#534AB7,color:#26215C
    classDef inbox fill:#E1F5EE,stroke:#0F6E56,color:#04342C
    class DISC,RANK,SUG,RES agent
    class ME inbox
```

### One run, end to end

```mermaid
flowchart TD
    A["1 · Logic App timer fires<br/><small>06:47 + 17:47 IST</small>"] --> B["2 · Read reply commands<br/><small>Update outreach + weights</small>"]
    B --> C["3 · Fan out per source<br/><small>Newest first, stop at seen job</small>"]
    C -. source broken .-> X["Discovery agent<br/><small>Fixes feed</small>"]
    C --> D["4 · Normalize + dedupe<br/><small>Keep jobs first seen this run</small>"]
    D --> E["5 · Rule filter<br/><small>Location, titles, 4–6 YOE</small>"]
    E --> F["6 · LLM rank vs CV<br/><small>Score, fit, reason</small>"]
    F --> G["7 · Startup agents<br/><small>Signals, suggestions, drafts</small>"]
    G --> H["8 · Send digest + log run<br/><small>Gmail, no repeats on retry</small>"]
    H --> I["My inbox<br/><small>Reply: draft 2, skip 3</small>"]
    I -. read at start of next run .-> B

    classDef agent fill:#EEEDFE,stroke:#534AB7,color:#26215C
    classDef inbox fill:#E1F5EE,stroke:#0F6E56,color:#04342C
    class X,F,G agent
    class I inbox
```

---

## 4. Company registry and tiers

Tier is a property of the company, set once in the registry by me; the crawler and the LLM never change it. Tier means brand and pay bar, not size or funding stage, so Stripe and Databricks are Tier 1.

Precedence when lists overlap: **Tier 1 list → Tier 1 Startup list → Other.**

| Tier | Source of companies | Unit in digest | Locations | Visa rule | Cadence |
| --- | --- | --- | --- | --- | --- |
| Tier 1 | Hand-curated list of ~50 (FAANG+, big tech, infra, fintech, security, AI labs, Indian top product) | Jobs | India + Europe hubs: Dublin, London, Amsterdam, Berlin, Zurich, Warsaw, Stockholm, Copenhagen | Label only | 2x/day |
| Tier 1 Startups | YC directory (rules below) + top VC portfolios (a16z, Sequoia, Benchmark, Founders Fund, Accel, Lightspeed) | Companies, with jobs attached | Anywhere | No filter; label only | Companies daily; jobs 2x/day |
| Other | Not crawled by default. Only if triggered (below): 15–20 hand-picked India tech centres | Jobs | India | n/a | 2x/day |

- **Title keywords (all tiers):** SDE2, Senior, Backend, Platform, Distributed Systems, AI Engineer (also AI/ML Engineer, Applied AI, LLM, GenAI, AI agent), ML platform and ML infrastructure
- **Not wanted (all tiers):** Machine Learning Engineer / ML Engineer titles, at any level, unless the title also names AI application work, an ML platform or infrastructure
- **Experience:** roles asking 4+ years are the target; Tier 1 and Tier 1 Startup postings must fit 3–6 years (a range counts if it overlaps: "5+" passes, "7+" and "0–2" fail; unknown passes for keyword titles)
- **Startups:** founding-engineer roles included; contract and contract-to-hire roles excluded
- Companies with large US engineering offices carry `us_transfer_path = true` and rank slightly higher (L-1 transfer route after a year)
- New companies found by the agent get a suggested tier and sit in an **Unreviewed** bucket until I confirm
- **Other is India only, by design.** A company worth moving to Europe for is promoted to Tier 1: use the tier, not the location filter
- **Other is conditional.** There is no Fortune 500 crawl. The Other tier (and its digest section) is added only if Tier 1 + Tier 1 Startups yield fewer than 5 High India roles a week, averaged over 4 weeks. Then: 15–20 hand-picked India tech centres in `companies.yaml` (tier `OTHER`), read via job-alert emails first (the Brick 21 parser); a Workday adapter only if several of them have no alerts

**YC directory ingestion** (`ingest/yc_directory.py`, settings in `companies.yaml` under `directories.yc`). Companies only, no jobs; once a day, from the twice-daily run (`cadence_hours: 24`), or by hand with `python -m jobagent.jobs.yc --dry-run | --apply`.
- **Newest batches** (`newest_batches: 2`): the two most recent batches that have started, plus any upcoming batch. Active only; any team size and hiring optional (`newest_rules`), because I track young startups with or without openings for cold outreach.
- **Older batches** that started within `batch_years` (4): active, hiring, and team size within `team_size` (10–500).
- Batches are Winter, Spring, Summer and Fall (short codes W, X, S, F); stored as the short code, e.g. `F26`.
- **Tier protection.** A new company is added as confirmed `T1_STARTUP` (source_list `yc`). A company in `companies.yaml` (or first added by it) is never touched. An unreviewed company is upgraded to confirmed `T1_STARTUP`. A confirmed company whose tier I changed keeps it. Details (team size, one-liner…) are refreshed on rows the YC directory added; on other rows only empty fields are filled.
- Each ingestion is recorded in `ingest_run` (status and counts by batch, region, skip reason and outcome), which drives the cadence and the stop rule (§12).

---

## 5. Fetch layer

Adapters are written per hiring **platform**, not per company, so one adapter plus a config covers every company on that platform; only fully in-house careers sites get their own adapter.

```python
class JobSource(Protocol):
    async def search(self, spec: SearchSpec, stop_at_job_id: str | None) -> AsyncIterator[RawJob]: ...
    async def get_details(self, job_id: str) -> JobDetail: ...
    async def health_check(self) -> HealthReport: ...   # ok, job_count, schema_hash
```

| Source kind | Covers | How it fetches | Risk |
| --- | --- | --- | --- |
| Platform adapters | Greenhouse, Lever, Ashby, Eightfold (Microsoft, Netflix; no adapter yet), Workday (no adapter yet) | Public or page-backing JSON endpoints | Low |
| Custom adapters | Amazon (public search JSON), Google (JSON embedded in results page), Apple, Uber | Endpoint found once by network capture | Medium: undocumented, breaks every few months |
| Email-alert sources | Microsoft (parser built, not switched on), Meta and any site that blocks automation | Subscribe the bot address to the company's own job alerts; parse them from the bot's Gmail inbox | Low, and compliant |
| YC listings | YC job pages and company job pages | Public listing pages with structured salary, experience and visa fields | Low |
| Directory feeds | YC directory (its public Algolia index; app id and key read from the `/companies` page on every ingestion), VC portfolio pages | Company discovery only, no jobs | Low |

Reference endpoints:

- Greenhouse: `https://boards-api.greenhouse.io/v1/boards/{token}/jobs`
- Lever: `https://api.lever.co/v0/postings/{company}?mode=json`
- Ashby: `https://api.ashbyhq.com/posting-api/job-board/{board}?includeCompensation=true`
- Amazon: `https://www.amazon.jobs/en/search.json` (max 10,000 results per search → split by category)
- Microsoft (Eightfold): `https://apply.careers.microsoft.com/api/pcsx/search?domain=microsoft.com&query=…&location=India` + `/api/pcsx/position_details` (the older `/api/apply/v2/jobs` returns 403)

**Email-alert sources** (`adapters/email_alerts.py`, platform `email_alert`). For sites that block plain HTTP (Microsoft's careers API, Brick 8), the bot Gmail account subscribes to the company's own job alerts, and the crawl reads them with the bot's existing `gmail.readonly` scope. Nothing is ever fetched from the company's site. Built (Brick 21) but not switched on: `companies.yaml` has no `email_alert` source yet, and Microsoft's own API source is `blocked`.
- **Which emails.** `tenant` is the sender address. A message is used only if its From address matches exactly **and** Gmail's own `Authentication-Results` header (the topmost one, written by `mx.google.com`) shows `dkim=pass` for a domain aligned with the From domain, or for one of `extra.dkim_domains` when the company signs with its email vendor's domain. Rejected messages are counted by reason, never logged with content.
- **Which jobs.** Only links on `extra.job_hosts` count. The job id is the numeric id in the job URL's path, and the stored URL drops the query string (tracking parameters). The same job in two alerts (e.g. an India alert and an all-locations alert) is yielded once; across runs the store already knows it.
- **Incremental.** Processed Gmail message ids are kept in the crawl ledger, saved in the same transaction as the jobs, so a run cut short re-reads the message. The search looks back 14 days; ids older than that are pruned.
- **No description.** Alerts list title, location and link only. Jobs are stored with `has_description=False`; `get_details` refuses instead of fetching, so the ranker uses title and location, and the digest line says "ranked on title only". The source is marked `prefiltered: true` in `companies.yaml`: the alert already searched for engineering roles, so the filter skips its title-keyword/level and experience rules but still applies location, excluded words and the engineering-word rule.
- **Health.** `health_check` passes when a verified alert arrived within `extra.alert_max_gap_days` (default 7): no alerts means the subscription may have lapsed.

**YC directory: why the index is queried directly.** ycombinator.com's robots.txt (read 12 Dec 2026) has `User-Agent: *` with `Disallow: /companies?*` and `Allow: /`. The `/companies` page itself is allowed; only its filtered URLs (`/companies?batch=…`) are not. The page is a client-side app: it loads the company list from an Algolia search index, using an app id and a time-limited, read-only search key embedded in the page (`window.AlgoliaOpts`, restricted to the public company indices). So the ingestion fetches robots.txt and `/companies` (both allowed), reads the current key from the page, and asks the same index the page asks, one query per batch, instead of requesting the disallowed filtered page URLs. It runs at low volume within the limits in §12, and it re-checks robots.txt on every ingestion: if `/companies` is ever disallowed, it stops.

**Board detection** (`pipeline/board_detect.py`, Brick 23; no LLM). Most startups host jobs on Greenhouse, Lever or Ashby. For each confirmed Tier 1 Startup with a website and no source, at most `board_detect.per_day` (50) a day:
- **Pages.** robots.txt first, then the homepage, then up to two careers pages (the homepage's own careers/jobs links, else `/careers` and `/jobs`). A disallowed path is never fetched; a 403 or a challenge page stops the company (`blocked`, not retried automatically).
- **Redirects** are judged by where they end (`PoliteClient.get_page` returns the final URL): on a board host (Greenhouse, Lever, Ashby) the token is read from the URL and counts as a match by itself (strong evidence); on the company's own site (same host, `www.` or a subdomain) the page is parsed as usual; anywhere else the content is discarded unparsed.
- **Board links** are read from the raw HTML, scripts included: most careers pages are rendered by JavaScript and carry their board links only in inline JSON, often with escaped slashes (seen on Vercel, Linear and Ramp, 13 Dec 2026). Forms: `boards.greenhouse.io/<t>`, `job-boards.greenhouse.io/<t>`, the Greenhouse embed (`?for=<t>`), `jobs.lever.co/<t>`, `jobs.ashbyhq.com/<t>`, and the boards' API URLs.
- **Does it belong to the company?** (a) the token resembles the slug, name or website domain; or (b) for Greenhouse, the board's own name (`/v1/boards/<t>`) resembles the company name; or (c) it is the only board linked from the page body, not from a footer, partner, portfolio or investor section. Otherwise `mismatch`, nothing saved.
- **Validated** with the adapter's `health_check()`: reachable counts, an empty board too (a token that does not exist is a 404 on all three APIs). Two platforms both valid: keep the ones with jobs (both if both have jobs; cross-source dedupe handles overlaps), else the first.
- **Outcomes** in `board_check`: found (saved as a `source`), not_found and mismatch (retried after `retry_days`, 30), blocked (never automatically), failed (tomorrow), not_started (below).
- **Order:** older batches first (the YC ingestion keeps only hiring companies of 10–500 people from them, the likeliest to run a board), within them remote, India, Europe, then the rest; then the two newest batches that have started. Within a group, companies hiring now first (`company.is_hiring`, refreshed daily by the YC ingestion), then newest batch first (YC regions are stored on the company too). Found boards are crawled from Brick 24 on.
- **Upcoming batches are not checked** until their batch starts: they are recorded `not_started` with `retry_after` = the batch start, with no requests made, and do not count toward the daily cap.
- **Finding (13 Dec 2026):** dry runs over the 50 newest-batch companies (20 Winter/Summer 2027, 30 Fall 2026) found **0 boards**: no page mentioned Greenhouse, Lever or Ashby; only a few linked a careers page; most link an email address, LinkedIn or their YC page. Young startups hire by email and through YC, so the daily cap goes to older, hiring companies first.
- **Dry run** (`python -m jobagent.jobs.boards --dry-run --limit N`) writes nothing and reads neither `board_check` nor `company.regions` / `company.is_hiring`, so it works before migration 0011 (no retry state, no region or hiring order). Locally it also lists the found boards (company name and board URL); under CI, counts only.

**Startup board crawl** (`pipeline/startup_boards.py`, `db/startup_boards.py`, Brick 24). The boards board detection saved are crawled in the same crawl step as companies.yaml, with the same adapters, upsert and staleness rules; companies.yaml crawling is unchanged.
- **Which boards:** active Greenhouse, Lever and Ashby sources of confirmed Tier 1 Startups outside companies.yaml. At most **150 a run**, **oldest-crawled first** (never crawled first), inside one **300 s budget**; boards not reached are first in line next run. Two runs a day crawl every board at least daily up to 300 boards (about 190 expected once detection has covered the 774 YC companies).
- **Why those numbers:** each board is one request, and every Ashby board (most startup boards: all 5 found so far) goes to the same API host, which PoliteClient spaces at least 1 s apart. 150 Ashby boards take about 150 to 225 s; Greenhouse and Lever run in parallel on their own hosts. Times measured on 26 Dec 2026 with 100 boards: about 100 s to fetch; board detection 65–120 s.
- **Storing:** in groups of 25 boards, one transaction each, with a few statements per group. The database is about 0.2 s away from the runner, so one board at a time (about 11 statements each) took 4 minutes. If a group fails, its boards are stored one by one, so a bad board costs only itself; the run summary says when that happened. Boards of one company never share a group.
- **One worker per platform host** goes through its boards one at a time, so a block stops that host at once.
- **Failures:** a 404/410, or a Greenhouse board whose jobs name another company (`company_name`; Lever and Ashby jobs carry no company name), adds 1 to `source.failed_runs`; a good fetch (an empty board too) resets it. At **3 in a row** the source goes `stale`, its active jobs go stale, and `board_check` says `stale` with `retry_after` = now + `retry_days`, so board detection looks at the company again (finding the same board makes the source active again). Timeouts and 5xx leave the count alone (dead_letter as usual).
- **A 403 or block** marks the source `blocked` (type, host and date) and `board_check` `blocked` (no automatic retry), closes its jobs, and stops its host for the rest of the run (for Ashby: every Ashby board). No workarounds.
- **Kept from the boards (display only):** `job.workplace_type` (remote / hybrid / onsite: Ashby `workplaceType`/`isRemote`, Lever `workplaceType`; Greenhouse says nothing, so only "Remote" in the location sets it), `job.pay_text` (Ashby's pay summary when the board shows pay, Lever's `salaryRange`; structured salary comes with the visa-label brick) and `job.secondary_locations` (Ashby `secondaryLocations`). Secondary locations are kept **apart** from `location_raw`: the job id, the country, the Tier 1 location filter, dedupe, the digest section and the "already emailed" check see exactly what they saw before.
- **Ranking order:** every survivor is ranked; the token budget goes to companies.yaml jobs first, then startup jobs that can be applied to (India, Europe hubs, remote including India), then other startup jobs. What the budget cannot cover waits for a later run (§8, AI ranking failed).
- **Digest:** startup jobs are stored and ranked but not emailed yet: the digest selects Tier 1 only (India, Europe). The Tier 1 Startups "Open roles" section is Brick 26.
- **Dry run** (`python -m jobagent.jobs.startups --dry-run [--limit N]`) fetches the boards and prints each one's job count (company slug, platform, count); it writes nothing and reads no column added by migration 0012. The main `run --dry-run` and `--company` runs skip the startup crawl.

**YC job pages** (`adapters/yc_jobs.py`, `pipeline/yc_jobs.py`, `db/yc_jobs.py`, Brick 27). Young startups hire through YC, not a board (§5 finding), so every hiring startup's public `ycombinator.com/companies/<slug>/jobs` page is read (robots.txt allows it; read once per run first, and a disallowed path is never fetched).
- **The page** is server-rendered with its data embedded as JSON (Inertia `data-page`, component `WaasShowJobsPage`; checked live 16 Dec 2026 on Revion). `props.jobPostings` has each role's numeric `id`, title, location, `salaryRange` ("£90K - £150K GBP"), `minExperience` ("3+ years", "Any (new grads ok)"), `visa` and a relative `createdAt` ("28 days"); no description. A job's own page (`WaasShowJobPage`) has the description (markdown).
- **Kept:** job id = YC's id; URL = the YC job page, never `applyUrl` (Work at a Startup, behind a login). Salary parsed into `job.salary_min/max/currency` (unreadable text, e.g. lakh, stays in `pay_text`). "Any" experience is unknown (None), never 0, so the 3–6 year rule does not reject it. `visa` goes to `job.visa_text` (the visa label reads it after India). `posted_at` = the run's date minus `createdAt`, set on first sight only (YC's relative wording drifts; a later fetch never moves it).
- **Which companies:** confirmed Tier 1 Startups with `is_hiring = true` outside companies.yaml (377 on 16 Dec 2026: 334 without a board, 43 with one). Board companies are read too (YC may add salary or visa).
- **Order and limits:** at most **80 pages a run inside 240 s**, one at a time and at least 1 s apart (one host). Companies not read in the last 48 h first; within them those without a board first, then oldest-read first. Two runs a day read the companies without a board (294 on 26 Dec 2026) about every two days, and the 97 with a board in between, within about a week. The step runs while the crawl runs (another host) and is stored after it, so the duplicate merge sees the board jobs. Pages are stored in groups of 25 companies, as boards are. Why 80 (26 Dec 2026): slow storing had cut the step short at 58–78 pages, and the host blocked 1 of 16 runs, after 37 pages; faster storing must not mean more or faster requests.
- **Job pages:** for a NEW job that passes the rule filter and duplicates no board job, at most **20 a run**, inside the same 240 s. Others are ranked on their title.
- **Failures:** a 404 three runs in a row stops the company's page (its `yc` source goes stale, its jobs close) until the YC directory reports a change in its `is_hiring`. A 403, a challenge page, a login wall or robots.txt disallowing the pages stops the YC host for the rest of the run; the next run tries again; **3 runs in a row blocked put a warning in the digest** (`ingest_run` rows named `yc_jobs`). Timeouts, 5xx and an unexpected page leave the state alone. No workarounds.
- **State:** a `source` row per company read (kind and platform `yc`, tenant = slug): `last_crawled_at` orders the rotation, `failed_runs` counts 404s. Board detection ignores these rows (a YC page is not a board).
- **Dry run** (`python -m jobagent.jobs.yc_jobs --dry-run [--limit N]`, default 10): reads robots.txt and N list pages in the run's order, prints slug, board or not and job count locally (counts only under CI), writes nothing and reads no column added by migration 0014.

**Incremental crawl.** Every query is scoped (location, engineering category, newest first). Paging stops at the first job ID already in the store, so most runs cost 1–2 requests per company. Full descriptions are fetched only for new jobs that passed the rule filters.

**Politeness.** Per-domain rate limit with a delay between requests, robots.txt respected, no logins, read-only.

---

## 6. Agents

Agency is used only where the next step cannot be known in advance; everything else is a deterministic pipeline that calls agents at three points.

| Agent | Trigger | Goal | Tools | Output | Limits |
| --- | --- | --- | --- | --- | --- |
| Source discovery and self-heal | New company added, or a health check fails (job count drops to 0, 403, schema change) | Return a working feed config, or say why it is impossible | `web_search`, `fetch_url`, `detect_ats`, `try_ats_endpoint`, `render_page`, `capture_network_requests`, `validate_feed` | A source config saved to the registry; future runs use the cheap adapter | 15 steps, read-only, no logins; config goes live only after `validate_feed` passes |
| Startup research and outreach | I reply "draft N", or a High-fit startup has a fresh signal | Give me what I need to act today | `fetch_job_page`, `web_search`, `read_company_pages`, `draft_email` | A short brief + a Gmail draft | 10 steps; public contact routes only; never sends; one follow-up after 7 days |
| Take-your-shot suggester | First run of the day (IST); the second run reuses its picks | Pick up to 5 startups worth a cold email today | Registry queries, signal store, preference weights | A ranked list with why_you and angle (contact: research agent) | Max 2 per niche; 60-day cool-off after skip or contact; 30 days after an unanswered suggestion expires |

**Suggestion score** = problem-space fit (high) + fresh signal in last ~30 days (high) + stage fit, seed to Series B with 10–150 people (medium) + remote or India openness (medium), adjusted by learned preference weights.

**Suggester (Brick 28, scoring fixed before Brick 29)** (`pipeline/suggest.py`; `python -m jobagent.jobs.suggest --show | --preview | --estimate | --score-all | --clear-unshown`). Scheduled runs make suggestions, and the digest shows them, only when `SUGGEST_ENABLED` is true (off until my CV is updated).

1. Expire: a suggestion with no command for 14 days becomes `expired`, with a 30-day cool-off.
2. Once a day: if the suggester created rows since midnight IST (any status now, e.g. already drafted), the run reuses them and creates none.
3. Candidates: confirmed Tier 1 Startups of 3–150 people (unknown size allowed, scored lower), with no open outreach row and not cooling off; zero openings is fine. Under 3 people only when YC says hiring or they have an active engineering job. Excluded: a company whose every opening says "No sponsorship" and that nothing else opens to me; a company with no openings or any job without that label is unknown and stays.
4. Rule parts, no LLM, each 0–1: fresh signal (1.0 today down to 0.5 at 30 days), stage (70% size: under 10 0.8, 10–14 0.7, 15–80 1.0, 81–150 0.7, unknown 0.4; 30% batch age), openness (a job I can apply to 1.0, else a YC India or remote region 0.6) and open roles that passed my filter (any profile's ranking; 1: 0.7, 2+: 1.0). Their pre-score (0.35 / 0.20 / 0.25 / 0.20) only orders the LLM calls.
5. LLM: one Structured Outputs call per company without a valid cached fit (fit 0–100, why_you, angle), laid out like the ranker (rubric + profile first, the company last inside `<company>` tags, untrusted). Fit is about the work only: signals are not in the prompt (timing is the signal part). A strong fit comes from either the same business domain or the same kind of engineering problem in another industry (real-time pipelines, integrations, high-volume APIs, ...); neither is required, an industry alone is not the work. Open roles, by discipline: none listed is no penalty; the same discipline in another language is a small deduction; only other disciplines (mobile, hardware, sales, backend for an ML engineer) is weak. `python -m evals.suggest_generality` (local only; `--rubric old|new|both`) checks that the rubric generalizes: 3 invented profiles x 16 invented companies with expected bands. Known limit: too generous for ML/data CVs on backend-only roles (TODO v2). Per-day token budget (`SUGGEST_TOKEN_BUDGET`, default 100k), best pre-score first. Cached per company in `company_fit` for 30 days, unless the company gets a new signal, the profile changes or the prompt changes (`prompt_hash`: rubric, block layout, schema). `--score-all` fills the cache once with its own token cap (default 1.5M).
6. Final score = weighted mean of fit and the rule parts (defaults fit 0.65, openness 0.15, signal 0.10, stage 0.05, roles 0.05; `suggestion_weights` in the overrides file wins and is not part of the profile hash). Tie-break: score, fit, newest signal, company id. Top 5 of every candidate with a valid fit, at most 2 per niche, stored as `suggested` outreach rows with their parts (`score_json`). A company without a valid fit is not suggested that day.

The overrides file's `extra_domains` adds domains to the CV's (never replacing them); it is part of the profile hash. Optional; a new CV (same file name is fine) rebuilds the profile on the next run, since the profile key hashes the CV text.

**Signals (Brick 26)** come only from data already collected, for confirmed Tier 1 Startups, found in every run (`pipeline/signals.py`; `python -m jobagent.jobs.signals --show` lists the last 14 days):

- `new_batch`: the company's YC batch is one of the two newest batches we hold that have already started; dated by the batch's start. YC lists a few companies of future batches early: those batches do not count. Dated this way, it is Hot signals news only in the batch's first 7 days: a company YC adds later never shows as new batch.
- `first_eng_post`: the company's earliest engineering job, when it is a new posting.
- `new_role`: an engineering job first seen in the last 7 days, when it is a new posting.
- `team_growth`: team size up at least 20% **and** at least 3 people on the size stored 30+ days ago (`company_size` history: 10 → 12 is not growth, 10 → 13 is).

"Engineering" is the filter's title rule (an engineering word, no excluded word), not fit. A new posting is one stored by a run after the board's first crawl (`source.first_crawl_run_id`): what a board lists the first time we read it was already open. Each signal is stored once per (company, kind, dedupe key). News signals (`funding`, `launch`) are v2.

**Learning loop.** "draft" = strong positive; "skip N reason" down-weights that reason (stack, domain, stage, location); a reply from a founder is the strongest signal. Since Brick 30 the commands and reasons are stored; the weights do not change yet (v2). Weights are plain, editable values, never a black box.

---

## 7. Processing

Cheap deterministic steps run first, so the LLM only sees the 5–10% of jobs that could plausibly fit.

1. **Normalize** every raw job to one schema: source job ID, company, title, location, apply URL, posted date, description hash. Locations map to ISO country codes; vague ones ("Multiple Locations, EMEA") go to an LLM classifier once and are cached.
2. **Dedupe** with an upsert on (company, source job ID), tracking `first_seen` and `last_seen`. Cross-source duplicates (a YC listing and the same role on Ashby) collapse on company + normalized title + country (`pipeline/dedupe.merge_yc_duplicates`, every run, after every source is stored). Same-source jobs and jobs without a country are never merged. The company's own board record is kept (its link, text, ranking and digest line); the YC row is closed with `merged_into_id` pointing at it. Only the board job's empty fields are filled from YC: the salary (all three fields together, never mixed with the board's), the years, the visa text and, if the board's label is Unknown, the label YC's visa field gives. A merge never makes a job new or sends it again: a board job found after its YC listing takes the YC row's first-seen run, and the "already emailed" check follows `merged_into_id` both ways. The link is never cleared: if the board job goes and YC still lists the role, the YC row is active again but stays linked, so a role already emailed as the board job is never emailed again. Checked on Revion (16 Dec 2026): YC's Founding Engineer is London / Remote, £90K–£150K; Ashby's is New York, $150K–$275K: different openings, kept apart.
3. **Rule filter** per tier: location, title keywords, excluded words (Staff, Principal, Manager, Intern, Co-op and other student placements, Contract), a required language other than English ("French Speaking"; not "English or French speaking", nor a language that is the product or market; `filter_config.LANGUAGES`), Machine Learning Engineer roles (`filter_config.ML_ENGINEER_WORDS`, with exceptions for AI application and ML platform / infrastructure work), hardware disciplines (Mechanical, Electrical, Firmware and the like, unless the title also says Software), experience 3 to 6 years for Tier 1 and Tier 1 Startups (overlap rule).
   **Visa label** (`pipeline/visa.py`, Brick 25; display only, never a filter): one of Sponsors visa / No sponsorship / Remote OK / India-based / Unknown, the first that applies: India among the job's countries → India-based (a Bengaluru role "must be authorized to work in India" stays India-based); the YC listing's visa field (Brick 27; "US citizen/visa only" is No sponsorship for a US job or one with no readable country; for a job only outside the US it says nothing, so the description decides, else Unknown); explicit description phrases, sentence by sentence (a negated sponsorship or a work-authorization requirement → No sponsorship, checked first; a sponsor word within 8 words of visa / H-1B / work permit / immigration → Sponsors visa; both in one posting → Unknown); a remote role whose location says anywhere / worldwide / global → Remote OK; else Unknown. Never from company size, or from a country alone. Relocation help alone, conference or benefits "sponsorship" and travel visas say nothing. Refreshed only from listings with a description (like the years); recomputed when ranking fetches a full posting. After a rule change, `python -m jobagent.jobs.visa --relabel [--dry-run]` recomputes stored labels of jobs with a listing visa field; a row whose description text is not stored keeps a label that may come from that description, except a missing/Unknown label or the old citizens-only No sponsorship on a job only outside the US. Finding (14 Dec 2026): of 541 postings searched (359 stored descriptions, 182 on the 17 startup boards) none offered sponsorship; one required US work authorization.
4. **LLM rank** only jobs where `first_seen` is this run. Input: job description + my CV (source of truth for skills, projects and experience). Output via OpenAI Structured Outputs: score 0–100, fit (High / Medium / Low), one-line reason. Batched, small model.
5. **Mark stale:** a job missing from its board for 3 full crawls in a row is closed, before the email is built (`jobs/run.stale_step`; it was written but never called until 26 Dec 2026). A crawl that failed or returned nothing does not count as a miss. Amazon is read page by page, never in full, so its closed jobs are not noticed yet (TODO.md). A closed job that is listed again is active again, and is not emailed twice.

Links in the digest always come from source data, never from LLM output.

---

## 8. Digest email

One HTML email per run, ordered by how hard each role is to get and how much it matters, with at most 40 job lines.

| Order | Section | Content | Cap |
| --- | --- | --- | --- |
| 1 | Tier 1 — India | New jobs, High and Medium | None |
| 2 | Tier 1 — Europe | New jobs, High and Medium; star on US-transfer-path companies | None |
| 3 | Hot signals | Startups with a signal from the last 7 days not shown yet, newest first (new batch last, at most 2): each new role (location, visa label, job code, link) or the signal in plain words, one_liner, why_you if a fit is cached | Top 5 |
| 4 | Tier 1 Startups — Open roles | Two sections: **Can apply** (India, Europe hubs, remote including India, and no country: bare "Remote" tagged "Remote (unspecified)", unreadable locations "Location unclear") and **Outreach only** (every other location); visa label on each line | High in full, top 10 Medium, rest compact |
| 5 | Other — India | Only if triggered (§4): new jobs, High only, compact rows below Tier 1 | Top 5 |
| 6 | Take your shot | Today's suggestions: one_liner, why_you, angle, size and batch, open matching roles, any fresh signal, YC and website links (contact: research agent) | 5 |
| 7 | Outreach tracker | Drafts waiting, follow-ups due, replies | n/a |
| 8 | Unreviewed companies (v2, with VC ingestion) | New companies with a suggested tier | n/a |

**40 job lines** (`digest/select.MAX_LINES`), all job sections together: High first, then by score, then newest. At least 10 of them (`STARTUP_LINES`) are for startup jobs when there are that many, so a Tier 1 backlog cannot hold startups back; places one side does not need go to the other. The rest are not marked as emailed: one line at the top says "N more jobs are waiting for the next emails", and they compete again next time. A role that waits is not shown under Hot signals either. The subject counts what is shown.

Each job line: score badge · job code · company · title · location · required experience · pay (the board's own pay text, else the structured yearly salary, e.g. "£90K–£150K") · days since posted · one-line reason · Apply link.

**Slow runs:** a run that passes 16 of its 20 minutes, or never finishes, is one line in the warnings box: its own email if there is one, else the next email sent, and once only. Each full sending run records its time and slowest step in `ingest_run` (name `run_time`, `db/run_times.py`). A failure before the process starts (install, migration) leaves no row and is not reported this way. The run summary shows the time of every step, and each step is logged as it ends.

**Warnings** appear above the sections of the next digest sent (Brick 27): the YC directory blocked for 3 runs in a row (it skips every run after a block until `--unblock`, so the runs started since the block are counted), and the YC job pages host blocked 3 runs in a row. A warning alone sends no email, except the next one.

**AI ranking failed** (`db/rank_warning.py`): a job the AI could not rank (errors, empty credit, or the run's token budget used up) is never emailed with a rough score. It keeps the rule score as a marker (`ranking.model = "rule"`), and every run tries it again from the database, even when its board is not read that day or the CV has changed since. When the CV or profile step fails, the run's new jobs are kept the same way. `--company` runs do not retry them. Its news waits too (Hot signals). An identical posting of a ranked job still counts as that job. The email says why and how many jobs are waiting, as its first warning, at most once a day; it is sent even with nothing else to show, also when the CV or profile step failed and nothing could be ranked. A failed send says it again. Empty credit or a refused key stops the AI calls for the rest of the ranking step.

**Backups and storage** (`db/backups.py`): at most one backup line a day, in this order: the latest backup failed (or never finished), there is none yet, the newest nightly one is over 48 h old, the last restore test failed, no good restore test for 9 days. Each says where to tap. A failed nightly backup is cleared only by a good nightly one, a failed pre-migration one by any good backup. Storage: one line at 70% of `STORAGE_LIMIT_MB` and one at 85%, each once a month at most. A failed send says them again. They deliberately make no email of their own: GitHub's failure email and the backup health check reach me without one, also when a job dies before it can write its row (then the digest speaks only after 48 h, or 9 days for the restore test). Said ones are `ingest_run` rows named `notice`.

**Broken boards** (`db/board_health.py`): one warning line names every companies.yaml board that failed two full sending runs in a row, and since when. Failed: any error (gone, 403, timeout, not stored), or a Greenhouse, Lever or Ashby board that lists nothing although we have stored jobs from it. Each outage is said in one email; a failed send says it again, and a board that recovers and breaks again is a new outage. The state is in `source.crawl_state["health"]`. Dry runs and `--company` runs do not count.

**Startup companies (Brick 29)** (`digest/startups.py`):

- **Numbers:** one sequence 1..N per email, Hot signals then Take your shot, companies only. Written to `digest_item` in the same commit as "sending", before the email leaves. Jobs carry a code instead, `J<job id>` (the lowest id of a merged line), the same in every email.
- **Shown once:** a company counts as shown when a sent (or still unsettled) run numbered it; a failed send shows everything again. A line prints all of the company's fresh signals, also under Take your shot, so each signal is seen once (except one held back because its role was closed when the line was shown). Nothing else is stored.
- **Take your shot:** today's (IST) suggestions still `suggested` and not shown yet: the first digest sent that day, or the evening one when the morning send failed or had no suggestions. Absent while `SUGGEST_ENABLED` is off.
- **Hot signals:** a role signal counts only while its job, or the board job it was merged into, is active. The role must also pass the normal job filter, first engineering posts included, not be in the same email's job sections, not have been emailed as a job already, and not be ranked Low for the current profile (unranked may stay); a company left without news is not shown; a later role that fits has its own `new_role` signal. A company whose every opening says "No sponsorship" is left out (the suggester's rule). At most 3 roles per company, then "+N more". A company I closed (skip, snooze, contact) stays hidden while it cools off; a suggestion that expired unanswered does not hide one. Over the cap, companies wait for the next digest; the run summary counts them. A whole batch starts on one day, so a company whose only news is `new_batch` comes after all the others and takes at most 2 of the 5 places; at two emails a day that is at most 28 companies of a batch in its 7 days, the rest are never shown. The most useful come first: a suitable open role (passes my filter and is not ranked Low for the current profile), then hiring (`is_hiring`), then India or remote (YC's regions or a job's label), then the best cached fit, then id. A company whose known openings all fail my filter (interns, co-ops, other fields) goes after all of these, even when hiring; one with no known opening does not. A new-batch company whose every opening says "No sponsorship" is left out, even one in a region open to me. A team size of 0 (YC's blank) or unknown is never printed, in either section.
- **Command hints** unless `COMMANDS_ENABLED` is `false`.
- A digest with only startups is sent. If these sections cannot be built, the jobs still go out, with a warning.

**Footer** (email only, never logged): "Matched against: <current title> at <company> · <top 3 domains> · CV updated <date>", plus "check your CV" when the file is over 90 days old. The date is the CV file's Last-Modified; left out when unreadable.

**Size:** Gmail cuts an email off at about 102 KB. 62 full job lines + 10 companies take 72 KB; about 95 full lines fit. With 40 job lines an email stays well below that; above 100 KB a note at the top says to open the entire message. The run summary prints the size.

Subject carries the counts, e.g. "14 new: 8 Tier 1, 6 Startup · 5 to reach out to · 3 startups with news" (Take your shot, then Hot signals). No new jobs or startups → no email.

**Actions are reply commands**, one per line, e.g. `draft 2`, `skip 3 stack`, `snooze 1`; `confirm 4 t1_startup` is v2. The next run reads replies from Gmail, so the learning loop needs no server and hosting stays free.

**Reply commands (Brick 30)** (`pipeline/commands.py`, `pipeline/reply_text.py`, `db/commands.py`):

- **Reading:** the first step of every full sending run (not a dry run, not `--company`), from the bot inbox. Only an exact From match with `DIGEST_TO` plus Gmail's own DKIM pass counts; rejects are counted. An unverified reply that claims to be from me is told once in the digest. The search asks only for mail from `DIGEST_TO`, so a reply from another account is not seen at all. Out-of-office replies are ignored.
- **Which digest:** a number belongs to the digest replied to: by our Message-ID (In-Reply-To, References), else Gmail's thread, else the subject token `[r57]`. Never the latest one; one of our ids that the database does not know is refused.
- **Only my new lines**, above the quote: quoted text and signatures are left out (Gmail web, iOS, Android, Apple Mail, Outlook). A line that looks like a command but is wrong gets its own error; the others apply; other text is ignored.
- **Once:** one transaction per Gmail message holds its row, its effects and its results. A crash leaves nothing and the next run applies it whole. A message that fails is tried again every run for 14 days.

| Command | Effect | Refused when |
| --- | --- | --- |
| `draft N` | Opens a `suggested` row if there is none and sets `draft_requested_at`; it waits there (never expires) for Bricks 31 and 32 | already drafted or contacted; closed by me and cooling off |
| `skip N [reason]` | Closes, 60 days. Reason (stack, domain, stage, location) kept in `parsed_json` for the v2 weights | never; already closed is said |
| `snooze N` | Closes, 30 days; 60 when I already contacted them | never; already closed is said |
| `sent N` | drafted -> sent | no draft, or already sent |
| `replied N` | sent or followed_up -> replied | not sent |

- A skip or snooze hides the company from Hot signals and suggestions; its jobs still show in the job sections (the block says so).
- **"Your commands"** opens the next digest: errors first (the typed line and the email it answered), then what was applied. It waits while there is no digest, alone it sends none, and a failed send shows it again (`command.reported_run_id`).
- If reading fails, the run goes on and its summary says so; 3 failed runs in a row are a digest warning (`ingest_run` name `reply_commands`).
- New commands, also on a job code (`J482`), are entries in the `COMMANDS` table; the parser does not change.

---

## 9. Data model

The tables live in one Postgres database; the company row is the hub everything else hangs off.

| Table | Key fields | Notes |
| --- | --- | --- |
| Company | id, name, tier, source_list, india_presence, europe_presence, us_transfer_path, yc_batch, last_round_date, team_size, review_status, website, one_liner, hq_location, niche, regions, is_hiring | Tier set by me (YC-sourced: T1_STARTUP by policy); review_status = unreviewed / confirmed; unreviewed only in the Unreviewed section |
| Source | id, company_id, kind (platform / custom / email_alert / yc), platform, tenant_config (JSON), status (active / blocked / stale), health_status, last_ok_at, expected_job_count, last_crawled_at, failed_runs, first_crawl_run_id | One company can have several sources; last_crawled_at and failed_runs drive the startup board crawl; first_crawl_run_id: jobs from that run are never "new" signals |
| Job | id, company_id, source_id, source_job_id, title, country, city, url, posted_at, min_yoe, visa_label, visa_text, workplace_type, pay_text, salary_min, salary_max, salary_currency, secondary_locations, description_hash, merged_into_id, first_seen, last_seen, status | Unique on (company_id, source_job_id); workplace_type, pay_text, salary and secondary_locations are display only (identity, country and filters use location_raw); merged_into_id: a YC job that duplicates this board job |
| Ranking | job_id, model, score, fit, reason, ranked_at | One row per job per profile version |
| Signal | id, company_id, kind (new_batch / first_eng_post / team_growth / new_role / funding / launch), occurred_at, detail, url, dedupe_key | Drives Hot signals and suggestions. Unique on (company_id, kind, dedupe_key): batch / job id / "to:<size reached>" / url |
| Company size | id, company_id, team_size, observed_at | A row when a size is first seen and each time it changes (YC run); team_growth reads the size stored 30+ days ago |
| Outreach | id, company_id, status (suggested / drafted / sent / followed_up / replied / closed / expired), gmail_draft_id, brief_json, score_json, drafted_at, followed_up_at, draft_requested_at, last_action_at, cool_off_until, created_at | One open row per company (partial unique index); drafts only; the daily cap counts first drafts and follow-ups |
| Company fit | company_id, effective_profile_hash, model, fit, why_you, angle, signal_watermark, scored_at | The suggester's LLM fit, reused for 30 days unless a newer signal or another profile |
| Command | id, gmail_message_id, raw_text, parsed_json, received_at, applied_at, error, reported_run_id | One reply with all its commands; unique per Gmail message, so applied once. reported_run_id: the run whose digest showed the results |
| Digest item | id, run_id, number, kind (job / company), ref_id | Maps a number in a digest back to its company (jobs use their own code); unique per (run_id, number). Also says which companies were shown, and when |
| Run | id, started_at, finished_at, per_source_counts (JSON), emailed_job_ids, cost_usd | Idempotency + observability |
| Board check | id, company_id (unique), outcome (found / not_found / mismatch / blocked / failed / not_started / stale), platform, tenant, checked_at, retry_after, attempts, error | Last board-detection outcome per startup; drives the daily cap and retries |
| Ingest run | id, name (e.g. `yc`, `backup`, `restore_test`), started_at, finished_at, status (running / ok / failed / blocked / unblocked), counts (JSON), error | Company-directory ingestions: daily cadence and the stop rule. Counts and error type only |

`company.is_hiring` is refreshed only for companies the YC run returns; it can stay True after a company stops hiring. Use it only for ordering (board checks, YC job pages, and new-batch companies in Hot signals), never for ranking jobs. The suggester also uses it to keep teams under 3 people. Actual openings come from crawled boards.

The CV and preference weights stay out of the public repo. The CV lives in a private Azure Blob container (see §10); preference weights live in a private config loaded at run time.

### Why Postgres, not NoSQL

The data is relational and the hot paths are relational operations, so a relational store fits better than a document store here.

| Access pattern | Postgres | Document store (Cosmos DB, MongoDB) |
| --- | --- | --- |
| Dedupe: upsert on (company, source_job_id) | One `INSERT … ON CONFLICT` with a unique constraint | Needs a careful partition key and id design to get the same guarantee |
| Digest: jobs ⋈ rankings ⋈ companies, filtered by tier and score | One SQL query | Several queries joined in code, or duplicated data |
| Outreach state machine with cool-off dates | Constraints and transactions | Possible, more code |
| Flexible bits (adapter configs, raw payload samples) | `JSONB` columns | Native |
| Scale | ~50k–100k job rows, well under 1 GB | Built for far larger scale than this needs |

NoSQL would be the right call only if raw HTML/JSON snapshots were stored at volume; those would go to blob storage, not the database.

---

## 10. Tech stack and hosting

Python, free tiers only, public repo. At this scale one async process per run replaces a queue; failure isolation comes from per-source tasks and a dead-letter table instead of a message broker.

| Concern | Choice | Why |
| --- | --- | --- |
| Scheduler | Azure Logic App (Consumption) timer, 06:47 and 17:47 IST, calling GitHub's `workflow_dispatch` API; the only automatic trigger (`run.yml` has no cron) | Trigger is decoupled from execution: GitHub Actions still runs the job, but GitHub's cron is best-effort (in practice runs started up to 10.5 h late, and three slots in a row were dropped). The Logic App fires on time and reads a repo-scoped GitHub token from Key Vault with its managed identity. No cron backup: its runs would ping the health check and hide a dead Logic App. Failures are caught by an Azure Monitor alert on failed Logic App runs, a dead-man's switch that knows both slots (healthchecks.io, one hour's grace), and GitHub's token-expiry email |
| Fan-out | `asyncio` tasks, one per source, per-domain semaphores, retry with backoff | Enough for ~2,000 requests per run in one job |
| HTTP | `httpx` (async) | Timeouts, HTTP/2, easy to record for tests |
| Browser | Playwright for Python, only for discovery and JS-only sites | Installed only in the discovery workflow |
| Models | Pydantic | One validated schema for jobs, configs, LLM output |
| Store | Neon Postgres, Free plan, via SQLAlchemy + Alembic | Permanent free plan (1 GB storage, 100 CU-hours/month per project); two ~10-minute runs a day use a few CU-hours; scales to zero between runs |
| Backups | Nightly `pg_dump` to a private Azure Blob container of its own storage account (Standard LRS, key access off, soft delete 14 days); `daily/` 30 days, `monthly/` forever | Neon's undo reaches back 6 hours; a second provider survives a lost Neon account. Cents a month at 3.5 MB a dump |
| CV | PDF in a private Azure Blob container, read with a read-only SAS URL | Update the CV by re-uploading the same blob; the next run picks it up |
| LLM | OpenAI API (existing credits): small model for ranking with Structured Outputs, stronger model for agents | The one paid piece; a job it cannot rank waits for the next run; monthly budget cap set in OpenAI |
| Email | Gmail API (send digest, create drafts, read replies) | Drafts land in my own inbox |
| Secrets | GitHub Actions secrets: `OPENAI_API_KEY`, `DATABASE_URL`, `GMAIL_TOKEN`, `CV_BLOB_SAS_URL` | Nothing sensitive committed |
| Tracker (planned, Bricks 39 and 40) | A private web app over the same Postgres database: every application, its interview rounds and their history. FastAPI + HTMX on Azure App Service (free F1), Microsoft Entra sign-in | Applying and following up need more than an email; the history lives next to the jobs, in the nightly backups |

**Hosting.** Nothing runs between runs. Each run is a GitHub Actions job: checkout, install dependencies (cached), `python -m jobs.run`, exit. Actions logs are public, so logs carry counts only, never job data, CV or email content.

**CV loading.** At the start of each run: download the CV with the SAS URL, extract text (`pypdf`), hash it. Only when the hash changes, rebuild the ranking profile (skills, years, projects) with one LLM call and store it, versioned, so rankings record which profile version they used. The SAS is scoped to that one blob, read-only, with an expiry; a run-failure alert fires before it lapses.

**Backups (Brick 43)** (`jobs/backup.py`, `jobs/restore_test.py`, `pipeline/backup.py`, `core/azure_blob.py`, `.github/workflows/backup.yml`).

- **When:** a job of its own after timer runs, also after a failed run: every evening, and in the morning when the last good nightly backup is over 24 h old. By hand at any time. Not stopped by `JOBAGENT_ENABLED=false`.
- **Before a migration:** a step before `alembic upgrade head` backs up when something is pending; if it fails, the migration and the run do not start.
- **What:** one read-only snapshot gives both the dump and the row count of every table, over Neon's direct (unpooled) host. Under 1 MB is a failure. The counts are uploaded first, then the dump; done only when Azure returns 201 and the same MD5.
- **Access:** GitHub's OpenID Connect, no stored password. The writer may only add files (custom role); the reader, used by the restore test alone, may only read. Both trust this repository's `main` branch, so the split limits mistakes and a leaked token, not someone who can change `main`. `id-token: write` only on the jobs run, backup and restore.
- **Proof:** weekly, the newest dump is restored into a throwaway Postgres 18 on the runner (address fixed in code) and every count compared.
- **Tools:** the runner's own Postgres 18 client. Docker only as the restore test's service container.

**Why Neon over Azure or AWS Postgres.** Azure Database for PostgreSQL (B1MS, 32 GB) and AWS RDS are free only for 12 months for new accounts, then bill for an always-on server. Neon's Free plan does not expire and suspends when idle, which suits a job that runs 20 minutes a day. Moving later is a connection-string change, since it is plain Postgres.

**Planned repo layout**

```
core/        models, contracts, config
adapters/    greenhouse, lever, ashby, eightfold, amazon, google, ...
pipeline/    normalize, dedupe, filter, rank, reply commands
agents/      discovery, research, suggester
digest/      templates, send
jobs/        entry points run by GitHub Actions
tests/       adapter contract tests against recorded responses
companies.yaml   the registry seed (tiers set by me)
```

Trade-off accepted: no Azure Service Bus or Functions, so the interview story is the design itself: platform adapters, incremental crawl, self-healing agent, idempotent delivery.

---

## 11. Reliability, observability, cost

The main failure mode is silent: a source quietly returns zero jobs because the site changed, so health checks matter more than retries.

| Risk | Detection | Response |
| --- | --- | --- |
| Source breaks silently | Today: two failed or empty full runs in a row (companies.yaml boards, §8). Later: job count below 30% of its 7-day average, or schema hash changes | Today: one warning line in the digest. Later: mark unhealthy, trigger discovery agent |
| Source errors (403, 429, timeout) | Error rate per source | Backoff retries, then a dead-letter table; run continues |
| Duplicate email on retry | Run table stores emailed job IDs | Skip anything already sent |
| LLM cost spike | Cost per run logged | Hard budget per run; over budget → the rest wait for the next run, with a digest warning (§8) |
| Bad LLM output | JSON schema validation | Retry once, else the job waits for the next run, with a digest warning (§8) |
| Data lost (bug, migration, Neon account) | Backup failed, or over 48 h old; weekly restore test failed or overdue: digest warning, GitHub's failure email, own health check | Restore by the README steps |
| Database full | Size in every run summary; digest warning at 70% and 85% | `jobs/trim.py` by hand, or a larger plan |
| Whole run fails | No Run row by 09:00 / 19:00 IST | Alert email |
| Trigger misfire (Logic App fails or stops firing) | Azure Monitor alert on failed Logic App runs (minutes); health check: no successful timer run within an hour of a slot; GitHub's token-expiry email | Fix the token or the Logic App; a missed slot loses nothing, as the next run emails everything new since the last |

**Metrics per run:** jobs fetched, new, filtered, ranked, emailed per source; agent invocations and outcomes; cost in USD.

---

## 12. Compliance and guardrails

The permanent rules for building this project live in `CLAUDE.md`; this section mirrors them.

**Crawling**
- Read only public job data; no logins, no CAPTCHAs, no proxies to evade blocks; a 403 or block stops the source
- Respect robots.txt and per-domain delays; a site that blocks automation moves to email alerts
- No LinkedIn, Naukri or Work at a Startup scraping
- HTTP: `PoliteClient` (`core/http.py`) for crawling public sites and plain downloads (the CV via its SAS URL, the tiktoken table); the SDKs for my own accounts' APIs (OpenAI, Gmail); plain `httpx` for my own Azure Blob backups and the health-check pings

**YC directory (Algolia index) limits**, enforced in `ingest/yc_directory.py`
- At most once a day (`directories.yc.cadence_hours`, recorded in `ingest_run`)
- All companies are read and written in a few statements: one at a time took 5–6 minutes, in the evening run only (the 24 h cadence keeps it there)
- One query per batch in the window, plus one for the batch list; more pages only when a batch has more than 1,000 companies. Hard cap of 25 requests per ingestion (robots.txt and the page included); about 18 today
- Through `PoliteClient`: the project User-Agent, a delay between requests, no cookies
- The app id and key are read from the page on every ingestion; never hardcoded, stored or logged
- **Stop rule:** a 403, a challenge page, or a robots.txt change that disallows `/companies` ends the ingestion, records it as `blocked` and reports it in the run output. Every later run skips YC until I check the site and run `python -m jobagent.jobs.yc --unblock`. No workaround

**Board detection limits**, enforced in `pipeline/board_detect.py`
- At most `board_detect.per_day` (50) companies a day, shared by both daily runs; 5 at a time; 3 minutes per run at most
- Per company: robots.txt, at most 3 pages of its own site, and at most 3 board candidates (each one health check, plus the Greenhouse board name when needed)
- A 403 or challenge page on a company's site: recorded `blocked`, never retried automatically; no workaround
- Reports and logs carry counts only (by outcome, reason and platform), never names, websites or tokens

**Startup board crawl limits**, enforced in `pipeline/startup_boards.py` and `pipeline/crawl.py`
- At most 150 boards a run, oldest-crawled first; 300 s for all of them; one request per board (the whole board in one response)
- One worker per platform host; a 403 stops that host for the rest of the run and blocks the board for good; no workaround
- Gone (404/410) or another company 3 runs in a row: stale, back to board detection after `retry_days`
- Reports and logs carry counts and company slugs only, never board tokens, job titles or URLs

**Logging** (Actions logs are public)
- Counts and ids only: never job titles, descriptions or ranking reasons, CV or profile text, email addresses, subjects or content, tokens or keys, or URLs with a query string (host + path only)
- `httpx`/`httpx2` and the Google API client log at WARNING; SQLAlchemy engines use `hide_parameters=True`
- Error messages that reach logs carry type, host and status only, never response bodies or input values
- Tools that print job details (local debugging, `evals.label`) refuse to run in CI

**Agents**
- Every agent loop has a maximum step count, a token budget, and tool outputs capped at a fixed size (text extracts only, never raw HTML)
- Every tool call is logged as tool name + counts only

**Outreach**
- Never submit applications. The system only ever creates drafts; it never sends email to anyone except the digest to me (`DIGEST_TO`, from a dedicated bot account)
- One follow-up maximum; daily cap of 5 outreach drafts; 60-day cool-off after a skip or contact

**Contacts**
- Only from public routes: a published email, a company careers/contact address, a public profile URL
- No guessed email patterns, no SMTP probing, no scraping behind logins

**Tiers**
- Tiers in `companies.yaml` are set by me and always win; a company there is confirmed
- Companies found in the YC directory get `T1_STARTUP` by policy (confirmed)
- Any other new company gets a suggested tier and stays `review_status = unreviewed` until I confirm it; unreviewed companies appear only in the digest's Unreviewed section, never among jobs or suggestions

**Data**
- No private data is ever committed: CV, profile, tokens, keys, my rankings or labels. Public job postings used as test fixtures are fine
- Backups hold everything, private data included: only in the private container, never a GitHub artifact, never in a log
- Trimming (`jobs/trim.py`) runs by hand only, counts first, and empties only the description of jobs closed for over 12 months without an evaluation label; it refuses to run once Brick 39's `application` or `job_decision` table exists, until it is taught to keep those jobs

---

## 13. Milestones

```mermaid
flowchart LR
    P0["<b>Phase 0 · Validate</b><br/>Week 1<br/>Claude scheduled task,<br/>10 companies, no code"] -->|"Gate: useful 5 of 7 days"| P1
    P1["<b>Phase 1 · MVP</b><br/>Weeks 2–3<br/>Tier 1 registry, 5 adapters,<br/>filter, rank, email"] -->|"Gate: 7 runs, 0 duplicates"| P2
    P2["<b>Phase 2 · Startups</b><br/>Weeks 4–5<br/>YC + VC lists, signals,<br/>suggestions, drafts"] -->|"Gate: first cold email sent"| P3
    P3["<b>Phase 3 · Agents + hardening</b><br/>Weeks 6–8<br/>Discovery, self-heal, Google,<br/>Apple, Uber, Meta alerts"] -->|"Gate: 1 source auto-repaired"| P4
    P4["<b>Phase 4 · Tracker</b><br/>Alongside Phase 3<br/>Backups, application history,<br/>web app (Bricks 39–43)"] --> V2
    V2["<b>v2</b><br/>Learned weights, write-up;<br/>Other only if triggered"]
```

Detailed tasks: [TODO.md](../TODO.md).

---

## 14. Decisions log

| Topic | Decision (6 Nov 2026) |
| --- | --- |
| Stack | Python |
| LLM | OpenAI API (existing credits) |
| Hosting | Free tiers only: GitHub Actions + Neon Postgres |
| Database | Postgres (Neon Free plan), not NoSQL: relational data, upserts and joins |
| CV storage | Private Azure Blob container, read via read-only SAS URL |
| Repo | Public on GitHub |
| Roles | SDE2, Senior, Backend, Platform, Distributed Systems, AI Engineer |
| Experience | Roles asking 4+ years; Tier 1 and Tier 1 Startups must fit 3–6 (overlap rule) |
| Europe | Dublin, London, Amsterdam, Berlin, Zurich, Warsaw, Stockholm, Copenhagen |
| Startups | Founding engineer yes; contract roles no; no visa filter, a visa label on every job (Brick 25: India, YC field, phrases, remote, else Unknown) |
| Profile | CV is the source of truth for ranking |
| Inbox | Same Gmail for digest and drafts |
| Priority | This is the one active project |
| Other tier (1 Dec 2026) | India only; a company worth moving to Europe for is promoted to Tier 1 (use the tier, not the location filter). The Fortune 500 crawl is dropped |
| Other — India section (1 Dec 2026) | Not built. Added only if Tier 1 + Tier 1 Startups yield < 5 High India roles/week over 4 weeks; then High only, at most 5, compact rows below Tier 1 |
| Other sources (1 Dec 2026) | If triggered: 15–20 hand-picked India tech centres in `companies.yaml` (tier `OTHER`), via job-alert emails first (Brick 21 parser); a Workday adapter only if several have no alerts |
| Other cadence (1 Dec 2026) | Twice a day, same schedule as Tier 1 |
| Scheduler (3 Dec 2026) | Azure Logic App triggers GitHub Actions via workflow_dispatch; it is the only automatic trigger. Final. |
| YC directory (12 Dec 2026) | Newest 2 started batches + upcoming: active, any size, hiring optional. Older batches within 4 years: active, hiring, 10–500 people. Public Algolia index queried directly at low volume (robots.txt allows `/companies`, disallows only `/companies?*`); a block disables it until cleared by hand |
| Board detection (13 Dec 2026) | Deterministic (no LLM): a board counts when its token resembles the company, a Greenhouse board's name does, or it is the only board in the page body (not footer/partner/portfolio links). Empty boards count. Two valid platforms: keep those with jobs. Order: older-batch hiring companies (10–500) first, by region (remote, India, Europe, rest), then the two newest started batches; hiring now first within each group; upcoming batches wait for their start date (0 boards found in 50 newest-batch companies). Crawling detected boards is Brick 24 |
| YC job pages (17 Dec 2026) | Every hiring startup's public YC jobs page (embedded JSON), 80 pages (120 until 26 Dec 2026) and 20 job pages a run inside 240 s, run beside the crawl. Not read in 48 h first, no-board companies first, oldest first. 404 x3: stopped until is_hiring changes; 403 / challenge / login wall / robots.txt: host stopped for the run, digest warning after 3 runs in a row. YC duplicates merge into the board job (company + canonical title + country), filling only its empty fields; a merge never makes a job new or re-sends it. Structured salary (YC, Ashby tiers, Lever) shown when the board has no pay text |
| Startup board crawl (14 Dec 2026) | 150 boards a run, oldest-crawled first, 300 s, one worker per platform host (all Ashby boards share one API host and its rate limit). Gone or another company 3 runs in a row: stale and back to detection; 403: blocked, host stopped. Workplace type, pay text and secondary locations stored for display only, never in identity, country, filters or dedupe. Ranking budget: companies.yaml jobs, then startup jobs that can be applied to, then the rest. Startup jobs are not emailed until the Open roles section (Brick 26) |
| Cron backup (3 Dec 2026) | Removed cron backup: it hid Logic App failures from the health check. The keep-alive workflow went with it (nothing scheduled left to pause) |
| Reply commands (26 Dec 2026) | On by default (`COMMANDS_ENABLED=false` switches them off). Read at the start of every full sending run. A skip or snooze hides the company from Hot signals and suggestions, not its jobs. Two numbers on one line is an error, never a guess. `snooze` after a contact is 60 days, like a skip |
| Machine Learning Engineer roles (26 Dec 2026) | Dropped at any level: I am not applying for them. Kept: AI Engineer, Applied AI, LLM, GenAI, AI agent, AI/ML Engineer, ML platform and ML infrastructure (backend work). "Platform" alone does not keep one ("Machine Learning Engineer, Growth Platform"). The rule is the shared title check, so signals and suggestions follow it |
| Tier 1 list (26 Dec 2026) | 52 companies in companies.yaml, all T1, OpenAI and Palantir included; every board checked by hand to belong to the company. Presence flags from the engineering jobs on the board that day; `us_transfer_path` when it had 20 or more in the US. Not added: Spotify and Confluent (empty boards). No Site Reliability, Data or Research Engineer titles |
| Tracker (25 Dec 2026) | A private web app with every application, interview round and its history in Postgres (Bricks 39 and 40, planned), not a sheet export. History cannot be deleted; the app never submits an application |
| Backups (27 Dec 2026) | Nightly `pg_dump` to Azure Blob, one before every migration, a restore test every week. OpenID Connect, no stored password; the backup job can only add files. Daily copies 30 days, monthly ones forever. Trimming old descriptions only by hand |
| Digest size (26 Dec 2026) | At most 40 job lines an email, High first, then score; at least 10 for startup jobs; the rest wait, unmarked, for the next emails |
