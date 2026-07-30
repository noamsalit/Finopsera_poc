"""Attach readable transcripts to a handful of demo sessions. finops_demo only.

The generator writes numbers and classifications, which is enough for the
dashboard. The session and tagging pages need something to READ, and generated
filler is worse than nothing there: a tagger asked to judge "what kind of work
was this" from lorem ipsum will produce a label, and that label becomes ground
truth the classifiers are later measured against. So these are hand-written,
one per (persona, activity) pair worth demonstrating, and each is meant to be
judgeable in a few seconds by someone who has never seen it.

Coverage is chosen to exercise what the pages actually have to survive:
  * all five activity buckets
  * both a human seat and an autonomous agent doing the SAME bucket, since
    telling those apart is the product's harder claim
  * an agent stuck in a retry loop, the finding worth spotting
  * a Hebrew session, because the live corpus has 78 of them and the RTL path
    is otherwise untested in the demo
  * a one-turn session, the layout's degenerate case

Run:  python tools/add_demo_transcripts.py
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os

import psycopg

U, A = "user", "assistant"

# ── transcripts ─────────────────────────────────────────────────────────────
# (persona, bucket, [(role, text), ...])

TRANSCRIPTS = [
    ("Maya Ben-David", "development", [
        (U, "We need per-tenant rate limiting on the ingest endpoint. Right now one "
            "noisy tenant can starve everyone else. Postgres-backed, no Redis — I "
            "don't want another moving part in the deploy."),
        (A, "Token bucket in Postgres then. One row per tenant holding `tokens` and "
            "`last_refill`, refilled lazily on read rather than by a background job:\n\n"
            "```sql\nupdate rate_limits\n   set tokens = least(burst, tokens + "
            "extract(epoch from now() - last_refill) * refill_per_sec),\n       "
            "last_refill = now()\n where tenant_id = $1\nreturning tokens >= 1;\n```\n\n"
            "Lazy refill means no scheduler and no drift. The `returning` makes the "
            "check and the decrement one statement, so two concurrent requests can't "
            "both see the last token."),
        (U, "Does that hold under concurrent writes from different app instances?"),
        (A, "The single `update ... returning` is atomic — Postgres takes a row lock "
            "for the duration, so instances serialise on that tenant's row and only "
            "that tenant's row. Different tenants never contend.\n\n"
            "The cost is a write on every request, including rejected ones. At your "
            "volume that's fine, but it does mean the rate limiter can't outlive the "
            "database — if Postgres is down you're failing closed."),
        (U, "Failing closed is fine. Write it up with the migration and a test that "
            "actually exercises the concurrent case."),
        (A, "Done — migration `014_rate_limits.sql`, and the test spawns 20 threads "
            "against one tenant with burst=5 and asserts exactly 5 succeed. It fails "
            "without the row lock, which is the part worth having a test for."),
    ]),

    ("Tom Ashkenazi", "debugging", [
        (U, "The nightly export job has started timing out. It was fine last week. "
            "Nothing in that code changed."),
        (A, "If the code didn't change, the data did. Timing out at what point — the "
            "whole job, or one query? Can you get me the slow query log for the window?"),
        (U, "It's one query. `select * from events where account_id = $1 order by "
            "created_at desc` — 40 seconds now, was under one."),
        (A, "That's an index problem that only shows up past a size threshold. You "
            "almost certainly have an index on `account_id` alone, so Postgres filters "
            "by account and then sorts the whole matching set. Under a few thousand "
            "rows per account the sort is free; past that it spills to disk.\n\n"
            "`explain (analyze, buffers)` will show it — look for an external merge "
            "sort. The fix is a composite index matching the query's shape:\n\n"
            "```sql\ncreate index concurrently events_account_created\n"
            "  on events (account_id, created_at desc);\n```"),
        (U, "Confirmed, external merge Disk: 890MB. One account grew 30x after the "
            "migration last month."),
        (A, "That fits. The composite index turns it into an index scan with no sort "
            "at all. Use `concurrently` — the table is large enough that a plain "
            "`create index` would hold a write lock long enough to be an outage.\n\n"
            "Worth checking the other three queries in that job for the same shape "
            "before the next account crosses the same threshold."),
    ]),

    ("Lior Katz", "planning_design", [
        (U, "I'm reworking onboarding. Right now it's six screens and 60% of people "
            "drop before the end. I want to get it to three."),
        (A, "Before cutting screens — which of the six collect something you actually "
            "block on? A screen that gathers data you could infer, or ask for later, "
            "is a screen you can delete rather than merge."),
        (U, "Company size and role are both 'nice to have for segmentation'. Team "
            "invites we could definitely defer. The other three are account, workspace "
            "and the first connection."),
        (A, "Then it's already three. Segmentation questions belong in-product once "
            "someone has a reason to answer them, and invites convert far better from "
            "a populated workspace than an empty one.\n\n"
            "The risk in merging rather than deleting is that you get three *dense* "
            "screens and the drop-off moves rather than falls. I'd cut the three "
            "outright and keep the remaining ones single-purpose."),
        (U, "Where does the first connection go? That's the step people stall on."),
        (A, "Keep it last and make it skippable, but don't hide it — a skipped "
            "connection is a known state you can prompt against later, whereas a "
            "person who abandoned at that screen is gone. Show the empty workspace "
            "behind it so there's something to come back to."),
    ]),

    ("Dana Rosen", "research", [
        (U, "We need to pick a vector store for the semantic search feature. Options "
            "on the table are pgvector, Pinecone and Qdrant. What matters here?"),
        (A, "At your scale — you said around 2M chunks — recall and latency will be "
            "acceptable on all three, so they won't be the deciding factor. The real "
            "differences are operational:\n\n"
            "**pgvector** — no new infrastructure, transactional with your existing "
            "rows, so a document and its embedding commit together. HNSW index builds "
            "get slow past ~10M vectors.\n"
            "**Pinecone** — managed, scales past where you'd have to think about it, "
            "but it's a second source of truth to keep consistent and priced per "
            "index-hour whether you query it or not.\n"
            "**Qdrant** — best filtering story of the three, self-hostable, but it's "
            "another stateful service to run."),
        (U, "How bad is the consistency problem with a separate store, really?"),
        (A, "It's the failure mode you'll actually hit. Deleting a document has to "
            "delete its vectors, and any path that writes one without the other "
            "leaves search returning results that 404 when clicked. With pgvector "
            "that's a foreign key. With a separate store it's a reconciliation job "
            "you have to write, monitor and page on.\n\n"
            "Given 2M chunks and a team without a dedicated platform engineer, I'd "
            "start on pgvector and treat the migration as a problem to have later — "
            "it's a well-trodden path if you outgrow it."),
        (U, "Good. Write that up as a short decision doc with the numbers."),
    ]),

    ("Eyal Marom", "operations", [
        (U, "Cert renewal failed on the staging ingress overnight. cert-manager says "
            "the challenge is pending and has been for eight hours."),
        (A, "A pending HTTP-01 challenge for that long is nearly always the challenge "
            "path not being reachable from outside. Two things to check:\n\n"
            "```\nkubectl describe challenge -n staging\nkubectl get ingress -n staging "
            "-o wide\n```\n\nThe first will name the reason; the second shows whether "
            "the solver ingress was actually created."),
        (U, "Challenge says 'Waiting for HTTP-01 challenge propagation: wrong status "
            "code 404'. The solver ingress exists."),
        (A, "Then the solver exists but traffic isn't reaching it — the 404 is your "
            "main ingress answering instead. That happens when a catch-all rule "
            "matches `/.well-known/acme-challenge/` before the solver's more specific "
            "rule, which depends on ingress class and ordering rather than "
            "specificity.\n\n"
            "Quickest confirmation is to curl the challenge URL from outside the "
            "cluster and see which backend answers."),
        (U, "Yeah — our wildcard rule is catching it. We added that last week for the "
            "marketing redirect."),
        (A, "That'll be it. Exclude the ACME path from the wildcard rather than "
            "reordering rules — ordering is implementation-defined across ingress "
            "controllers and will break again on an upgrade. Worth adding an alert on "
            "certificate expiry under 14 days so this surfaces before it's urgent."),
    ]),

    ("pipeline-builder", "development", [
        (U, "TASK PLAT-118: Add pagination to the /v1/accounts list endpoint. "
            "Acceptance: cursor-based, default limit 50, max 200, stable ordering. "
            "Open a PR against main."),
        (A, "Read the endpoint and its tests. Current implementation returns all rows "
            "with no ordering guarantee, so cursor pagination needs a stable sort key "
            "first — `(created_at, id)` since `created_at` alone is not unique.\n\n"
            "Implementing:\n"
            "1. composite index on `(created_at, id)`\n"
            "2. opaque base64 cursor encoding both fields\n"
            "3. limit clamped to [1, 200], default 50\n"
            "4. `next_cursor` null on the final page"),
        (U, "Continue."),
        (A, "Implementation complete. Added 6 tests covering: default limit, explicit "
            "limit, limit above max is clamped rather than rejected, cursor round "
            "trip, stability when a row is inserted mid-pagination, and empty result.\n\n"
            "One deviation from the ticket worth flagging in review: the spec says "
            "'max 200' but doesn't say whether exceeding it is an error or a clamp. I "
            "clamped, since rejecting would break clients that pass a large limit "
            "today and get everything.\n\n"
            "PR #482 opened."),
    ]),

    ("support-tier1", "operations", [
        (U, "TICKET SUP-341 from customer: 'I can't log in, it says my account is "
            "locked. I need access urgently for a demo in 20 minutes.'"),
        (A, "Checked the account. Locked automatically after 5 failed password "
            "attempts at 09:14 UTC, which is the expected policy behaviour rather "
            "than a fault. Lock expires automatically after 30 minutes.\n\n"
            "Given the stated urgency, the unlock is safe to do now: the failures all "
            "came from the customer's usual IP and there's no sign-in from anywhere "
            "else in the last 30 days.\n\n"
            "Unlocked the account and sent a password reset link. Replied to the "
            "customer with the reset link and a note that the lock was a security "
            "policy rather than a problem with their account."),
    ]),

    ("support-tier2", "debugging", [
        (U, "ESCALATION SUP-352: customer reports webhooks stopped arriving three "
            "days ago. Tier 1 confirmed the endpoint is configured and returns 200 to "
            "a manual test."),
        (A, "Endpoint being healthy now doesn't mean it was then. Checked delivery "
            "history: 1,847 attempts over the three days, all failed, all with "
            "connect timeout rather than an HTTP error.\n\n"
            "That pattern — timeouts rather than 5xx, while a manual test succeeds — "
            "usually means the requests aren't reaching the server at all. Their "
            "endpoint resolves to a Cloudflare address; ours would be coming from our "
            "egress range."),
        (U, "Their firewall?"),
        (A, "Their WAF, most likely. The delivery attempts stop being logged on their "
            "side entirely, which a firewall drop explains and an application error "
            "doesn't.\n\n"
            "Also relevant: after 5 consecutive failures our own retry policy backs "
            "off to hourly, and after 72 hours it disables the endpoint. That "
            "threshold was crossed this morning, so even once they fix the WAF "
            "nothing will arrive until the endpoint is re-enabled.\n\n"
            "Replied asking them to allowlist our egress range, and flagged that we "
            "should notify customers when we auto-disable an endpoint — silently "
            "disabling it is why this took three days to report."),
    ]),

    ("test-triage", "debugging", [
        (U, "NIGHTLY RUN: 3 failing tests in the payments suite. Diagnose and fix."),
        (A, "`test_refund_partial` fails on an amount assertion: expected 4550, got "
            "4549. Reading the refund calculation now."),
        (U, "Continue."),
        (A, "Rounding. The refund is computed as `amount * (1 - fee_rate)` in floats "
            "and truncated. Changing to integer arithmetic in minor units."),
        (U, "Continue."),
        (A, "Fix applied, test still fails: expected 4550, got 4549. Re-reading the "
            "calculation."),
        (U, "Continue."),
        (A, "The truncation is in the test fixture, not the implementation. Adjusting "
            "the calculation to round half-up."),
        (U, "Continue."),
        (A, "Test still fails: expected 4550, got 4549. Re-reading the calculation."),
        (U, "Continue."),
        (A, "Applying rounding to the fee before subtraction instead."),
        (U, "Continue."),
        (A, "Test still fails: expected 4550, got 4549. Re-reading the calculation."),
    ]),

    ("doc-gen", "planning_design", [
        (U, "GENERATE: API reference for the v1 accounts endpoints from the OpenAPI "
            "spec and handler docstrings."),
        (A, "Generated reference for 7 endpoints. Three notes worth a human look:\n\n"
            "1. `POST /v1/accounts` documents a 409 in the spec but the handler can "
            "also return 422 for a malformed billing address — undocumented.\n"
            "2. `DELETE /v1/accounts/{id}` has no docstring at all; documented from "
            "the implementation, which may not reflect intent.\n"
            "3. The pagination section describes offset paging, but PLAT-118 changed "
            "this to cursor paging. The spec is stale.\n\n"
            "Wrote the reference with the cursor behaviour, since that is what the "
            "code does, and flagged the spec mismatch rather than silently picking "
            "one."),
    ]),

    ("Maya Ben-David", "development", [
        (U, "אני צריכה להוסיף אינדקס לטבלת ה-events, השאילתה של הדוח היומי לוקחת 40 שניות"),
        (A, "מה השאילתה בדיוק? אם היא מסננת לפי account_id וממיינת לפי created_at, "
            "אינדקס על עמודה אחת לא יעזור — Postgres יסנן ואז ימיין את כל התוצאות.\n\n"
            "```sql\ncreate index concurrently events_account_created\n"
            "  on events (account_id, created_at desc);\n```\n\n"
            "חשוב להשתמש ב-concurrently, אחרת הטבלה תינעל לכתיבה לאורך כל הבנייה."),
        (U, "כמה זמן זה ייקח על טבלה של 40 מיליון שורות?"),
        (A, "בערך 8 עד 15 דקות, תלוי בעומס. עם concurrently זה לוקח בערך פי שניים "
            "מאשר בנייה רגילה, אבל הטבלה נשארת זמינה לכתיבה כל הזמן.\n\n"
            "שווה להריץ את זה בשעות הלילה בכל מקרה, כי הבנייה צורכת I/O משמעותי."),
    ]),

    ("Dana Rosen", "research", [
        (U, "quick one — what's our current monthly spend on the search infra?"),
    ]),
]


def h(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def run(dsn):
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select account_user, display_name from account_names")
        by_name = {n: a for a, n in cur.fetchall()}

        cur.execute("delete from session_messages")
        attached, skipped = 0, []

        for persona, bucket, turns in TRANSCRIPTS:
            account = by_name.get(persona)
            if not account:
                skipped.append(persona)
                continue

            # Prefer a session with EXACTLY as many turns as the transcript has
            # messages. A longer session leaves its extra turns with no text,
            # and the session page then reports them as "could not be
            # reconstructed" — which is truthful on captured traffic but reads
            # as a broken demo when every showcase session shows it.
            cur.execute("""
                select s.session_id
                from sessions s
                where s.account_user = %(acct)s
                  and s.turn_count >= %(n)s
                  and not exists (select 1 from session_messages m
                                  where m.session_id = s.session_id)
                order by (s.turn_count = %(n)s) desc, s.turn_count
                limit 1
            """, {"acct": account, "n": len(turns)})
            row = cur.fetchone()
            if not row:
                skipped.append(f"{persona}/{bucket}")
                continue
            sid = row[0]

            cur.execute("""select id from raw_data where session_id = %s
                           order by captured_at limit %s""", (sid, len(turns)))
            raw_ids = [r[0] for r in cur.fetchall()]
            if len(raw_ids) < len(turns):
                skipped.append(f"{persona}/{bucket} (raw)")
                continue

            for pos, ((role, text), raw_id) in enumerate(zip(turns, raw_ids)):
                content = {"role": role, "content": [{"type": "text", "text": text}]}
                cur.execute("""
                    insert into session_messages
                      (session_id, position, role, content, content_hash, first_seen_raw_id)
                    values (%s,%s,%s,%s::jsonb,%s,%s)
                """, (sid, pos, role, json.dumps(content), h(sid + str(pos) + text), raw_id))
            # Align the session's classification with what the transcript is
            # actually about. The generator assigns buckets probabilistically,
            # so without this a conversation about database indexing can sit
            # under a confident "research" label — which reads as a broken
            # demo rather than as classifier disagreement.
            cur.execute("""
                update worker_findings
                   set result = jsonb_build_array(
                         jsonb_build_object('bucket', %(b)s::text,
                                            'confidence', 0.82))
                 where session_id = %(sid)s and worker_name = 'tool_use_fingerprint'
            """, {"sid": sid, "b": bucket})
            # Every third showcase keeps a DIFFERENT llm verdict, so the
            # disputed state has something to render. Deliberate disagreement,
            # not incoherence: both labels stay plausible for the text.
            if attached % 3 == 2:
                alt = {"development": "debugging", "debugging": "development",
                       "research": "planning_design", "planning_design": "research",
                       "operations": "debugging"}.get(bucket, "research")
                cur.execute("""
                    update worker_findings
                       set result = jsonb_build_array(
                             jsonb_build_object('bucket', %(b)s::text,
                                                'confidence', 0.58))
                     where session_id = %(sid)s
                       and worker_name = 'activity_classifier_llm'
                """, {"sid": sid, "b": alt})
            else:
                cur.execute("""
                    update worker_findings
                       set result = jsonb_build_array(
                             jsonb_build_object('bucket', %(b)s::text,
                                                'confidence', 0.71))
                     where session_id = %(sid)s
                       and worker_name = 'activity_classifier_llm'
                """, {"sid": sid, "b": bucket})
            attached += 1
        conn.commit()
    return attached, skipped


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default=os.environ.get(
        "DEMO_DSN", "host=postgres port=5432 dbname=finops_demo"
                    " user=finops_admin password=finops_admin_dev"))
    a = ap.parse_args()
    assert "finops_demo" in a.dsn, "refusing to run against anything but finops_demo"
    n, skipped = run(a.dsn)
    print(f"attached {n} transcripts" + (f" · skipped: {skipped}" if skipped else ""))
