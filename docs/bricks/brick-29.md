# Brick 29: digest sections, Take your shot + Hot signals

Needs: 28 and the suggester scoring fix · Gate: none · HLD: §6, §8

## Goal
Show the startups worth a cold email in the digest, readable on a phone in under 10 seconds per company.

## Rules
1. **Take your shot** (HLD §8 position 6): today's suggestions, up to 5, numbered. Company, one_liner, why_you,
   angle, size + batch, number of open matching roles, YC page and website links. Only in the first digest sent
   that day.
2. **Hot signals** (position 3): companies with a signal in the last 7 days, newest first, top 5, numbered. The signal
   in plain words ("new backend role 2 days ago", "team 12 to 17"); why_you if a cached fit exists. Each signal is
   shown once, like jobs. A company in the same email's Take your shot is not repeated here.
3. **Numbering:** one sequence 1..N across both sections, companies only, never jobs. Every numbered item is written
   to digest_item for that run before sending.
4. **Command hints** ("Reply: draft N / skip N reason / snooze N") only when setting COMMANDS_ENABLED is true.
   Default false; Brick 30 turns it on.
5. A digest with only suggestions or signals is still sent. The subject counts them:
   "9 new: 2 Tier 1, 2 Startup · 5 to reach out to".
6. **Unreviewed companies:** count them, and find what can create one. If zero and nothing can before v2, move that
   section and the `confirm` command to v2 in TODO instead of building them.
7. **Job codes:** every job line shows a short stable code, `J<job id>` (e.g. J482), the same in every email. Companies
   keep their per-email numbers, so `draft 2` is a company and `applied J482` is a job.
8. **Footer:** "Matched against: <current title> at <company> · <top 3 domains> · CV updated <date>", plus "check your
   CV" when the file is over 90 days old. Email only, never logged. Leave out a date that cannot be read.
9. SUGGEST_ENABLED stays false until Rahul's CV is updated. With it off, Take your shot is absent, not empty.
10. one_liner, why_you and angle are untrusted: escaped. Whole email under Gmail's ~100 KB clip limit with every
   section full: measure it and report the size.

## Tests
Snapshot with invented data; job codes stable across two digests; footer with and without a CV date; numbering continuous and equal to digest_item; no company twice; suggestions only in the
first digest of the day, including when the morning send failed; signal shown once; hints hidden when off;
suggestions-only digest sends; injected HTML escaped; size limit.

## Acceptance (Rahul)
Dry run, open `out/digest.html` on phone and laptop. Take your shot is judged on sample data until his CV is updated.
