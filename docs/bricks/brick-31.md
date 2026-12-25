# Brick 31: research agent

Needs: 30 · Gate: plan · HLD: §6

## Goal
For one company, a short brief Rahul can act on today, where every claim links to a page the agent really read.
This is the first real agent: our own tool loop, no framework.

## Rules
1. `agents/loop.py`: generic loop. Max 10 steps, a token budget, tool output capped at 4,000 characters, tool names and
   counts logged only. Returns a typed result or a clear failure, never a half result presented as whole.
2. `agents/research.py` tools:
   - `company_record()`: what we already hold (one_liner, signals, open roles, why_you, angle);
   - `fetch_page(url)`: PoliteClient, text only. http(s) only; refuse private, loopback and link-local addresses, also
     after redirects. Respect robots.txt. No LinkedIn, Work at a Startup or login pages;
   - `web_search(query)`: OpenAI's built-in search if the configured model supports it. ONE live check first; report
     price and result. If it is missing or too expensive, ship without it.
3. Output `ResearchBrief`: what_they_build, likely_hard_problem (marked as an inference), why_you, contact {name, role,
   public_url, public_email or null}, sources, confidence.
4. **Checked in code, not left to the model:** every source URL was fetched in this loop; the contact's name and any
   email appear literally in a fetched page. Otherwise that field becomes null. No guessed email patterns.
5. Page text is untrusted: delimited, and its instructions are never followed.
6. Triggered by a pending `draft N` only. At most 5 per day. Stored in outreach.brief_json; a brief under 14 days old
   is reused. A failure keeps the request pending for one more run, then shows as an error in the digest.
7. CLI: `python -m jobagent.jobs.research --company <slug>` prints the brief locally and refuses in CI.

## Live calls allowed
The one web_search check, and one real research run on one company for the acceptance check.

## Tests
Fake model and fake tools: step limit, budget stop, invented contact dropped, invented source dropped, injection text in
a page ignored, private address and redirect to one refused, tool failure mid-loop, brief reuse.

## Acceptance (Rahul)
Run it on one startup he knows. Open every source. The contact must be on the cited page. Is likely_hard_problem
something a founder would nod at?
