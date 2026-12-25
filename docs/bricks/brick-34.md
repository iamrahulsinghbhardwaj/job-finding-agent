# Brick 34: Meta by job-alert email

Needs: none · Gate: none · HLD: §5 (email-alert sources)

## Goal
Meta jobs in the Tier 1 digest without crawling Meta's site.

## Rules
1. Rahul subscribes the bot address to Meta's job alerts and confirms one alert arrived. No alert yet: stop and ask.
2. Reuse `adapters/email_alerts.py`: exact sender, DKIM pass, processed-id ledger. Add only a Meta parser.
3. Read one real alert from the bot inbox. Commit only an invented fixture with the same structure: no address, name or
   tracking token from the real email.
4. Store the clean job URL. Never follow a tracking link. If the job id is only in the tracking link, stop and ask.
5. No description: "ranked on title only", as for Microsoft. `prefiltered: true`.

## Tests
Parser on the invented fixture, wrong sender, DKIM fail, the same job in two alerts, a layout change fails loudly.

## Acceptance (Rahul)
After the next alert, its jobs are in the digest and the links open the right pages.
