# Brick 40: tracker UI, first version

Needs: 39 · Gate: plan · Design: docs/design/tracker-sample.html (a sample with invented data; match its layout, wording
and colours, not its code)

## Goal
One private web page to see new jobs, apply, and follow every application on laptop and phone.

## Stack (Rahul's yes to the plan approves these additions; update CLAUDE.md's stack in its own commit)
- FastAPI + uvicorn + python-multipart, in an optional dependency group so the twice-daily job does not install them.
- Jinja2 (already used) for pages, HTMX for small updates without a reload, plain CSS. HTMX is one pinned file in the
  repo: no CDN, no npm, no build step, no React.
- The same SQLAlchemy models and `db/applications.py`. Code in `src/jobagent/web/`.
- Hosting: Azure App Service on Linux, Free F1, deployed as code from GitHub Actions with OpenID Connect (no stored Azure
  password, no Docker). Limits: 60 CPU minutes a day, sleeps when idle, no SLA.
- Sign-in: App Service built-in authentication with Microsoft Entra.

**First step, before any screen:** deploy a page that says "signed in", and prove that F1 on Linux runs this Python
version, that built-in sign-in works on it, and that the first load after idling is bearable. If one fails, stop with the
options and their price (Basic B1 is about $13 a month; Container Apps has a free monthly grant but needs a container).

## Security
1. Unauthenticated requests get nothing but the sign-in. The app also checks the signed-in user's object id against ONE
   allowed id from settings and refuses everyone else, itself, even if the platform setting is wrong.
2. If the identity header is missing, refuse. Local development uses an explicit flag that cannot be on in Azure.
3. Every change is a POST with a CSRF token. Opening a link never changes data: email scanners open links.
4. Strict content-security policy, no third-party requests. All stored text escaped. Outgoing links only http(s), with
   noopener and noreferrer.
5. DATABASE_URL is an App Service setting, never in the repo or logs. Logs: route names and counts only.

## Screens
- **Header:** "This week: 2 of 5 applied" (Monday to Sunday, IST; target editable).
- **New jobs:** opens first.
  - On top, **Today**, at most 5: rounds today or tomorrow, offer replies due within 7 days, applied 10+ days ago with no
    reply, "did you finish applying?" questions. Nothing due: one line saying so.
  - Then jobs from the digests, grouped by email, High before Medium: company, role, location, match, reason, pay, visa
    label. Actions: Apply, Save for later, Already applied, Not interested (with Undo).
  - After 30 days without a decision a job leaves this list; search still finds it.
- **Apply** opens the company's page in a new tab, then asks "Did you finish applying?": Yes, applied / Not yet. The open
  question is stored, so it is still there next time. The app never submits an application.
- **Referral step** on Tier 1 jobs, before Apply: "Do you know anyone here?" Ask first (name, date; the job is saved and
  Today reminds him after 4 days) or Apply now. Never blocks applying.
- **Board:** Saved, Applied, Online test, Interview, Offer; next step on each card.
- **History:** every application, search by company or role, filter by month, year and status, paged.
- **One application:** status, rounds (add, edit), topics per round with suggestions from earlier tags, notes, referral,
  CV version, saved description, full event history, hide and restore.
- **Prepare:** topics from failed or shaky rounds, most frequent first, each with the notes behind it. A reminder on the
  notes field: write topics, not exact interview questions.
- **Add a job** he found himself: link, company, role; the rest optional. The app does not fetch the link.

Results and Outreach come in Brick 41. No charts, salary comparison or calendar sync here.

## Also
- The digest gains "Mark as applied" beside Apply. It opens that job in the UI for one tap.
- Everything works at 360 px wide, by keyboard, and with visible focus. Text contrast 4.5:1.
- Dates in IST. The app must work while a crawl is writing.

## Tests
Wrong user, missing header, forged header without the platform, GET changes nothing, CSRF, escaped notes, a
`javascript:` link refused; each action and its Undo; Today rules; week boundary in IST; History filters; two tabs
changing the same application; an empty database.

## Acceptance (Rahul)
Sign in on his phone and laptop; a second Microsoft account is refused. Apply to one real job from start to finish.
Find an application by month. Then use it for two weeks before asking for more.
