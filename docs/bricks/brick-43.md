# Brick 43: backups and storage warning

Needs: none · Gate: plan · HLD: §10, §12

## Goal
No bug, bad migration or lost Neon account can take the history with it. Neon's free undo reaches back about 6 hours.

## Rules
1. **Nightly:** once a day, after the evening timer run, `pg_dump` (custom format, client version at least the server's) to
   a private Azure Blob container. Its own job, so a backup failure never stops the digest.
2. **Before a migration:** if `alembic` has something to apply in the run workflow, back up first. If that backup fails,
   the migration and the run stop.
3. The credential can only ADD files: not read, overwrite, delete or list. Prefer OpenID Connect with a narrow role; else a
   create-only SAS with its expiry in TODO and a warning 14 days before.
4. Keep 30 daily copies, by an Azure lifecycle rule on `daily/`. The first of each month also goes to `monthly/`, kept
   forever.
5. **Proof it works:** once a week restore the newest dump into a temporary Postgres on the runner and compare the row
   counts per table with those saved beside it. That step uses a separate read-only credential.
6. **A failure is loud:** its own healthchecks.io check, pinged only after the upload is confirmed and its size is over a
   minimum, plus a digest warning if the newest good backup is over 48 hours old.
7. **Storage:** the run summary shows the database size; the digest warns at 70% of the plan's limit (setting, default
   1 GB) and again at 85%.
8. **Trimming:** descriptions of jobs closed for over 12 months with no decision, application or evaluation label are
   emptied. The job row stays. Dry run first; print the count.
9. Public logs: sizes and counts only, no names of tables' contents, no connection string, no blob URL with a query. Dumps
   are never uploaded as GitHub artifacts.
10. README: how to restore in under 10 steps, written for a stressed person.

## Rahul does
Creates the container and access rule, adds the secrets and the healthchecks.io check. The plan gives exact steps.

## Tests
Backup before migration and stop on failure; size check; monthly copy; warning at 48 hours, 70% and 85%; trimming never
touches a decided or applied job; logs clean.

## Acceptance (Rahul)
Follow the README and restore last night's backup into a new Neon branch. Count the jobs. Then delete the branch.
