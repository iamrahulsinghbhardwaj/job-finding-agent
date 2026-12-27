# Job Finding Agent

A twice-daily agent that crawls careers pages at Tier 1 companies and top startups, ranks new roles against my CV, and emails one digest with direct apply links and cold-email drafts ready to review.

**Status:** Phase 0 · Validate (design done, build not started)

| Doc | What's in it |
| --- | --- |
| [High-level design](docs/HLD.md) | Goals, architecture, tiers, adapters, agents, data model, stack, milestones |
| [TODO](TODO.md) | Every task by phase, with the gate that ends each phase |

## Architecture

A deterministic pipeline, with LLM agents (purple) only where the next step can't be known in advance.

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

## Three tiers

| Tier | Companies | Locations |
| --- | --- | --- |
| Tier 1 | ~50 hand-picked (FAANG+, big tech, infra, fintech, AI labs, Indian top product) | India + Europe hubs |
| Tier 1 Startups | YC + top VC portfolios, tracked even with no openings (cold outreach) | Anywhere |
| Other | Fortune 500 India engineering centres + remaining startups | India |

## Stack

Python 3.12 · httpx · Pydantic · Playwright · PostgreSQL (Neon free tier) · OpenAI API · Gmail API · GitHub Actions, triggered by an Azure Logic App. Hosting cost: ~$0.

## Milestones

```mermaid
flowchart LR
    P0["Phase 0 · Validate<br/>Week 1"] -->|"useful 5 of 7 days"| P1["Phase 1 · MVP<br/>Weeks 2–3"]
    P1 -->|"7 runs, 0 duplicates"| P2["Phase 2 · Startups<br/>Weeks 4–5"]
    P2 -->|"first cold email sent"| P3["Phase 3 · Agents<br/>Weeks 6–8"]
    P3 -->|"1 source auto-repaired"| V2["v2"]
```

## Gmail setup (digest sending)

The digest is sent **from a dedicated bot Gmail account** to your personal address (`DIGEST_TO`).
The bot's token has two scopes only: `gmail.send` and `gmail.readonly` (used to check, after an
interrupted run, whether a digest already went out, so nothing is ever sent twice, and to read your
reply commands).

1. **Create the bot account**: a new Gmail address used only for sending the digest.
2. **Google Cloud project**: at console.cloud.google.com, create a project (signed in as the bot),
   then *APIs & Services → Library → Gmail API → Enable*.
3. **OAuth consent screen**: *APIs & Services → OAuth consent screen*. User type **External**;
   app name e.g. "job digest"; your bot address as support and developer contact. Add the scopes
   `.../auth/gmail.send` and `.../auth/gmail.readonly`. Add the bot address under *Test users*.
   Then **Publish app** (status "In production"): while an app stays in "Testing", Google expires
   its refresh tokens after 7 days. Unverified is fine for your own account; you see a warning once.
4. **OAuth client**: *APIs & Services → Credentials → Create credentials → OAuth client ID*,
   application type **Desktop app**. Copy the client ID and secret into `.env` as
   `GMAIL_CLIENT_ID` and `GMAIL_CLIENT_SECRET`.
5. **Authorise once** (in your own terminal; the token is a secret):
   `uv run python scripts/gmail_auth.py --write-env`. Sign in **as the bot account**. The script
   writes `GMAIL_REFRESH_TOKEN` into `.env` without printing it.
6. **Recipient**: set `DIGEST_TO=` (your personal address) in `.env`.
7. **Check**: `uv run python -m jobagent.jobs.run --dry-run` writes `out/digest.html` without
   sending; `uv run python -m jobagent.jobs.run` sends.

For GitHub Actions, add the same four values (`GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET`,
`GMAIL_REFRESH_TOKEN`, `DIGEST_TO`) as repository secrets.

## Running it (GitHub Actions)

Three workflows in `.github/workflows/`:

| Workflow | When | What |
| --- | --- | --- |
| `run.yml` | 06:47 and 17:47 IST via an Azure Logic App, or by hand | migrate the DB (after a backup), then crawl, filter, rank and email the digest |
| `backup.yml` | after the evening timer run (the next morning if that failed), or by hand | back up the database; once a week, prove that the backup restores |
| `ci.yml` | every push to `main` and every pull request | ruff, pyright, pytest with a Postgres 18 service container; fails if any database test is skipped |

**Secrets** (*Settings → Secrets and variables → Actions → Secrets*):
`DATABASE_URL`, `OPENAI_API_KEY`, `CV_BLOB_SAS_URL`, `GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET`,
`GMAIL_REFRESH_TOKEN`, `DIGEST_TO`; optional: `PROFILE_OVERRIDES_SAS_URL`, `HEALTHCHECK_URL`;
for backups (see "Backups"): `AZURE_TENANT_ID`, `BACKUP_CLIENT_ID`, `RESTORE_CLIENT_ID`, `BACKUP_ACCOUNT`,
`BACKUP_CONTAINER`, `BACKUP_HEALTHCHECK_URL`.

**Variables** (same page, *Variables* tab; not secret): `RANK_MODEL`, `PROFILE_MODEL`; optional:
`RANK_TOKEN_BUDGET`, `STORAGE_LIMIT_MB` (the database plan's limit, default 1024), `SUGGEST_ENABLED`, `COMMANDS_ENABLED` (reply commands are on unless this is `false`);
and `JOBAGENT_ENABLED`.

**Reply commands.** Reply to a digest from the `DIGEST_TO` address, above the quoted email, one command per
line: `draft 2`, `skip 3 stack` (or `domain`, `stage`, `location`), `snooze 1`, `sent 2`, `replied 2`. The
number is the company's number in the email you reply to. The next run applies them, and the next digest
opens with the results.

**Switching it on.** Timer runs (the Logic App) only back up the database until the variable `JOBAGENT_ENABLED` is
`true`; setting it to `false` stops the digest again, not the backups. Set it only after the first digest has been checked by hand
(see "Gmail setup"): the first send emails the whole backlog.

**Running by hand.** *Actions → run → Run workflow*, leave `trigger` as `manual`, then pick `mode`:
- `dry-run` (the default): the full pipeline with counts only; nothing is sent or marked as emailed;
- `send`: the same as a timer run, except that it never pings the health check.

**What the logs show.** Counts only: jobs per source, filter reasons, ranking tokens and cost, and
digest line counts. Never titles, reasons, your profile, addresses or URLs. `CI=true` hides the
top-10 list, GitHub masks secret values, and `out/digest.html` is never uploaded.

**When something fails.** A failed send, ranking error or crash fails the workflow, and GitHub emails
you (*Settings → Notifications → Actions*). A failed send is retried by the next run without
duplicates. Tokens that expire: `CV_BLOB_SAS_URL` (the run warns 14 days ahead; generate a new SAS
URL) and `GMAIL_REFRESH_TOKEN` (if revoked, run `scripts/gmail_auth.py` again).

**Dead-man's switch (optional).** Catches what failure emails cannot: a trigger that stopped, or a
run that never started.
1. At healthchecks.io (free plan), create a check with a **Cron** schedule: `47 6,17 * * *`,
   time zone **Asia/Kolkata**, **Grace 1 hour**. One missed or failed run and it emails you within the
   hour.
2. Copy its ping URL into the secret `HEALTHCHECK_URL`.
3. Every successful *timer* sending run (the Logic App, `trigger=timer`) pings it at the very end.
   Dry runs and manual runs do not, so a test by hand can never hide a dead trigger. A failed ping
   never fails the run.

### Scheduling

The workflow is triggered from outside GitHub; GitHub only executes it. The **only automatic
trigger is an Azure Logic App** (Consumption plan), which calls GitHub's `workflow_dispatch` API at
06:47 and 17:47 IST with `mode=send` and `trigger=timer`. `run.yml` has no `schedule:` trigger.

**Why no GitHub cron.** GitHub's scheduled runs are best-effort: when GitHub is busy they start
hours late or are dropped without a trace (no failed or skipped run appears). In the first week
here, three slots in a row were dropped and one run started 10.5 hours late. A cron kept as a
backup made things worse, not safer: its runs pinged the health check, so a dead Logic App would
never raise an alert. One trigger, watched properly, is simpler.

A missed slot loses nothing: the next run emails everything new since the last one. Timer runs are
the scheduled runs (for example, for the Phase 1 gate in TODO.md).

**Failure detection.** Three independent signals:
1. **Azure Monitor alert on failed Logic App runs**: on the Logic App, *Alerts → Create → alert
   rule*, signal **Runs Failed**, condition greater than 0, with an action group that emails you.
   Catches a bad token or request (401/403/404/422 below) within minutes.
2. **healthchecks.io** (the dead-man's switch above): no successful timer run within
   an hour of its slot. Catches a
   Logic App that stopped firing at all, or runs that start but fail.
3. **GitHub's token-expiry email**: sent before the dispatch token expires (see "Token renewal").

**Setup** (once; names below are the ones this README assumes):
1. **GitHub token.** *Settings → Developer settings → Fine-grained tokens*: repository access
   *only this repository*; permissions **Actions: Read and write** and **Metadata: Read-only**
   (added automatically); expiry 1 year.
2. **Key Vault.** Add the token as a secret in your vault (any name you choose; it is not recorded here).
3. **Logic App** (Consumption). Turn on its **system-assigned managed identity**, and give that
   identity the **Key Vault Secrets User** role on the vault.
4. **Recurrence trigger.** Frequency *Day*, interval 1, time zone *(UTC+05:30) India Standard Time*,
   at hours **6, 17** and minute **47**.
5. **Get secret** (Key Vault connector, authenticated with the managed identity): the secret from
   step 2. In its settings turn on **Secure outputs**.
6. **HTTP** action:
   - Method `POST`, URI
     `https://api.github.com/repos/<owner>/<repo>/actions/workflows/run.yml/dispatches`
   - Headers: `Accept: application/vnd.github+json`, `Authorization: Bearer <the secret's value>`
     (dynamic content from step 5), `X-GitHub-Api-Version: 2022-11-28`, `User-Agent: job-digest-timer`
     (GitHub rejects requests without one).
   - Body: `{"ref": "main", "inputs": {"mode": "send", "trigger": "timer"}}`
   - Settings: **Secure inputs** and **Secure outputs** on (so the run history never shows the
     token); **Allow chunking** off.
   - Success is `204 No Content`.

**Troubleshooting** (by the HTTP action's status in the Logic App run history):

| Status | Meaning | Fix |
| --- | --- | --- |
| 401 | Token wrong, expired or revoked | Regenerate it and add it as a new version of the Key Vault secret |
| 403 | Token lacks *Actions: Read and write*, or the `User-Agent` header is missing | Fix the token's permissions or add the header |
| 404 | Token not scoped to this repository (GitHub answers 404, not 403), or a wrong owner/repo/workflow in the URI | Give the token access to this repository; check the URI |
| 422 | An input `run.yml` does not declare (for example `trigger` before it existed), or a bad `ref` | Match the body's inputs to `run.yml` on `main` |

If the Get secret step fails instead, check the identity's role on the vault.

**Token renewal.** The token expires after a year (December 2027; GitHub emails a reminder before).
Before then, regenerate it (or create a new one with the same settings) and add it as a **new
version** of the same Key Vault secret. The Logic App reads the latest version, so nothing
else changes. If it lapses, every timer call fails with 401: the Azure Monitor alert fires at once,
and the health check an hour later.

## Backups

Neon's own undo reaches back 6 hours. So every evening, after the digest, the whole database is saved to a
private Azure Blob container; if that fails, the next morning run tries again. A migration is applied only
after a backup, and once a week the newest backup is restored into a throwaway database and every table's row
count is compared. In the container:

- `daily/`: 30 days (an Azure lifecycle rule deletes older ones). `-pre-migration` = taken before a migration.
- `monthly/`: the first backup of each month, kept forever.
- Each `.dump` has a `.json` beside it with the number of rows in every table.

**By hand:** *Actions → backup → Run workflow*; tick *restore test* to prove it as well.

**When something fails:** GitHub emails you, the next digest says so, and a second healthchecks.io check
(**Period 1 day, Grace 14 hours**, so the morning retry comes first) emails you when no backup succeeded.

### Restore a backup

**Real loss, first:** set the variable `JOBAGENT_ENABLED` to `false`. After a bad migration, also revert its PR
on `main` before step 9, because every run (dry-run too) applies migrations.

1. portal.azure.com → *Storage accounts* → the backup account → *Containers* → the container → `daily`.
2. Pick a `.dump` and download it, with the `.json` of the same name. Names are in UTC: India time minus 5:30.
   - Drill: the newest one.
   - Real loss: the newest one from **before** the damage (later ones already contain it). Older: `monthly`.
   - Bad migration: the `-pre-migration.dump` taken just before it.
3. console.neon.tech → the project → *Branches* → *New branch* from `main`. Name it `restore-drill`, or
   `restored-<date>` for a real loss, as it becomes the live one.
4. In that branch, create a new database named `restored`. (The branch starts as a copy of `main`, so its own
   database is already full. The backup goes into this empty one.)
5. *Connect* → that branch, database `restored`, **Connection pooling off** → copy the string.
6. In a terminal, type `read -rs RESTORE_URL` and press Enter, then paste the string and press Enter. Nothing is
   shown, and the password stays out of the history. Use the same terminal for steps 7 and 8.
7. Restore. No output means it worked:
   `/opt/homebrew/opt/postgresql@18/bin/pg_restore --no-owner --no-acl --exit-on-error -d "$RESTORE_URL" ~/Downloads/<file>.dump`
   (the full path matters: a plain `pg_restore` may be an older version)
8. Count the jobs, and compare with `"job"` in the `.json`:
   `/opt/homebrew/opt/postgresql@18/bin/psql "$RESTORE_URL" -c 'select count(*) from job'`
   The same number proves that the file restored, not that its data is good: after a real loss, compare the `.json`
   with one from a few days earlier too.
9. **Drill:** delete the branch and both downloaded files. **Real loss:** put the string in the GitHub secret
   `DATABASE_URL` and in `.env`, run *Actions → run* as a dry-run, then set `JOBAGENT_ENABLED` back to `true`.
   Jobs emailed after that backup may be emailed once more. Delete both downloaded files: they hold private data.

If Neon itself is gone: make a new Neon project, then follow steps 4 to 9 there.

### Setting up backups

Once, in this order:
1. **Azure storage account**, used only for backups: Standard, LRS, storage account key access off, soft delete
   14 days for blobs and containers; in it, one private container.
2. **Lifecycle rule:** delete base blobs created over 30 days ago, prefix `<container>/daily/`.
3. **Two app registrations**, a writer and a reader, no client secret. In each: *Certificates & secrets →
   Federated credentials → Add → Other issuer*; issuer `https://token.actions.githubusercontent.com`, audience
   `api://AzureADTokenExchange`, and as subject the repository's prefix followed by `:ref:refs/heads/main`. Read
   the prefix with `gh api repos/<owner>/<repo>/actions/oidc/customization/sub`. Do not use the "GitHub Actions"
   scenario if the prefix contains ids (`owner@123/repo@456`): it fills in the older form.
4. **Roles on the container.** Writer: a custom role whose only data action is
   `Microsoft.Storage/storageAccounts/blobServices/containers/blobs/add/action` (it can create files, not read,
   overwrite, delete or list them). Reader, and you, to download a backup: *Storage Blob Data Reader*. Being
   the subscription's Owner is not enough to read files.
5. **healthchecks.io** check for backups, and the secrets listed under "Running it".
6. *Actions → backup → Run workflow* with *restore test* ticked.

### Database nearly full

The digest warns at 70% and at 85% of `STORAGE_LIMIT_MB`. At 100% Neon refuses to save anything.
Nothing can be trimmed before late November 2027: until then, go to step 3.

1. `uv run python -m jobagent.jobs.trim` counts the descriptions of jobs closed for over 12 months. It writes
   nothing.
2. `uv run python -m jobagent.jobs.trim --apply` empties them (the jobs stay). This cannot be undone, except from a
   backup. The freed space is reused for new jobs, so the size shown may not go down.
3. Not enough? Move to a larger Neon plan and set the variable `STORAGE_LIMIT_MB` to its limit.

## Tests

`uv run pytest -q` runs the whole suite in about 15 seconds. The database tests need a local
**Postgres 18** (the same major version as Neon); without `TEST_DATABASE_URL` they are skipped.
Neon is no longer used for tests: production data stays on Neon, tests never touch it (they refuse
to run when `TEST_DATABASE_URL` equals `DATABASE_URL`).

Setup on macOS with Homebrew:

```sh
brew install postgresql@18
# Only if an older Postgres already listens on 5432: give 18 its own port.
echo "port = 5433" >> "$(brew --prefix)/var/postgresql@18/postgresql.conf"
brew services start postgresql@18
"$(brew --prefix postgresql@18)/bin/createdb" -p 5433 jobagent_test   # -p 5432 if you kept the default
```

Then add one line to `.env` (port 5432 if you kept the default):

```sh
TEST_DATABASE_URL=postgresql://localhost:5433/jobagent_test
```

Each test session migrates into its own schema and drops it at the end; each test is rolled back.
CI does the same against a throwaway `postgres:18` service container, with no secrets.

## Ranking evals

Check whether a prompt or model change made the ranking better or worse, against your own labels.
Labels and results live in the database (`eval_label`, `eval_result`); output is counts and metrics only.

```bash
uv run python -m evals.label                 # label 30 jobs: 2 = would apply, 1 = maybe, 0 = no
uv run python -m evals.run_eval --noise-check    # once per model / --repeat: how much a rerun moves
uv run python -m evals.run_eval              # Precision@10, Recall@20, MRR, nDCG@10 and the change
```

- Labelling is blind: no score, fit or reason (`--show-reason` adds the reason). Cards cover High,
  Medium and Low, and `--include-rejected PCT` (default 10) mixes in jobs the filter dropped.
- `run_eval` re-ranks labelled jobs with the current prompt and `RANK_MODEL` (`--model` to try
  another) and never touches stored rankings. `--repeat N` averages N rankings per job. A change no
  bigger than the last noise check shows as `~ (noise)`. About $0.002 per job per repeat.
- Run `evals.label` locally only: it prints job details.

## License

See [LICENSE](LICENSE).
