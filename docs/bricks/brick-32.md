# Brick 32: cold-email drafts + outreach tracker

Needs: 31 · Gate: plan · HLD: §6, §8

## Goal
`draft N` puts a ready-to-edit cold email in Rahul's personal Gmail Drafts. The system never sends it.

## Rules
1. `scripts/gmail_auth.py --account personal`, scope `gmail.compose` only, separate PERSONAL_GMAIL_* settings, README
   steps. That scope technically allows sending, so the code must contain no send call for this account: one small
   module that can only create drafts, and a test that fails if a send call appears in it.
2. The draft: To = the brief's public email, else empty. Under 120 words: who he is in one line, their hard problem, one
   concrete item from his profile, a small ask, "can start remotely from India". Plain, no flattery, no claim that is
   not in his profile or the brief.
3. **Notes stay out of the email.** The brief, sources and contact link go in the digest's Outreach tracker, never in
   the draft body, so they cannot be sent to a founder by mistake.
4. States: suggested -> drafted -> sent -> followed_up -> closed, and replied from sent or followed_up. `sent` and
   `replied` come from reply commands.
5. 7 days after `sent` with no `replied`: ONE follow-up draft, under 60 words, same thread if possible without reading
   his inbox. Never a second. 14 days after that with no reply: close, 60-day cool-off.
6. At most 5 drafts a day, follow-ups included. Over the cap: wait for the next day, and say so in the digest.
7. A draft is created once. A crash after Gmail accepted it must not produce a second one.
8. Digest **Outreach tracker** (position 7): drafts waiting, follow-ups ready, replies. Shown only when something needs
   him, numbered in the same sequence.
9. A rejected personal token shows as a digest warning and never stops the job digest.

## Tests
No send path; draft limits; every state move and the invalid ones; the cap; a single follow-up; auto-close; no duplicate
draft after a crash; no brief text in the draft body; token failure.

## Acceptance (Rahul)
Reply `draft 1`. Read the draft critically, edit it and send it himself, then reply `sent 1`.
That is the Phase 2 gate.
