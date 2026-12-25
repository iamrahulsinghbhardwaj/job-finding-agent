# Brick 37: Workday adapter

Needs: 36 · Gate: plan · HLD: §5

## Goal
One adapter for the many large companies on Workday.

## Rules
1. Rahul names 3 to 5 target companies on Workday. Without names: stop and ask.
2. Workday career sites load jobs from a public JSON endpoint per tenant and site. Verify on ONE company, one live call,
   after robots.txt. Trimmed fixture.
3. `adapters/workday.py`, platform `workday`, tenant config = host, tenant, site.
4. "Posted 30+ days ago" is not a date: leave it empty. Relative dates are set on first sight only.
5. Descriptions come from a second request: only for new jobs that pass the filter, capped per run.
6. Each tenant is its own host: respect the rate limit per host, and one blocked tenant never affects another.
7. Give Rahul the `companies.yaml` entries.

## Tests
Fixture parsing, paging, relative dates, detail cap, one tenant blocked, moved data fails loudly.

## Acceptance (Rahul)
5 jobs from 2 companies compared with their sites.
