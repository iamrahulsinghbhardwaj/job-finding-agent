# Brick 33: Google jobs

Needs: none · Gate: plan · HLD: §5

## Goal
Google's India and Europe-hub engineering jobs in the Tier 1 digest.

## Rules
1. Check robots.txt for the careers host first. If the results path is disallowed, or the page answers with a 403,
   challenge or login: stop and report. Then plan it as an `email_alert` source, as Microsoft is.
2. HLD expects JSON embedded in the results page. Verify with ONE live fetch of one search; trimmed fixture. A second
   fetch, of one job page, only if the list lacks the description.
3. `adapters/google.py`, platform `google`, on the existing JobSource contract. Google's own job id; the public job URL.
4. The HLD notes a cap of 1,000 results per query: split by country and keyword so no query reaches it, and report a
   query that does as incomplete, never as "the rest closed".
5. Incremental crawl as for Amazon: stop when a whole page is known; first run backfills.
6. Pages per run and time budget: propose numbers inside the 20-minute job, with the worst case.
7. `companies.yaml` is Rahul's: give him the entry to add, tier T1.

## Tests
Fixture parsing, paging and early stop, the cap reported, moved data fails loudly (not "0 jobs"), 403 blocked.

## Acceptance (Rahul)
`python -m jobagent.jobs.fetch` for Google; open 5 jobs and compare title, location and years with the site.
