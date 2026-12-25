# Brick 35: Uber and Apple jobs

Needs: 33 · Gate: plan · HLD: §5

## Goal
Uber and Apple engineering jobs in the Tier 1 digest.

## Rules
1. One company at a time. For each: robots.txt, then find the public data the careers page itself loads. Playwright may
   be used once per site, locally, to see its requests (it is a discovery-only tool; no crawling with it).
2. Try job-alert emails first in the plan: if the company offers them, compare effort and reliability, and recommend.
3. Any login, token tied to a session, challenge or 403: stop for that company and report. Ship the other one alone.
4. Same contract, paging, incremental and budget rules as Brick 33. ONE saved response each, trimmed.
5. Give Rahul the `companies.yaml` entries.

## Tests
As Brick 33, per adapter.

## Acceptance (Rahul)
5 jobs per company compared with the site.
