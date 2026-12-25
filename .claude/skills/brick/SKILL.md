---
name: brick
description: Build one brick from docs/bricks end to end (plan, two independent reviews, build, tests, review of the diff and the real output) and leave it staged for Rahul to commit.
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
  recommended answers, and a "Decisions made" list: each choice the spec leaves open, with its reason. Check
  `docs/decision-guide.md` first. Add to the list whenever you decide something later.

## 3. Review the plan
- Answer open questions yourself, choosing the simplest option that fits the HLD and the guide, and add each to
  "Decisions made". Questions under "Stop and ask" go to Rahul.
- Run the `brick-reviewer` agent: give it the brick number and "plan review".
- Then run the `product-reviewer` agent the same way. It speaks for Rahul, but its yes is never his approval.
- Fix every blocker, or write in the plan why it is wrong. Review again until no blockers; at most 2 rounds for each
  agent.
- When the two disagree, correctness and safety win, then usefulness, then simplicity. Mark that decision "reviewers
  disagreed" in the list, and mark those where `product-reviewer` found "no rule".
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

## 6. Real output review
Only if the brick changes something Rahul sees (email, page, list). Otherwise say in `.brick/report.md` why it was
skipped, and if "Decisions made" grew after step 3, run `product-reviewer` with "decisions review" instead.
- Build the real output from live data into `out/` (gitignored): read-only, no full crawl, nothing sent. If live data
  can't show the change (for example, it needs a migration that isn't applied), use the closest real data and list
  that under "Not verified".
- Next to it, write `out/review-context.md` for the reviewer, who can't query the database: the output's path, which
  sections the brick changed, a short summary of the profile and filters, and for each item its ranking and score,
  whether it passes the filter, and when it was last emailed.
- Run `product-reviewer` with the brick number and "output review"; it also judges "Decisions made". Fix blockers,
  rebuild the output and review again; at most 2 rounds. If blockers remain, stop and report them. Correctness and
  safety still win: a fix never reopens a `brick-reviewer` blocker. Mark the list as in step 3.
- If a fix changed code: related tests, a new patch and "diff review", then the full suite once more.

## 7. Report, then stop
Leave everything staged. Write two files first:
- `.brick/report.md`, the details: files changed, every decision with its reason and the rule or precedent
  used, differences from the spec, test results (passed, failed, skipped, time taken), what each reviewer found and you
  fixed, how to test, what we did and why.
- `.brick/pr.md`, the PR text. It becomes public: no profile, CV, ranking or contact details.

Then report in chat, at most 15 lines, in plain words:
1. What Rahul will notice.
2. Only the decisions marked "no rule" or "reviewers disagreed", one line each. If there are none, say so in one line.
3. Not verified.
4. His check, copied from the spec, with exact commands.

After those lines, one block with the commands for him to run: `git commit`, `git push`, and on one line
`gh pr create --title "..." --body-file .brick/pr.md`.
No open questions at the end: a question is either a "Stop and ask" case, asked when it came up, or already decided
and listed.

## 8. Changes after the report
Any later change, whether Rahul asked for it or you found it, gets all of this again without him asking: the related
tests, a new patch and "diff review", step 6 if it changes what he sees, then the full suite once. Stage it, update
`.brick/report.md` and `.brick/pr.md`, and report as in step 7. If the PR is already open, give
`gh pr edit --body-file .brick/pr.md` instead of `gh pr create`.

When Rahul overrules a decision, also propose one new line for `docs/decision-guide.md`, as its last section says: a
precedent if a rule already covers it, a new rule only if none does. Show the exact line; add it only after his yes.
The guide is public: no profile, CV, ranking or contact details.

## Stop and ask
Ask Rahul only in the cases below. For anything else, take the option you would recommend and list it as a decision.
In these cases, stop, give the question with your recommendation, and wait:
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
