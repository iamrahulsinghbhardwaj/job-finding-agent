# Decision guide

How choices are made in this project. The product reviewer judges every plan, output and "Decisions made" list with it.
This file is public: no profile, CV, ranking or contact details.

## The test

Rahul reads this on his phone, in a hurry, twice a day. For every item ask: **what would he do next?** If the honest
answer is "scroll past", the item should not be there. The agent exists to get him applying, writing to founders and
interviewing. Work that does not help with one of those needs a good reason.

## Rules

**What to show**
1. Fewer, better items beat a full list. An empty section is left out, and that is fine.
2. Never show something ranked Low, already emailed, or already elsewhere in the same output.
3. Order by usefulness to him. Never by id, insertion order or alphabet, except as the last tie-break.
4. Unclear stays visible with a label ("Location unclear"). A clear mismatch is dropped. A job he never sees is a job
   he misses; one he can rule out at a glance costs a second.
5. Unknown is shown as unknown or left out. Never as 0, and never as a fact.
6. A heading, subject line or count never promises more than the list delivers.
7. Each section has one purpose. If two could show the same thing, decide which one owns it.
8. Anything he should act on has its link, place and date.

**What to trust**
9. The actual job list beats a flag that can be out of date.
10. Do not guess. No invented contacts, dates, sponsorship or skills. If the evidence is missing, say so.
11. Count what a rule keeps and drops in real data before using it. Dropping more than a quarter needs his yes.
12. Small numbers are shown as counts ("1 of 3"), not percentages or advice.
13. Passing tests does not prove that it is useful. Look at the real output.

**How to build**
14. Never send the same thing twice. When a change touches identity, dedupe or "already sent", prove it with a test.
15. A failure that lasts must reach him. A log line is not enough.
16. A preview never sends, and works on the live database before a new migration.
17. Prefer the simple, cheap and reversible option. No scope beyond the spec: put good ideas in TODO.
18. Fix the cause, not the symptom. Do not raise a limit to hide slowness.
19. A new decision must not contradict an earlier one. Search the HLD and this guide first. If it must, say so openly.
20. Anything under his name, any money, any deletion and any new access is his decision, not an agent's.

## Decided before

Use these as precedents: find the closest case first.

| Case | Decision | Why |
| --- | --- | --- |
| A size rule dropped 60% of the startups | Count first, then widen it | Tiny teams were the best targets (11) |
| Same title at one company, in London and in New York | Two jobs | Merging put the wrong salary on one (10) |
| Same job on the company's board and on YC | Keep the board's, fill its gaps from YC | Its link is the real one (8, 9) |
| "28 days ago" recalculated on each fetch | Set once, on first sight | The date drifted (10) |
| Bare "Remote", or a location nobody can parse | Show it, with a label | Rule 4 |
| Suggestions used up before he could see any | Switch them off until they are visible | Good companies were lost unseen (17) |
| News about a role that is ranked Low | Leave it out | Already judged a poor fit (2) |
| A role in the job list and in the news of one email | Job list only | One owner (7) |
| 37 companies became "news" on one day | At most 2 per email, after other news | They would bury the rest (1, 3) |
| Companies picked by lowest id | Order by suitable role, hiring, remote, fit | Rule 3 |
| "Hiring" flag set, but only internships open | Goes last | Rule 9 |
| "0 people" | Leave the size out | Rule 5 |
| "5 to reach out to" above plain news | "5 startups with news" | Rule 6 |
| A step failed and only the run log or summary said so | Once: run summary. Two runs in a row, or any failed backup: tell him in the email | He does not read logs (15) |
| Runs close to the time limit | Find the slow step | Rule 18 |
| 47 new companies, planned as 8 small batches | Prefer one PR with a limit in the code over many small batches | Rule 17 |
| Opening a link could mark a job as applied | Needs a tap | Mail scanners open links (10) |
| A scoring prompt tuned again and again to made-up cases | Stop after the agreed rounds | It was fitting the test, not the goal (13) |

## When rules disagree

Correct and safe first, then useful, then simple. If two options are close, take the one that is easier to undo.

## Keeping this guide useful

When Rahul overrules a decision, propose one line: a precedent if a rule already covers it, a new rule only if none
does. At most 25 rules. Merge or remove before adding more.
