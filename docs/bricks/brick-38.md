# Brick 38: self-repair agent

Needs: 31, 36 · Gate: plan · HLD: §6 (source discovery and self-heal)

## Goal
When a source breaks because the site moved its data, find the new feed and propose or apply the repair.

First check the last 60 days of Brick 36 warnings. Fewer than 3 breakages a repair could have fixed: tell Rahul and
recommend postponing.

## Rules
1. Reuse `agents/loop.py`. Max 15 steps, token budget, capped tool outputs, tools read-only, no logins.
2. Triggered by a Brick 36 warning, at most one source per run and one attempt a week per source. Never for a 403 or
   challenge: a block is an answer, not a breakage.
3. The agent only proposes a config for an EXISTING platform adapter. It never writes or runs code.
4. `validate_feed`, plain code and not the model, decides: the feed parses, belongs to the same company, has at least
   half the usual jobs, and 5 sampled known jobs match by id or by title and location.
5. A database source that passes goes live, and the digest says so with the old and new host. The old config is kept, and
   the next failed health check restores it. A `companies.yaml` source is only proposed to Rahul.
6. Never re-email known jobs after a repair: same company, title and location keep their identity.

## Tests
Fake model and tools: steps, budget, wrong company rejected, too few jobs rejected, rollback, blocked source skipped, no
job emailed twice after a repair, injected page text ignored.

## Acceptance (Rahul)
Break a test source's config on purpose and watch it get repaired. That is the Phase 3 gate.
