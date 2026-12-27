This file is tracked in git; change it only when a rule changes, in its own commit.

# Job Finding Agent — rules for Claude

This file holds the permanent rules. Brick prompts come in chat; this file changes only when a rule changes.

## What this is
A twice-daily job crawler + ranker that emails one digest. Full design: docs/HLD.md. Task list: TODO.md.
Read the relevant HLD section before starting a task.

## Stack (do not add to it without asking)
Python 3.12 · uv · httpx (async) · tenacity · Pydantic v2 · pydantic-settings · SQLAlchemy 2.0 + Alembic + psycopg 3 ·
OpenAI Python SDK (AsyncOpenAI, Structured Outputs) · tiktoken · Jinja2 · Gmail API (google-api-python-client,
google-auth-oauthlib) · pypdf · selectolax · Playwright (discovery only) · pytest + pytest-asyncio + respx · ruff ·
pyright (basic).
Not used: LangChain, LiteLLM, requests, BeautifulSoup, Docker (except the postgres:18 service container in CI and
the restore test), any vector DB.

## Layout
src/jobagent/
  core/       models, contracts, settings, http client
  adapters/   one module per hiring platform or custom site
  pipeline/   normalize, dedupe, filter, rank, orchestrator
  agents/     discovery, research, suggester (later phases)
  ingest/     company directories (YC; VC portfolios later) -> companies
  digest/     templates, render, gmail
  db/         SQLAlchemy models, repository functions
  jobs/       entry points (python -m jobagent.jobs.run, jobagent.jobs.yc)
evals/        ranking evals (label, metrics, run_eval); local tools
tests/        mirrors src/; fixtures in tests/fixtures/
companies.yaml   registry; tiers are set by Rahul, never by code
migrations/      Alembic

## Commands
uv sync · uv run pytest · uv run ruff check --fix . · uv run ruff format . · uv run pyright

## Rules
- Every change ships with tests. All of pytest, ruff and pyright must pass before you say you're done.
- External APIs: make ONE live call, save the response under tests/fixtures/, then code and test against the
  fixture. Tests never hit the network.
- Never commit secrets. Settings come from env vars via pydantic-settings; .env is gitignored; .env.example lists
  names only.
- Never name Key Vault secrets, vaults, resource groups or subscriptions in repo files.
- HTTP: PoliteClient (core/http.py: per-domain rate limit, retries) for crawling public sites and plain downloads
  (the CV via its SAS URL, the tiktoken table). The SDKs for my own accounts' APIs (OpenAI, Gmail). Plain httpx for my own
  Azure Blob backups (core/azure_blob.py) and the health-check pings. No logins,
  no CAPTCHA solving, no proxies.
- If a site returns 403 or blocks you, stop and report. Do not work around it.
- Type hints everywhere. Small functions. No global state except settings.
- Do not change files outside the scope of the current task. Do not add dependencies without asking.
- When done, summarise: files changed, how to test, anything you were unsure about, and what we did and why.

## Logging (logs are public: GitHub Actions)
- Log counts and ids only. Never job titles, descriptions or ranking reasons, CV or profile text, email
  addresses, subjects or content, tokens or keys, or URLs with a query string (log host + path only).
- httpx and httpx2 loggers at WARNING (their INFO lines carry full URLs); the Google API client at WARNING.
- SQLAlchemy engines use hide_parameters=True, so errors never quote values.
- Error messages that reach logs carry type, host and status only, never response bodies or input values.
- Tools that print job details (local debugging, evals.label) refuse to run in CI.

## Workflow
- One brick = one branch. Specs: docs/bricks/brick-<N>.md, numbered as in TODO.md.
- `/brick <N>` is my approval to plan and build that brick. It stops for the cases in its "Stop and ask" list, and
  waits for my yes on the plan when the spec says `Gate: plan`.
- For anything else: plan first; build only after I approve.
- You stage; I commit, push, open the PR and merge. Show me the report and the commands.
- No Co-Authored-By line in commit messages or commit commands.
- Never print .env values; never ask me to paste secrets into chat.

## Agents
- Every agent loop has a maximum step count, a token budget, and tool outputs capped at a fixed size
  (text extracts only, never raw HTML).
- Every tool call is logged as tool name + counts only (never arguments, page text or contacts).

## Outreach
- The system only ever creates DRAFTS. It never sends email to anyone except the digest to DIGEST_TO.
- One follow-up maximum; daily cap of 5 outreach drafts; 60-day cool-off after a skip or contact.

## Contacts
- Only from public routes: a published email, a company careers/contact address, a public profile URL.
- No guessed email patterns, no SMTP probing, no scraping behind logins (no Work at a Startup, LinkedIn or
  Naukri).

## Tiers
- Tiers in companies.yaml are set by me and always win; a company in companies.yaml is confirmed.
- Companies found in the YC directory get T1_STARTUP by policy (confirmed).
- Adding a company to companies.yaml: check Greenhouse, Lever and Ashby first, verify that the board really belongs
  to that company, and ask me for the tier.
- Any other new company gets a suggested tier only and stays review_status = unreviewed until I confirm it.
  Unreviewed companies appear ONLY in the digest's Unreviewed section, never among jobs or suggestions.

## Data
- No private data is ever committed: CV, profile, tokens, keys, my rankings or labels. Public job postings used
  as test fixtures are fine.
