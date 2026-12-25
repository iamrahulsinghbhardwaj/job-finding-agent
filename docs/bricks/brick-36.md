# Brick 36: source health checks

Needs: none · Gate: none · HLD: §10 failure table, source health

## Goal
Know within a day when a source silently stops working.

## Rules
1. Store each source's job count and schema hash per run. First list what exists already (health_check, dead_letter, the
   YC and Neon warnings) and build only what is missing.
2. Warn when, for 2 runs in a row: the count is 0 where the 7-day average is 5 or more; or it fell by over 70%; or the
   schema hash changed and parsing lost a required field. Small boards (average under 5) warn only on errors.
3. One warning box in the digest, at most 5 sources, worst first, "and N more". Each is shown when it starts, then weekly,
   and once when it recovers.
4. If nothing else is new, a warning lasting 3 days sends a short email by itself, to DIGEST_TO only.
5. A source that fails its check does not mark its jobs closed.
6. Total cost per run: check that it is already saved in Run.cost_usd; add a month-to-date line to the summary.

## Tests
Each rule with a case that fires and one that does not, two-run rule, recovery, small boards, jobs not closed.

## Acceptance (Rahul)
Break one source locally with a wrong tenant: the warning appears on the second dry run and clears after the fix.
