# Brick specs

One file per brick. Numbers never change; only the build order does. In Claude Code: `/brick 29` builds it and leaves
it staged; `/brick 29 plan` stops after the reviewed plan. Rahul commits, pushes, opens the PR and merges.

Each spec has: Needs, Gate (`none`, or `plan` = wait for Rahul's yes before building), Goal, Rules, Tests, Acceptance.

## Build order

| Step | Brick | What |
| --- | --- | --- |
| 1 | 29 | Digest: Take your shot, Hot signals, job codes |
| 2 | 30 | Reply commands |
| 3 | 43 | Backups and storage warning |
| 4 | 39 | Applications and rounds in the database |
| 5 | 33 | Google jobs |
| 6 | 40 | Tracker UI, first version |
| 7 | - | Rahul updates his CV, runs `--score-all`, turns suggestions on |
| 8 | 31 | Research agent |
| 9 | 32 | Cold-email drafts + outreach tracker. **Phase 2 gate: first cold email sent** |
| 10 | 41 | Follow-ups, Outreach and Results screens |
| 11 | 34 | Meta by job-alert email |
| 12 | 35 | Uber and Apple jobs |
| 13 | 36 | Source health checks |
| 14 | 37 | Workday adapter |
| 15 | 38 | Self-repair agent. **Phase 3 gate: one broken source repaired automatically** |
| 16 | 42 | Status suggestions from forwarded emails (optional) |

Phase 2: 29-32. Phase 3: 33-38. Phase 4 (tracker): 39-43.
