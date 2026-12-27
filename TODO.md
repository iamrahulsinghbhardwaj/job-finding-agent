# TODO

Tick a box (`- [ ]` → `- [x]`) when a task is done. Each phase ends with a **gate**: don't start the next phase until the gate passes.
Design: [docs/HLD.md](docs/HLD.md)

**Current phase:** Phase 0 · Validate

---

## Open decisions

- [x] Confirm the ~50 Tier 1 companies (26 Dec 2026: 52, incl. Razorpay, CRED and Meesho; Flipkart, PhonePe, Swiggy and Zomato have no known board yet)
- [x] Upload CV (PDF) to a private Azure Blob container; create a read-only SAS URL for that blob (with expiry); save it as the `CV_BLOB_SAS_URL` secret
- [ ] Decide hours per week committed to this project
- [ ] Confirm experience rule: roles asking 4+ years, Tier 1 capped at 6

---

## Phase 0 · Validate (week 1)

- [ ] Set up a Claude scheduled task: crawl 10 Tier 1 companies twice a day and email a digest
- [ ] Read the digest daily for 7 days; note what was useful and what was noise
- [ ] Adjust title, location and experience filters from what you saw
- [ ] **Gate:** digest was useful on at least 5 of 7 days

## Phase 1 · MVP (weeks 2–3)

**Project setup**
- [x] Python 3.12 skeleton: `core/`, `adapters/`, `pipeline/`, `agents/`, `digest/`, `jobs/`, `tests/`
- [x] `pyproject.toml`, ruff, pytest, pre-commit
- [ ] Neon Postgres project on the Free plan; `DATABASE_URL` secret
- [x] CV loader: download via SAS, extract text with `pypdf`, hash; rebuild ranking profile only when the hash changes (hash of CV text + PROFILE_MODEL + PROFILE_PROMPT_VERSION)
  - `pipeline/profile.py`, table `cv_profile` (id = profile version), CLI `python -m jobagent.jobs.profile [--show]`
  - Not yet called by the daily run: the ranker brick calls `ensure_profile` at run start
  - Still to do: add `CV_BLOB_SAS_URL` as a GitHub Actions secret; the profile CLI warns when the SAS has under 14 days left
- [x] Alembic migrations: Company, Source, Job, Ranking, Run
- [ ] OpenAI key as `OPENAI_API_KEY` secret + monthly budget cap in the OpenAI dashboard
- [ ] Gmail API OAuth (send, compose drafts, read) → `GMAIL_TOKEN` secret
- [x] `.github/workflows/run.yml`: `workflow_dispatch` only, no cron (mode: dry-run | send, default dry-run;
  trigger: manual | timer, default manual)
  - timer runs gated on repo variable `JOBAGENT_ENABLED=true`; one run at a time, never cancelled mid-send; 20 min timeout
  - [ ] Add the secrets and variables (README "Running it"); set `JOBAGENT_ENABLED` after the first digest is checked
- [x] `.github/workflows/ci.yml`: ruff, pyright, pytest on pushes to main and pull requests
- [x] Scheduler: Azure Logic App, the only automatic trigger, dispatches `run.yml` at 06:47 and 17:47 IST with
  `trigger=timer`; GitHub token in Azure Key Vault, read with the Logic App's managed identity (README "Scheduling")
- [x] `.github/dependabot.yml`: weekly updates for actions (SHA-pinned) and uv
- [x] Logging rule: counts only, never job data, CV or email content (Actions logs are public); SQL parameters hidden
- [x] Optional dead-man's switch: `HEALTHCHECK_URL` pinged after each successful sending run

**Registry**
- [x] `companies.yaml` seed: ~50 Tier 1 with platform, India/Europe presence, `us_transfer_path`
- [x] Loader that upserts the registry into the DB

**Adapters**
- [x] `JobSource` protocol + `SearchSpec`, `RawJob`, `JobDetail`, `HealthReport` models
- [x] Greenhouse adapter
- [x] Lever adapter
- [x] Ashby adapter
- [ ] Eightfold adapter, not written yet (Microsoft, Netflix): `pcsx/search` + `pcsx/position_details` (Microsoft: blocked, see Brick 8; covered by job-alert emails instead)
- [x] Amazon adapter (`search.json`, split by category to stay under the 10,000 cap)
- [ ] Contract tests per adapter against recorded responses
- [x] Incremental crawl: paged sources stop a query at the first page of already-stored ids (`max_pages` hard cap); board sources fetch the whole board
- [ ] Weekly full crawl for paged sources (Amazon) with `complete=True`, so their closed jobs go stale
- [x] Per-domain rate limit, backoff retries, dead-letter table

**Pipeline**
- [x] Normalize: location → ISO country code; title cleanup
- [x] Dedupe upsert on (company, source_job_id); `first_seen` / `last_seen`
- [x] Cross-source dedupe on company + canonical title + country (jobs from the same source are never merged)
- [x] Rule filter: India + Europe hubs (incl. Copenhagen), title keywords, exclusions (Staff, Principal, Manager, Intern, Contract), 4–6 YOE
  - Scope by `NormalizedJob.countries` (the truth), not `country`: a job is in scope if ANY of its countries matches the tier ("London or Dublin", "US / Canada")
  - Bare "Remote" with no country: Tier 1 → drop but count; Tier 1 Startups → keep, label "Remote (unspecified)"
  - Decided: Europe by country, not hub city (Munich in DE is in scope)
  - Lists live in `pipeline/filter_config.py`; min_yoe read from listings (all four platforms)
  - [ ] Per-company SDE level map (e.g. Google SWE III = the 4–6 YOE band); hook is `filter.sde2_levels`
- [x] LLM ranker with Structured Outputs (score, fit, reason) + rule-score fallback
  - `pipeline/rank.py`: static rubric + profile first, job last in `<job_posting>` tags; 5 at a time; 2 attempts; per-run token budget (`RANK_TOKEN_BUDGET`)
  - Ranks survivors with no LLM ranking for the current effective profile hash (rule rows re-ranked next run); stale jobs skipped
  - Description from the listing (stored for survivors only); `get_details` + re-filter only when the listing had none
  - Prompt caching: gpt-5.4 models do not cache the shared prefix across different jobs (checked live); revisit with gpt-5.6 explicit cache breakpoints
  - [ ] Pick RANK_MODEL (nano vs mini comparison done)
- [x] Mark jobs stale after 3 missed runs

**Digest**
- [x] HTML template: Tier 1 India, Tier 1 Europe; show the ORIGINAL title (`title`), never `title_canonical`
  - `digest/select.py` + `digest/render.py` + `digest/templates/digest.html.j2`; `--dry-run` writes `out/digest.html`
  - Every section: all High in full, top 10 Medium in full, every other Medium as a compact row; Low never sent
  - Exact duplicates (company + title + city + description hash) merged into one line
  - [ ] Gmail clips HTML over ~102 KB: the first (backlog) digest is ~129 KB, half of it inline styles
- [x] Run summary: include `NormalizeStats.as_counts()` per source in `Run.per_source_counts` (unknown-location share, target < 5%)
- [ ] Send via Gmail; idempotent via `Run.emailed_job_ids`; no email when nothing is new
- [x] **Gate:** 7 consecutive scheduled runs, 0 duplicate emails. Scheduled = Logic App timer runs
  (`trigger=timer`); manual runs do not count. Passed 11 Dec 2026: 16 timer runs in a row since 4 Dec, each at
  06:47 or 17:47 IST, 0 duplicates across 15 sent digests
- [ ] Renew the GitHub dispatch token before expiry (Dec 2027)

## Build order (Phases 2–4)

Specs and order: [docs/bricks/README.md](docs/bricks/README.md). Brick numbers never change; build in step order.
`Gate: plan` = Rahul approves the plan before building.

29 → 30 → 43 → 39 → evening-run speed-up (before step 5) → 33 → 40 → (Rahul: CV, `--score-all`, suggestions on) →
31 → 32 (**Phase 2 gate**) → 41 → 34 → 35 → 36 → 37 → 38 (**Phase 3 gate**) → 42 (optional)

## Phase 2 · Startups (weeks 4–5)

- [x] Migrations: Signal, Outreach, Command, Digest item; company startup fields (Brick 20)
- [x] Job-alert email source (Brick 21): `adapters/email_alerts.py`, platform `email_alert` (tenant = sender address)
  - Microsoft first (its careers API blocks plain HTTP); reads the bot inbox, never Microsoft's site
  - Exact From match + Gmail's DKIM pass (aligned with the From domain, or `extra.dkim_domains`); rejects counted
  - Processed Gmail ids in the crawl ledger; same job in two alerts yielded once; job id from the job URL path
  - No description: `has_description=False`, digest line says "ranked on title only"
  - `prefiltered: true` per source: the filter skips the title-keyword/level and experience rules only
  - `health_check`: a verified alert within `extra.alert_max_gap_days` (default 7)
- [x] YC directory ingestion (Brick 22): `ingest/yc_directory.py`, `python -m jobagent.jobs.yc`; daily; newest 2
  batches + upcoming relaxed, older batches within 4 years hiring + 10–500; stop rule recorded in `ingest_run`
- [x] Board detection (Brick 23): `pipeline/board_detect.py`, `python -m jobagent.jobs.boards`; finds each
  startup's Greenhouse/Lever/Ashby board on its own site (no LLM), validates it, saves it as a source;
  50 companies a day: older-batch hiring companies (10–500) first, by region (remote, India, Europe, rest), then
  the two newest started batches; hiring now (`company.is_hiring`, refreshed daily) first within each group;
  upcoming batches wait for their start date (`not_started`); outcomes in `board_check` (0 boards in the 50
  newest-batch companies checked on 13 Dec 2026)
- [x] Startup board crawl (Brick 24): `pipeline/startup_boards.py`, `db/startup_boards.py`,
  `python -m jobagent.jobs.startups --dry-run`; the boards board detection saved, crawled with the existing adapters
  in the same crawl step; 150 boards a run, oldest-crawled first, 300 s, one worker per platform host (all Ashby
  boards share one API host); gone/other company 3 runs in a row: stale, back to detection; 403: blocked, host
  stopped; `job.workplace_type`, `job.pay_text`, `job.secondary_locations` (display only, migration 0012); rank
  budget: companies.yaml jobs, then startup jobs that can be applied to, then the rest
- [x] Visa label + startup filter (Brick 25): `pipeline/visa.py` (India-based, YC field, description phrases, Remote OK,
  Unknown; display only, stored in `job.visa_label`); startups use Tier 1's 3–6 years with the overlap rule; table
  tests on real sentences (`tests/fixtures/visa/`, none offered sponsorship) plus written phrases
- [x] Tier 1 Startups "Open roles" digest section (before Brick 26): `digest/select.py` takes confirmed T1 and
  T1_STARTUP jobs; "Tier 1 Startups — Can apply" (India, Europe hubs, remote including India, and no country at
  all: bare "Remote" tagged "Remote (unspecified)", anything else "Location unclear") and "Tier 1 Startups —
  Outreach only" (every other location); the visa label on every startup line (worked out from the stored text
  for rows stored before Brick 25); rank budget: startup jobs with no country count as can-apply; same High /
  Medium rule as Tier 1, Low never sent
  - [ ] Still open: compact remainder capped at 20 lines (startups only); show workplace type and pay text; hide
    postings older than a cut-off?; a short list for Low founding-engineer roles?
- [x] Signals from data we already collect (Brick 26): `pipeline/signals.py` runs in every run (counts in the
  run summary); `python -m jobagent.jobs.signals --show` (last 14 days by kind; names locally only). Confirmed Tier 1
  Startups only. new_batch (the two newest started batches we hold, dated by the batch's start);
  first_eng_post and new_role (engineering title by the filter's word lists; never a job from the board's first
  crawl: `source.first_crawl_run_id`; new_role within 7 days); team_growth (>= 20% AND >= 3 people over the size
  stored 30+ days ago: `company_size` history, migration 0013). Idempotent on (company, kind, dedupe key). Location
  parser: US cities/states, Cologne, A Coruña, Montevideo, China, spaced "&"
- [x] Brick 27: YC job listings adapter, `adapters/yc_jobs.py` (salary, experience, visa fields)
  - Source: `ycombinator.com/companies/<slug>/jobs` (public; robots.txt allows it), embedded Inertia JSON; one live
    fetch of Revion's list page and one of its Founding Engineer job page (description there); trimmed fixtures
  - JobSource, platform `yc`, tenant = YC slug, full_listing; job id = YC's numeric id; URL = the YC job page, never
    the Work at a Startup apply link (login)
  - Salary columns (migration 0014): `job.salary_min`, `salary_max`, `salary_currency` from YC, Ashby compensation
    tiers and Lever salaryRange; `job.visa_text`; `job.merged_into_id`
  - Duplicates (`pipeline/dedupe.merge_yc_duplicates`): same company + canonical title + country, YC vs board only;
    the board record wins and gets its empty fields filled; never new or re-sent because of a merge
  - Hiring startups only, 120 pages + 20 job pages a run in 240 s, beside the crawl; 404 x3 stops a page until
    is_hiring changes; a block stops the host for the run, digest warning after 3 blocked runs in a row
  - Digest lines show pay text, else the structured salary; dry run `python -m jobagent.jobs.yc_jobs --dry-run`
- [x] Brick 28: take-your-shot scorer: 5 a day, max 2 per niche, cool-offs (suggestion score, HLD §6)
  - Startup companies are tracked and scored even with zero openings
  - Candidates: confirmed T1_STARTUP, 3–150 people or unknown (under 3 only when hiring or with an
    active engineering job), no open outreach, not cooling off
  - Rule pre-score (signal, stage, openness, roles) -> top 30 -> one LLM call each (fit, why_you, angle),
    cached 30 days in `company_fit` unless a new signal or profile change; `SUGGEST_TOKEN_BUDGET` per day
  - Final score: weighted fit + rule parts (`suggestion_weights` in the overrides file); first run of the day
    computes, the second reuses; 14 days untouched -> `expired` + 30-day cool-off (migration 0015)
  - `python -m jobagent.jobs.suggest --show` / `--estimate`
- [x] fix-suggest-scoring (before Brick 29): fit 0.65 / openness 0.15 / signal 0.10 / stage 0.05 / roles 0.05;
  signals out of the fit prompt; every candidate scored once (`--score-all`), picks from all cached fits;
  `prompt_hash` (migration 0016); clear "No sponsorship" companies excluded; "US citizen/visa only" is a clear
  no only for US jobs (`python -m jobagent.jobs.visa --relabel`); `extra_domains` override; `SUGGEST_ENABLED`
  (off); `--preview`, `--clear-unshown`; rubric: strong fit from the same domain OR the same kind of engineering
  problem; `evals.suggest_generality` (3 invented profiles x 16 companies, `--rubric old|new|both`); open-roles rule
  - SUGGEST_ENABLED stays false until my CV is updated and --score-all has run (build order step 7)
- [x] Brick 29 (step 1): digest sections Take your shot + Hot signals, job codes · Gate: none
  - One company numbering 1..N across both sections, written to `digest_item` before sending; jobs get a stable
    `J<job id>` code; command hints only when `COMMANDS_ENABLED`; Take your shot absent while `SUGGEST_ENABLED` is off
  - Unreviewed companies + `confirm`: 0 of 802 companies on 25 Dec 2026, and nothing can create one before VC
    ingestion: moved to v2
  - No migration: what was shown is read from `digest_item` of sent runs; a failed send shows everything again
  - Digest footer line (email only): "Matched against: <title> at <company> · <top 3 domains> · CV updated
    <date>", plus "check your CV" when the CV is over 90 days old
  - Size: 62 full job lines + 10 companies = 72 KB; ~95 full lines fit under 100 KB. Over that, a note at the top
    says Gmail may cut the email off (job lines have no cap)
- [x] fix-new-batch-signal: `new_batch` had never fired (companies of future batches, W27/X27/S27, counted as the
  newest): now the two newest batches that have started; in Hot signals after role news and team growth, at most 2
  companies per email, most useful first (suitable role, hiring, India/remote, cached
  fit; last when every opening fails my filter), none that only says No
  sponsorship; a team size of 0 or unknown is not printed; signals already stored are read once, not inserted again every run
- [x] Brick 30 (step 2): reply-command parser: `draft N`, `skip N reason`, `snooze N`, `sent N`, `replied N`
  (no `confirm`: moved to v2 by Brick 29) · Gate: none
  - From DIGEST_TO + DKIM only; N maps through the replied-to digest; each message applied once; turns on
    `COMMANDS_ENABLED`; "Your commands" block opens the next digest (migration 0017)
  - `draft N` only queues (`outreach.draft_requested_at`) until Bricks 31 and 32; they also remove "drafting not built
    yet" from the hint and the applied line, and add `sent` / `replied` to the hint
- [ ] Step 7 (Rahul): update the CV, run `--score-all`, set `SUGGEST_ENABLED=true`
- [ ] Brick 31 (step 8): research agent: brief with sources the agent really read (`agents/loop.py`, 10 steps,
  public contacts only, checked in code); triggered by `draft N`, 5 a day · Gate: plan
- [ ] Brick 32 (step 9): cold-email drafts + outreach tracker: draft-only personal Gmail (`gmail.compose`, no send
  call), 5 drafts/day cap · Gate: plan
  - suggested → drafted → sent → followed_up → closed, replied from sent or followed_up; one follow-up after 7 days;
    auto-close 14 days later with no reply (starts the 60-day cool-off)
  - Outreach tracker digest section; brief and sources never in the draft body
- [ ] **Gate:** first cold email sent from an agent draft

## Phase 3 · Agents + hardening (weeks 6–8)

- [ ] Evening-run speed-up (before step 5): evening runs took 15-17 of 20 minutes, mornings 11-13: one database round
  trip per statement in the YC directory step and when storing sources. Now batched; time per step in the run summary;
  a digest warning past 16 minutes. Done when an evening and a morning run finish in under 12 minutes.
  Left: the YC duplicate merge refills about 110 board jobs one at a time every run (about 20 s)
- [ ] healthchecks.io: HEALTHCHECK_URL is empty in timer runs, so no pings are sent (Rahul sets it with Brick 43:
  cron `47 6,17 * * *`, Asia/Kolkata, 1 hour grace)
- [ ] Brick 33 (step 5): Google adapter (embedded JSON; split queries under the 1,000-result cap) · Gate: plan
- [ ] Brick 34 (step 11): Meta via job-alert emails (the `email_alert` source from Brick 21; Meta parser only) · Gate: none
- [ ] Brick 35 (step 12): Uber and Apple adapters (job-alert emails considered first) · Gate: plan
- [ ] Brick 36 (step 13): source health checks: job count vs 7-day average, schema hash, digest warning box · Gate: none
- [ ] Cost per run logged (Brick 36: check `Run.cost_usd`, add a month-to-date line to the summary)
  - Per call done: `core/llm.py` (tokens, cached, latency, cost; prices in `core/llm_prices.py`); `LlmLedger` to total into `Run.cost_usd`
- [ ] Brick 37 (step 14): Workday adapter (Rahul names 3–5 companies first) · Gate: plan
- [ ] Brick 38 (step 15): self-repair agent: 15-step limit, `validate_feed` before any config goes live · Gate: plan
- [ ] **Gate:** one broken source repaired automatically

## Phase 4 · Tracker

- [x] Brick 43 (step 3): backups and storage warning: nightly `pg_dump` to Blob, backup before migrations, weekly
  restore test, size warnings · Gate: plan
  - Still to do (Rahul): first backup with the restore test ticked, then the README restore drill; after the first
    evening timer run, check that its `backup` job ran too
  - Trim (`jobs/trim.py`, by hand): nothing qualifies before late November 2027
- [ ] Brick 39 (step 4): applications and rounds in the database; delete-proof history; job reply commands
  (`applied J482` …); CSV import · Gate: plan
  - Teach `jobs/trim.py` to keep jobs with a decision or application (it refuses to run once the tables exist)
- [ ] Brick 40 (step 6): tracker UI, first version (FastAPI + HTMX on App Service F1, Entra sign-in; design
  `docs/design/tracker-sample.html`) · Gate: plan
- [ ] Brick 41 (step 10): follow-ups, Monday weekly summary, Outreach and Results screens · Gate: none
- [ ] Brick 42 (step 16, optional): status suggestions from forwarded emails, only after a month of UI use · Gate: plan

## v2

- [ ] Tier 1 list, left out on purpose on 26 Dec 2026 (counts from the boards that day):
  - 62 plain "Software Engineer" titles without a level or years: show them with a label, without new-grad roles
  - Cloudflare: its locations say "Hybrid"; read the real place from Greenhouse's `offices` field, then add it
  - Celonis and Fivetran: decide whether to add them
  - 71 Ashby jobs match only through a secondary location, which the filter does not read
  - Spotify (empty Lever board) and Confluent (moved to IBM's careers site): look again later
- [ ] Digest: compact rows show no age or years; most lines are compact while a backlog goes out
- [ ] Specialist-tool titles pass the filter as Medium ("Workato Engineer", "IAM Engineer"): decide whether to drop them
- [ ] The last job on a board never closes: an empty board does not count as a missed run (a broken board looks the same)
- [ ] `undo N`: take back a wrong `skip` or `snooze` (today it hides the company for 60 or 30 days)
- [ ] Suggester rubric is too generous for ML/data CVs on backend-only roles (7/12 vs 10/12 before). Fix before
  anyone with an ML CV uses the agent; likely needs a discipline check in code, not more wording.
- [ ] 4-week Other check (starts once the Tier 1 list and Tier 1 Startups are live): count High India roles per week from Tier 1 + Tier 1 Startups. If the 4-week average is < 5/week, add the Other tier: 15–20 hand-picked India tech centres in `companies.yaml` (tier `OTHER`) via job-alert emails (Brick 21 parser; Workday adapter only if several have no alerts), and an "Other — India" digest section (High only, at most 5, compact rows below Tier 1, twice a day). Otherwise, no Other tier
- [ ] Learned preference weights from replies
- [ ] Tracker sheet export (Company + Outreach)
- [ ] VC portfolio ingestion: a16z, Sequoia, Benchmark, Founders Fund, Accel, Lightspeed
  - With it (the first source of unreviewed companies): the digest's Unreviewed companies section and the
    `confirm N tier` reply command
- [ ] News signals: funding round, launch (signal kinds `funding` / `launch` exist since Brick 20)
- [ ] Public write-up + demo in README
