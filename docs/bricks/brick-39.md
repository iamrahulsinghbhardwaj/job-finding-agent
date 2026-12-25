# Brick 39: applications and rounds

Needs: 30, 43 · Gate: plan · HLD: §9

## Goal
A permanent record of every application: when, where, each interview round, the result and what was learned.

## Data (next free migration)
- **application:** job_id (nullable, ON DELETE SET NULL), its own copy of company, title, location, url, description,
  salary and code; status; source (digest, own find, referral, cold email); cv_version; applied_on; next_action,
  next_action_on; notes; hidden_at; created_at, updated_at.
- **application_event:** every status change, old and new, when, and from where (reply, UI, email). Never updated.
- **application_round:** type (online_test, coding, system_design, behavioural, hiring_manager, other), on_date, result
  (waiting, passed, failed), notes, topics (list of short tags).
- **referral:** person name, asked_on, status (asked, referred, declined, no_answer). Name only: no phone, email or
  profile data.
- **job_decision:** job_id, decision (saved, applied, not_interested), decided_at, optional reason.
- **setting:** weekly_target, default 5.

Statuses: saved, applied, online_test, interview, offer, accepted, rejected, no_reply, withdrawn.

## Rules
1. **History cannot be lost.** A database trigger refuses DELETE and TRUNCATE on application, application_event,
   application_round and referral. Hiding sets hidden_at. No foreign key may cascade into these tables.
2. The copy of the job is taken when the application is created and is not changed by later crawls.
3. One application per job. Applying again to a closed one opens a new row linked to the old one.
4. Any status can follow any other: real life is messy. The event history keeps the truth. Dates may be in the past.
5. Reply commands, through Brick 30's parser: `applied J482`, `save J482`, `skip J482`, `test J482`,
   `interview J482`, `offer J482`, `rejected J482`. Optional date: `applied J482 2026-12-20`. All appear in the
   "Commands applied" block.
6. A job with a decision never appears again as new in the digest. This changes which jobs are emailed: test it well.
7. All writes go through one module, `db/applications.py`, used by the commands now and the UI later.
8. Import: `python -m jobagent.jobs.applications --import file.csv --dry-run` for applications made before this brick
   (company, role, date, link, status). Running it twice adds nothing.
9. Notes, topics, names and companies are private: never logged.

## Tests
Trigger refuses deletes; deleting a job or company keeps the application whole; copy unchanged after a re-crawl; events for
each change; each command, with and without a date; import twice; decided jobs not emailed; hidden and restored.

## Acceptance (Rahul)
Reply `applied J<code>` for a real job; the next digest confirms it. Import his own list.
