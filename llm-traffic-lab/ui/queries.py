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
    "f440c1c8-daf1-4210-a7eb-64c905562f33": "Dan",
    "c0ac89fc-2c88-4df2-96c3-86d89e210444": "Rafi",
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



import re as _re

# Blocks Claude Code injects into USER turns. They are not what the person
# typed -- they are context the client glued on -- so a tagger judging "what
# was this session about" should not see them. Filtering by role misses these
# entirely: they are text blocks inside role='user' messages.
#
# Each is a well-formed tag pair, so a non-greedy regex removes them cleanly
# without touching the surrounding real text. Anything the user actually typed
# in the same block survives.
_INJECTED_PATTERNS = [
    _re.compile(r"<system-reminder>.*?</system-reminder>", _re.S),
    _re.compile(r"<local-command-caveat>.*?</local-command-caveat>", _re.S),
    _re.compile(r"<local-command-stdout>.*?</local-command-stdout>", _re.S),
    _re.compile(r"<command-name>.*?</command-name>", _re.S),
    _re.compile(r"<command-message>.*?</command-message>", _re.S),
    _re.compile(r"<command-args>.*?</command-args>", _re.S),
]


def strip_injected(text):
    """Remove client-injected wrappers from a user text block.

    Returns "" when the block was ENTIRELY injected content -- the caller drops
    those rather than rendering an empty bubble, which would otherwise look like
    the user sent a blank message."""
    if not text:
        return ""
    for pat in _INJECTED_PATTERNS:
        text = pat.sub("", text)
    return text.strip()


CLASSIFIERS = ["tool_use_fingerprint", "activity_classifier_llm"]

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



# Below this, a correlation is shown as a weak guess rather than an answer.
# Calibrated against live output: on a session with no clean ticket match the
# top score sat at 0.20 with the rest at 0.02-0.05, so a bare "top ticket"
# reads as a confident attribution when it is really just the least-bad of 16.
CORRELATION_MIN = 0.30


def session_tickets(task_ids):
    """Collapse the raw task_ids append-log into a per-session view.

    write_passthrough_task_ids appends every worker result to a jsonb array on
    each turn, so a 15-turn session against a 16-ticket shortlist stores 240
    correlator entries -- one per (turn, ticket) pair, the same ticket over and
    over. Reading the array as-is would show 240 "tickets". Aggregate by
    ticket_id, keeping the strongest evidence the session ever produced.
    """
    task_ids = task_ids or {}

    mentioned = {}
    for e in task_ids.get("ticket_id_regex") or []:
        tid = e.get("ticket_id")
        if tid:
            mentioned[tid] = mentioned.get(tid, 0) + (e.get("count") or 1)

    scored = {}
    for e in task_ids.get("ticket_correlator_llm") or []:
        tid, conf = e.get("ticket_id"), e.get("confidence")
        if tid is None or conf is None:
            continue
        conf = float(conf)
        entry = scored.get(tid)
        if entry is None:
            entry = scored[tid] = {"ticket_id": tid, "confidence": conf,
                                   "scored_turns": 0, "strong_turns": 0}
        # max, not mean: a ticket discussed in 1 of 30 turns is still worked on,
        # and averaging over turns that never touched it buries the signal.
        # Mutate in place -- rebinding the dict on a new max would reset the
        # counters below, which is exactly the bug this replaced.
        entry["confidence"] = max(entry["confidence"], conf)
        entry["scored_turns"] += 1
        if conf >= CORRELATION_MIN:
            entry["strong_turns"] += 1

    correlated = sorted(scored.values(), key=lambda x: x["confidence"], reverse=True)
    for c in correlated:
        c["weak"] = c["confidence"] < CORRELATION_MIN

    top = None
    if mentioned:
        # An explicitly typed ticket ID beats any inferred score.
        tid = max(mentioned, key=mentioned.get)
        top = {"ticket_id": tid, "source": "mentioned", "confidence": None, "weak": False}
    elif correlated:
        best = correlated[0]
        top = {"ticket_id": best["ticket_id"], "source": "correlated",
               "confidence": best["confidence"], "weak": best["weak"]}
    return {"mentioned": [{"ticket_id": k, "count": v} for k, v in
                          sorted(mentioned.items(), key=lambda kv: -kv[1])],
            "correlated": correlated, "top": top}


def sessions_list(cur, user=None, limit=200):
    """Dashboard list: cost only. The token columns moved to the session page --
    on a list, `input+output` next to `cache read` invited reading the first as
    "the bill", when it is ~15% of it."""
    cur.execute(f"""
        select s.session_id, s.account_user, s.started_at, s.turn_count,
               coalesce({_cost_sql()}, 0) as cost_usd, s.task_ids
        from sessions s
        left join token_counters tc on tc.session_id = s.session_id
        left join raw_data r on r.id = tc.raw_id
                            and split_part(r.path, '?', 1) = '/v1/messages'
        where (%(user)s::text is null or s.account_user = %(user)s::text)
        group by 1,2,3,4,6 order by s.started_at desc nulls last limit {int(limit)}
    """, {"user": user})
    rows = [dict(zip(["session_id", "user", "started", "turns", "cost_usd", "task_ids"], r))
            for r in cur.fetchall()]
    for row in rows:
        row["user_name"] = display_user(row["user"])
        row["cost_usd"] = float(row["cost_usd"] or 0)
        row["top_ticket"] = session_tickets(row.pop("task_ids"))["top"]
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


def session_detail(cur, session_id):
    cur.execute("""
        select s.session_id, s.account_user, s.started_at, s.updated_at, s.turn_count,
               s.task_ids
        from sessions s where s.session_id = %s
    """, (session_id,))
    row = cur.fetchone()
    if not row:
        return None
    tickets = session_tickets(row[5])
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
        order by position
    """, (session_id,))
    msgs = []
    for pos, role, content in cur.fetchall():
        blocks = content.get("content") if isinstance(content, dict) else None
        parts = []
        if isinstance(blocks, list):
            for b in blocks:
                if not (isinstance(b, dict) and b.get("type") == "text"):
                    continue
                t = b.get("text", "")
                if role == "user":
                    t = strip_injected(t)
                if t:
                    parts.append(t)
        text = "\n".join(parts)
        # A turn that was nothing but injected context is not a message the
        # tagger should read -- skip it rather than render an empty bubble.
        if not text.strip():
            continue
        msgs.append({"position": pos, "role": role, "text": text[:2000]})
    # Reported so the omission is visible rather than silent -- a tagger
    # should know the transcript is a subset, not the whole session.
    cur.execute("""
        select count(*), count(distinct agent_id) from session_messages
        where session_id = %s and agent_id is not null
    """, (session_id,))
    hidden_msgs, hidden_agents = cur.fetchone()
    # How many of this session's turns never made it into the reconstructable
    # log at all (history divergence -- see FHP-42). Without this a tagger
    # reading 2 messages from a 28-turn session has no way to tell whether the
    # session really was that short or whether they are looking at a fragment.
    cur.execute("""
        select count(*) from raw_data r
        where r.session_id = %s
          and split_part(r.path, '?', 1) = '/v1/messages'
          and not exists (select 1 from session_messages sm
                          where sm.first_seen_raw_id = r.id)
    """, (session_id,))
    missing_turns = cur.fetchone()[0]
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
        "missing_turns": missing_turns,
        "activity": session_activity(cur, session_id),
        "tokens": session_token_breakdown(cur, session_id),
        "tickets": tickets,
    }


def session_token_breakdown(cur, session_id):
    """Per-component tokens and cost for one session.

    Split out because the four components are billed at very different rates:
    output at the output rate, input at the input rate, cache reads at 0.10x
    input, cache writes at 1.25x input. A single "billable" figure hides that
    cache reads are the majority of a real bill.

    Rates are per model and a session can span models, so each component's cost
    is summed per row rather than derived from the session's token totals.
    """
    rate_case = lambda field, kind: "sum(tc.{} * (case {} else 0 end))".format(
        field,
        " ".join(f"when tc.model = '{m}' then {r[kind]}" for m, r in PRICING.items()))
    cur.execute(f"""
        select coalesce(sum(tc.input_tokens), 0),
               coalesce({rate_case('input_tokens', 'in')}, 0) / 1000000.0,
               coalesce(sum(tc.output_tokens), 0),
               coalesce({rate_case('output_tokens', 'out')}, 0) / 1000000.0,
               coalesce(sum(tc.thinking_tokens), 0),
               coalesce(sum(tc.cache_read_tokens), 0),
               coalesce({rate_case('cache_read_tokens', 'in')}, 0)
                 * {CACHE_READ_MULTIPLIER} / 1000000.0,
               coalesce(sum(tc.cache_creation_tokens), 0),
               coalesce({rate_case('cache_creation_tokens', 'in')}, 0)
                 * {CACHE_WRITE_MULTIPLIER} / 1000000.0
        {REAL_TURNS} and tc.session_id = %(sid)s
    """, {"sid": session_id})
    (inp, inp_c, out, out_c, think, cr, cr_c, cw, cw_c) = cur.fetchone()
    rows = [
        {"name": "Input", "note": "fresh prompt tokens",
         "tokens": inp, "cost": float(inp_c or 0)},
        {"name": "Output", "note": f"includes {think:,} thinking tokens",
         "tokens": out, "cost": float(out_c or 0)},
        {"name": "Cache read", "note": "resent history served from cache, 0.10x input rate",
         "tokens": cr, "cost": float(cr_c or 0)},
        {"name": "Cache write", "note": "writing the cache, 1.25x input rate",
         "tokens": cw, "cost": float(cw_c or 0)},
    ]
    total_cost = sum(r["cost"] for r in rows)
    total_tokens = sum(r["tokens"] for r in rows)
    for r in rows:
        r["cost_pct"] = round(100.0 * r["cost"] / total_cost, 1) if total_cost else 0.0
    return {"rows": rows, "total_cost": total_cost, "total_tokens": total_tokens}


def session_activity(cur, session_id):
    """What the automated classifiers said about THIS session, per worker.

    Shown on the session page so a tagger can see what the machine thought --
    but note this is an anchoring risk: a tagger who reads the model's answer
    before forming their own is no longer an independent rater, and inter-rater
    agreement against the model stops meaning anything. The template therefore
    keeps it collapsed by default and below the tagging form.
    """
    cur.execute("""
        select wf.worker_name, wf.result->0->>'bucket' as bucket, count(*)
        from worker_findings wf
        join raw_data r on r.id = wf.raw_id
        where r.session_id = %s and wf.target = 'classification'
        group by 1, 2
    """, (session_id,))
    by_worker = {}
    for worker, bucket, n in cur.fetchall():
        by_worker.setdefault(worker, {})[bucket or "unknown"] = n

    # Always emit a row per known worker, even with no findings. Omitting the
    # empty one makes "this worker did not run on this session" look identical
    # to "this worker does not exist" -- and the LLM classifier has only been
    # run on 23 of 68 sessions, so its absence is the common case, not an error.
    out = []
    for worker in CLASSIFIERS:
        counts = by_worker.get(worker, {})
        total = sum(counts.values())
        out.append({
            "worker": worker,
            "turns": total,
            "buckets": [{"name": b, "n": n, "pct": round(100.0 * n / total, 1)}
                        for b, n in sorted(counts.items(), key=lambda x: -x[1])],
        })
    # Any worker we did not anticipate still shows up rather than being dropped.
    for worker, counts in sorted(by_worker.items()):
        if worker in CLASSIFIERS:
            continue
        total = sum(counts.values())
        out.append({"worker": worker, "turns": total,
                    "buckets": [{"name": b, "n": n, "pct": round(100.0 * n / total, 1)}
                                for b, n in sorted(counts.items(), key=lambda x: -x[1])]})
    return out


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
    rows = [dict(zip(["session_id", "user", "started", "turns", "is_tagged"], r))
            for r in cur.fetchall()]
    for row in rows:
        row["user_name"] = display_user(row["user"])
    return rows
