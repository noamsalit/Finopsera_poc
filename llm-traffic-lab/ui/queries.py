"""Hardcoded dashboard queries. POC: no query builder, no abstraction --
each function is one fixed SQL string.

THE ONE RULE THAT MATTERS HERE: every token query joins raw_data and filters
`split_part(path,'?',1) = '/v1/messages'`. token_counters contains 144 rows
from /v1/messages/count_tokens and claude.ai web-app calls that are NOT real
turns. They carry zero tokens (so sums are unaffected) but they DO inflate
count(*). Dropping the filter silently overcounts turns by 144.
"""

# Every query below builds on this. Kept as one string rather than a helper so
# each query stays readable as plain SQL.
REAL_TURNS = """
    from token_counters tc
    join raw_data r on r.id = tc.raw_id
    where split_part(r.path, '?', 1) = '/v1/messages'
"""


# Hardcoded USD pricing per million tokens, Claude models only (the only
# provider this lab captures). POC: a literal table, not a pricing service.
#
# Cache multipliers are properties of the API, not per-model:
#   cache READ    = 0.10x the model's input rate
#   cache WRITE   = 1.25x the model's input rate (5-minute TTL, what Claude
#                   Code uses; the 1-hour TTL would be 2.00x)
#
# Sonnet 5 is on introductory pricing ($2/$10) through 2026-08-31; the $3/$15
# list rate is what it reverts to. We bill the intro rate because that is what
# is actually being charged today.
PRICING = {
    "claude-sonnet-5":           {"in": 2.00, "out": 10.00},   # intro thru 2026-08-31
    "claude-opus-5":             {"in": 5.00, "out": 25.00},
    "claude-opus-4-8":           {"in": 5.00, "out": 25.00},
    "claude-haiku-4-5-20251001": {"in": 1.00, "out":  5.00},
}
CACHE_READ_MULTIPLIER = 0.10
CACHE_WRITE_MULTIPLIER = 1.25

# Real people behind the org UUIDs. Single-user lab -> a literal map is the
# honest implementation; a users table would be pretending at generality.
USER_NAMES = {
    "b400991c-7da4-4e9e-aa4f-ba3f8468c21d": "Noam",
    "f440c1c8-daf1-4210-a7eb-64c905562f33": "Rafi",
    "c0ac89fc-2c88-4df2-96c3-86d89e210444": "Dan",
}


def display_user(account_user):
    if not account_user:
        return "-"
    return USER_NAMES.get(account_user, account_user[:8] + "...")


def _cost_sql(prefix="tc."):
    """SQL expression computing USD cost. Built from PRICING so the table above
    stays the single source of truth -- no rates duplicated in a query."""
    cases = []
    for model, r in PRICING.items():
        cases.append(
            f"when {prefix}model = '{model}' then "
            f"({prefix}input_tokens * {r['in']}"
            f" + {prefix}output_tokens * {r['out']}"
            f" + {prefix}cache_read_tokens * {r['in'] * CACHE_READ_MULTIPLIER}"
            f" + {prefix}cache_creation_tokens * {r['in'] * CACHE_WRITE_MULTIPLIER}) / 1000000.0"
        )
    # Unknown model -> 0, not a guess. An unpriced model shows as $0 rather
    # than silently inheriting some other model's rate.
    return "sum(case " + " ".join(cases) + " else 0 end)"


BUCKETS = ["research", "development", "debugging", "planning_design",
           "operations", "administration", "unclassified"]


def _user_clause(user):
    return "" if not user else " and tc.session_id in (select session_id from sessions where account_user = %(user)s)"


def totals(cur, user=None):
    cur.execute(f"""
        select coalesce(sum(tc.input_tokens + tc.output_tokens), 0) as billable,
               coalesce({_cost_sql()}, 0) as cost_usd,
               coalesce(sum(tc.cache_read_tokens), 0) as cache_read,
               coalesce(sum(tc.cache_creation_tokens), 0) as cache_creation,
               count(*) as turns,
               count(distinct tc.session_id) as sessions
        {REAL_TURNS} {_user_clause(user)}
    """, {"user": user})
    b, cost, cr, cc, turns, sessions = cur.fetchone()
    total = b + cr + cc
    return {
        "billable": b, "cost_usd": float(cost or 0),
        "cache_read": cr, "cache_creation": cc,
        "total": total, "turns": turns, "sessions": sessions,
        # The headline insight: cache-read dwarfs billable ~188:1.
        "cache_ratio": round(cr / b, 1) if b else 0,
        "cache_pct": round(100.0 * cr / total, 1) if total else 0,
    }


def top_model(cur, user=None):
    cur.execute(f"""
        select tc.model, count(*) c
        {REAL_TURNS} and tc.model is not null {_user_clause(user)}
        group by 1 order by 2 desc limit 1
    """, {"user": user})
    row = cur.fetchone()
    return row[0] if row else "-"


def tokens_over_time(cur, user=None):
    """One line per model, by day. Billable only -- cache_read is ~200x larger
    and would flatten every other series into the axis. It gets its own tile;
    a second y-axis is never the answer."""
    cur.execute(f"""
        select tc.ts::date as d, tc.model,
               sum(tc.input_tokens + tc.output_tokens) as tokens
        {REAL_TURNS} and tc.model is not null and tc.ts is not null {_user_clause(user)}
        group by 1, 2 order by 1
    """, {"user": user})
    rows = cur.fetchall()
    days = sorted({str(r[0]) for r in rows})
    models = sorted({r[1] for r in rows})
    by = {(str(d), m): t for d, m, t in rows}
    return {
        "days": days,
        "series": [{"name": m, "data": [by.get((d, m), 0) for d in days]} for m in models],
    }


def users(cur):
    cur.execute("""
        select s.account_user,
               count(distinct s.session_id) sessions,
               coalesce(sum(tc.input_tokens + tc.output_tokens), 0) billable
        from sessions s
        left join token_counters tc on tc.session_id = s.session_id
        left join raw_data r on r.id = tc.raw_id
        where s.account_user is not null
          and (r.id is null or split_part(r.path, '?', 1) = '/v1/messages')
        group by 1 order by 3 desc
    """)
    return [{"id": u, "name": display_user(u), "sessions": s, "billable": b}
            for u, s, b in cur.fetchall()]


def sessions_list(cur, user=None, limit=200):
    cur.execute(f"""
        select s.session_id, s.account_user, s.started_at, s.turn_count,
               coalesce(sum(tc.input_tokens + tc.output_tokens), 0) billable,
               coalesce(sum(tc.cache_read_tokens), 0) cache_read,
               (select string_agg(distinct st.activity_bucket, ', ')
                  from session_tags st where st.session_id = s.session_id) as tagged
        from sessions s
        left join token_counters tc on tc.session_id = s.session_id
        left join raw_data r on r.id = tc.raw_id
                            and split_part(r.path, '?', 1) = '/v1/messages'
        -- ::text cast required: psycopg3's extended query protocol cannot
        -- infer a bare parameter's type in `$1 is null`, and raises
        -- AmbiguousParameter. Same class of bug as the jsonb_build_object
        -- cast documented in the orchestrator design.
        where (%(user)s::text is null or s.account_user = %(user)s::text)
        group by 1,2,3,4 order by s.started_at desc nulls last limit {int(limit)}
    """, {"user": user})
    rows = [dict(zip(["session_id", "user", "started", "turns", "billable",
                      "cache_read", "tagged"], r)) for r in cur.fetchall()]
    for row in rows:
        row["user_name"] = display_user(row["user"])
    return rows


def _one_worker_breakdown(cur, worker_name, total):
    cur.execute("""
        select wf.result->0->>'bucket' as bucket, count(distinct wf.raw_id)
        from worker_findings wf where wf.worker_name = %s group by 1
    """, (worker_name,))
    counts = {b: 0 for b in BUCKETS}
    classified = 0
    for bucket, n in cur.fetchall():
        if bucket in counts:
            counts[bucket] = n
        classified += n
    return {
        "worker": worker_name,
        "counts": counts,
        "classified": classified,
        "pct": round(100.0 * classified / total, 1) if total else 0,
    }


def activity_breakdown(cur, user=None):
    """Both classifiers side by side, each with its OWN coverage figure.

    They differ enormously: tool_use_fingerprint is free and backfilled over
    every turn that has tool calls (~54%), while activity_classifier_llm costs
    a CLI call per turn and is only sampled (~1%). Showing one merged number
    would hide that. Comparing the two is also the actual point of having both
    -- plan.md item #6 exists to give the LLM a free baseline to beat.
    """
    cur.execute(f"select count(*) {REAL_TURNS}")
    total = cur.fetchone()[0]
    fp = _one_worker_breakdown(cur, "tool_use_fingerprint", total)
    llm = _one_worker_breakdown(cur, "activity_classifier_llm", total)
    order = sorted(BUCKETS, key=lambda b: -(fp["counts"][b] + llm["counts"][b]))
    # Percentage OF WHAT WAS CLASSIFIED by that method -- each column sums to
    # 100% on its own denominator. The two methods classify very different
    # numbers of turns, so a shared denominator would make the sparser method
    # look like it found almost nothing rather than showing its distribution.
    def pct_of(d, b):
        return round(100.0 * d["counts"][b] / d["classified"], 1) if d["classified"] else 0.0
    return {
        "total": total,
        "rows": [{"name": b,
                  "fp_pct": pct_of(fp, b), "llm_pct": pct_of(llm, b),
                  "fp": fp["counts"][b], "llm": llm["counts"][b]} for b in order],
        "fp": fp, "llm": llm,
        "classified": fp["classified"], "pct": fp["pct"],
    }


def agent_split(cur, user=None):
    """Main thread vs sub-agents.

    NULL agent_id means the main thread -- but ONLY for rows whose headers we
    actually stored (the verbatim, pre-dedup-cutover shape, `data ? 'request'`).
    Post-cutover rows were deduped before agent_id existed, so their headers
    are gone and NULL there means "unknown", not "main thread". Folding those
    into main-thread would overstate it, so they are reported as their own
    bucket and excluded from the percentage.
    """
    cur.execute(f"""
        select case
                 when tc.agent_id is not null then 'sub_agent'
                 when r.data ? 'request' then 'main'
                 else 'unknown' end as kind,
               count(*) turns,
               coalesce(sum(tc.input_tokens + tc.output_tokens), 0) billable,
               coalesce(sum(tc.cache_read_tokens), 0) cache_read
        {REAL_TURNS} {_user_clause(user)}
        group by 1
    """, {"user": user})
    out = {k: {"turns": 0, "billable": 0, "cache_read": 0} for k in ("main", "sub_agent", "unknown")}
    for kind, turns, billable, cache_read in cur.fetchall():
        out[kind] = {"turns": turns, "billable": billable, "cache_read": cache_read}
    known = out["main"]["billable"] + out["sub_agent"]["billable"]
    out["sub_pct"] = round(100.0 * out["sub_agent"]["billable"] / known, 1) if known else 0
    total_turns = sum(out[k]["turns"] for k in ("main", "sub_agent", "unknown"))
    out["attributed_pct"] = round(100.0 * (total_turns - out["unknown"]["turns"]) / total_turns, 1) if total_turns else 0
    out["unknown_turns"] = out["unknown"]["turns"]
    out["total_turns"] = total_turns
    # Cache ratio per kind -- the actionable bit: a fresh sub-agent pays full
    # price for context the main thread gets almost free.
    for k in ("main", "sub_agent"):
        b = out[k]["billable"]
        out[k]["cache_ratio"] = round(out[k]["cache_read"] / b, 1) if b else 0
    cur.execute(f"""
        select count(distinct tc.agent_id) {REAL_TURNS} and tc.agent_id is not null {_user_clause(user)}
    """, {"user": user})
    out["distinct_agents"] = cur.fetchone()[0]
    return out


def session_detail(cur, session_id):
    cur.execute("""
        select s.session_id, s.account_user, s.started_at, s.updated_at, s.turn_count
        from sessions s where s.session_id = %s
    """, (session_id,))
    row = cur.fetchone()
    if not row:
        return None
    cur.execute(f"""
        select coalesce(sum(tc.input_tokens + tc.output_tokens), 0),
               coalesce(sum(tc.cache_read_tokens), 0), count(*)
        {REAL_TURNS} and tc.session_id = %(sid)s
    """, {"sid": session_id})
    billable, cache_read, turns = cur.fetchone()
    # MAIN THREAD ONLY (agent_id is null). One session id covers many
    # conversations -- sub-agents inherit the header -- and each one numbers
    # its own positions from 0. Ordering the whole session by position
    # therefore INTERLEAVES them: every agent's message 0, then every agent's
    # message 1, and so on. A tagger would read the main thread, a web search
    # and a status monitor shuffled together as if they were one conversation.
    #
    # This query was accidentally correct before agent scoping existed, because
    # only one conversation ever occupied the log.
    cur.execute("""
        select position, role, content from session_messages
        where session_id = %s and agent_id is null
          -- role='system' rows are injected metadata (system-reminders, tool
          -- output notices), not what the user or assistant actually said.
          -- Taggers are judging the conversation, so they are noise here.
          and role <> 'system'
        order by position limit 40
    """, (session_id,))
    msgs = []
    for pos, role, content in cur.fetchall():
        blocks = content.get("content") if isinstance(content, dict) else None
        text = ""
        if isinstance(blocks, list):
            text = "\n".join(b.get("text", "") for b in blocks
                             if isinstance(b, dict) and b.get("type") == "text")
        msgs.append({"position": pos, "role": role, "text": text[:2000]})
    # Reported so the omission is visible rather than silent -- a tagger
    # should know the transcript is a subset, not the whole session.
    cur.execute("""
        select count(*), count(distinct agent_id) from session_messages
        where session_id = %s and agent_id is not null
    """, (session_id,))
    hidden_msgs, hidden_agents = cur.fetchone()
    cur.execute("""
        select tagged_by, activity_bucket, task_id, notes, updated_at
        from session_tags where session_id = %s order by updated_at desc
    """, (session_id,))
    tags = [dict(zip(["tagged_by", "bucket", "task_id", "notes", "updated"], r))
            for r in cur.fetchall()]
    return {
        "session_id": row[0], "user": row[1], "user_name": display_user(row[1]),
        "started": row[2],
        "updated": row[3], "turn_count": row[4],
        "billable": billable, "cache_read": cache_read, "turns": turns,
        "messages": msgs, "tags": tags,
        "hidden_msgs": hidden_msgs, "hidden_agents": hidden_agents,
    }


def save_tag(cur, session_id, tagged_by, bucket, task_id, notes):
    cur.execute("""
        insert into session_tags (session_id, tagged_by, activity_bucket, task_id, notes)
        values (%s, %s, %s, %s, %s)
        on conflict (session_id, tagged_by) do update
        set activity_bucket = excluded.activity_bucket,
            task_id = excluded.task_id,
            notes = excluded.notes,
            updated_at = now()
    """, (session_id, tagged_by, bucket, task_id or None, notes or None))


def untagged_sessions(cur, limit=200):
    cur.execute("""
        select s.session_id, s.account_user, s.started_at, s.turn_count,
               exists(select 1 from session_tags st where st.session_id = s.session_id) as is_tagged
        from sessions s
        order by is_tagged asc, s.started_at desc nulls last
        limit %s
    """, (limit,))
    return [dict(zip(["session_id", "user", "started", "turns", "is_tagged"], r))
            for r in cur.fetchall()]
