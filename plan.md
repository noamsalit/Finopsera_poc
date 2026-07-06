# Token attribution — first steps

Focused plan for phase 1. Each item: what to build now, and where it goes later.

## 1. Store proxy data in a DB
- **First step:** persist everything the proxy captures into MongoDB, keyed **by user → by session**, so each user's sessions (and their conversations + token usage) are retrievable. This is the foundation everything else reads from.
- **Future:** revisit schema/store once query patterns are clear (per-task and per-activity rollups may want a columnar/analytics store alongside Mongo); add reconciliation against the Anthropic Admin/Cost API so totals match the invoice.

## 2. Regex ticket-ID correlation
- **First step:** on every new addition to a session, run a regex for the ticket key and attribute that message's token cost to the matched task.
- **Open question (defer):** multiple ticket IDs in one session — either average cost across tickets or split the session at the point a new ticket ID appears. Decide in a later phase; for now, just flag/record multi-ticket sessions.
- **Future:** think about how to catch the ticket even when the user doesn't type it into the prompt (one option: derive it from the git branch/commit). Add confidence scoring so this becomes one weighted signal among several.

## 3. Prompt/conversation classification buckets
- **First step:** define the bucket list (e.g. research, development, debugging, administrations [read / send e-mails, schedule meetings, etc], operations [git operations, Ticketing system operations, etc], what else? + unclassified) and classify with an LLM. Include an `unclassified`/low-confidence bin from day one.
- **Open question (defer):** giving the classifier context from earlier prompts in the session is accurate but expensive — need a cheap approach (e.g. classify per-prompt with a short rolling summary rather than the full history).
- **Future:** replace the LLM with a smaller model (SLM) or a trained classic ML classifier; bootstrap its training set from the LLM's labels; add a free tool-use heuristic (Read/Grep-heavy = research, Edit/Bash-test = dev) as a baseline and a feature.

## 4. Ticket correlation (Jira / Notion)
- **First step:** pull the user's ticket data and use an LLM to correlate a session with standing tickets — as the fallback for when no ticket key appears in git/conversation.
- **Open question (defer):** make it cheaper — scope candidates to the user's in-progress/recently-updated tickets, and use embedding similarity to shortlist before any LLM call.
- **Future:** replace LLM adjudication with embedding-ranking + a light reranker; add timing priors (ticket moved to "In Progress" / worklog near session time).

## 5. Generated code → task correlation
- **First step (think only):** scope the approach — capture the session's git diff/commit at session end and plan to match it to the eventual commit/PR, which already carries the ticket key.
- **Future:** implement matching on patch-id or PR (not raw SHA, which rebase/squash rewrites); treat as a high-precision anchor covering only code-shipping sessions.

## 6. Tool-use fingerprint (LLM-free activity signal)
Complements point 3 — same target (activity bucket), no model call.
- **First step:** derive activity from the distribution of tools used in the session (visible in the captured traffic): Read/Grep/WebSearch-heavy with no edits ≈ research; Edit/Write/Bash-test loops ≈ development; repeated failing Bash + stack-trace reads ≈ debugging. Simple heuristics over the tool counts.
- **Open question (defer):** where the heuristic and the LLM classifier (point 3) disagree — decide whether to prefer one, combine them, or route to `unclassified`.
- **Future:** use it as the baseline the LLM classifier must beat (if it doesn't, the LLM isn't earning its cost), and as a feature feeding the eventual SLM/ML classifier.

## 7. Orchestrator
The component that will eventually tie items #2–#6 together: talk to the DB (fetch session turns, shape them into whatever each mechanism's workers need), call each mechanism's worker in turn, and push every worker's findings back to its owning table/column. Workers themselves stay lean, pure functions with no DB access; all fetch/filter/push and cross-worker coordination will live here.
- **Status: deferred.** Item #2's worker (`find_ticket_ids`) is being built standalone first, same as the loader's `parse.py` was built and tested before `load.py` existed — see `llm-traffic-lab/attribution/docs/specs/02-ticket-correlation.md`. The orchestrator itself (DB fetch/filter/push, history-replay de-dup, table-ownership wiring) is a later step, designed once there's more than one worker to coordinate.

---

**Cross-cutting note:** keep each mechanism's output as a *confidence-scored vote* rather than a hard label, so they can be combined later. Before trusting any of them, assemble a small ground-truth set from the cases where branch + commit + ticket all agree, and grade the cheaper signals against it.