---
name: brick
description: Build one brick from docs/bricks end to end (plan, independent review, build, tests, review) and leave it staged for Rahul to commit.
argument-hint: "<brick number> [plan]"
disable-model-invocation: true
---

Build brick **$ARGUMENTS**. Typing this command is Rahul's approval to plan and build it. It is not approval to
commit, push, open a PR, merge, or decide anything listed under "Stop and ask". If the argument includes `plan`,
stop after step 3 and show the plan.

## 1. Start
- Read CLAUDE.md, `docs/bricks/brick-<N>.md`, the HLD sections it names, and the brick's TODO entry.
  No spec file: stop and say so. Never invent a spec.
- `git status` must be clean and the bricks named in the spec's "Needs" line merged into origin/main. If not, stop.
- `git fetch origin`, then `git switch -c brick-<N>-<short-name> --no-track origin/main`.
  If the branch already exists, continue the work on it.

## 2. Plan
- Read the code first. The spec was written earlier: where it disagrees with the code or real data, the facts win,
  and the difference goes in the report.
- Measure instead of assuming: for every filter, cap or threshold, count what it keeps and drops in real data
  (read-only). For every job or company field you change, find everything that reads it.
- Write the plan to `.brick/plan.md`: files, migration, behaviour, tests, the counts, open questions with your
  recommended answers.

## 3. Review the plan
- Run the `brick-reviewer` agent: give it the brick number and "plan review".
- Fix every blocker, or write in the plan why it is wrong. Review again until no blockers; at most 2 rounds.
- Answer open questions yourself, choosing the simplest option that fits the HLD, and record each decision in the
  plan. Questions under "Stop and ask" go to Rahul.
- If the spec says `Gate: plan`, show Rahul the plan and wait for his yes.

## 4. Build
- Build only what the plan says, tests alongside. Update HLD and TODO as part of the brick.
- While building, run only the tests for the files you changed. At the end run ruff, pyright and the full suite once.
  Never run it a second time with `CI=true`: tests/conftest.py clears CI, so that run is identical. Database tests use
  the local Postgres in TEST_DATABASE_URL. All must pass. Never skip, delete or loosen a test to get a pass.

## 5. Review the diff
- `git add` the brick's files by name, then `git diff --cached origin/main > .brick/diff.patch`.
- Run `brick-reviewer` with the brick number and "diff review". Fix blockers, re-run the checks, refresh the patch,
  review again; at most 3 rounds. If blockers remain, stop and report them.

## 6. Report, then stop
Leave everything staged. Report in this order, short and in plain words:
1. What changed for Rahul (what he will see or be able to do).
2. Decisions you made for him, one line each with the reason. Differences from the spec.
3. Test results (passed, failed, skipped, time taken), and what the reviewer found and you fixed.
4. What you are unsure about, and anything not verified.
5. His acceptance check, copied from the spec, with exact commands.
6. The `git commit`, `git push` and `gh pr create` commands for him to run, with a PR title and body.

## Stop and ask
Stop, give the question with your recommendation, and wait, when:
- a new dependency, service, paid product, secret, OAuth scope or external site is needed;
- a live call is needed that the spec does not list, or a site returns 403 or a challenge;
- real data contradicts the spec in a way that changes what Rahul gets (for example, a rule drops more than a
  quarter of the companies or jobs it applies to, and the spec does not say so);
- the change could make a known job look new, re-send something already emailed, or alter identity or dedupe rules
  beyond the spec;
- anything would be sent to someone other than DIGEST_TO;
- a migration drops or rewrites existing data;
- the running cost would rise by more than $0.25 a day;
- CLAUDE.md, tiers in companies.yaml, `.claude/` or CI checks would need to change.

The local .env points at the production database. Read from it only. Never run migrations or a real run against it;
migrations reach production through the workflow after merge.
