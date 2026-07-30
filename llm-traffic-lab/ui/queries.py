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


# Names loaded from the database, refreshed once per request. Populated in the
# demo corpus (12 generated personas) and empty against the live one, where
# USER_NAMES below is still the answer -- so the same code path serves both and
# no invented person is ever hardcoded into the app.
_DB_NAMES: dict = {}


def load_account_names(cur):
    global _DB_NAMES
    try:
        cur.execute("select account_user, display_name from account_names")
        _DB_NAMES = dict(cur.fetchall())
    except Exception:
        # Table absent (older deployment): fall back to the literal map rather
        # than failing the page over a display detail.
        cur.connection.rollback()
        _DB_NAMES = {}


def display_user(account_user):
    if not account_user:
        return "-"
    if account_user in _DB_NAMES:
        return _DB_NAMES[account_user]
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


def _humanise_span(start, end):
    if not start or not end or end <= start:
        return None
    secs = int((end - start).total_seconds())
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {mins:02d}m"
    return f"{mins}m"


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
        # Wall-clock span, not working time: a session can sit idle overnight
        # and resume, so this is "first turn to last turn" and nothing more.
        "duration": _humanise_span(row[2], row[3]),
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


# ═══════════════════════════════════════════════════════════════════════════
# Nocturne design port. See docs/plans/2026-07-30-design-port.md.
#
# Two things about this layer differ from the queries above it:
#
#  1. Classification is read from `worker_findings`, NOT `turn_classification`.
#     The passthrough table holds 155 rows where worker_findings holds 3,608 for
#     the same worker -- backfill_findings.py only ever wrote the latter. Using
#     the passthrough would report 2% coverage instead of 53%.
#  2. Every figure is scoped by month or by full history, so the SQL takes a
#     scope clause rather than assuming all time.
# ═══════════════════════════════════════════════════════════════════════════

# The monthly AI budget, set with the owner (2026-07-30, lowered from 100k so
# demo spend reads as a meaningful share rather than a rounding error). It is a policy
# figure held in config, not something measured from captured traffic -- there
# is no budget in the database and there is no invoice being reconciled against.
# So while the number is real, everything derived from it (percent used, amount
# remaining, projected month) is arithmetic on a target rather than an observed
# quantity, and none of it may carry the "measured" green treatment. The design
# uses gold for these, which is what keeps that distinction visible.
BUDGET_USD = 5_000.0

# Buckets a classifier can assign. Two distinct absences follow it, and they are
# NOT the same thing:
#   "unclassified"   -- a classifier looked and could not tell
#   "not classified" -- no classifier has ever run on this turn
# The design has one hatched bucket; collapsing these would overstate coverage.
GAP_UNCLASSIFIED = "unclassified"
GAP_NOT_RUN = "not yet classified"

# The bucket a session is labelled with, per worker: highest-confidence entry
# across the session's turns. Extracted as SQL because it is needed inside
# aggregate queries.
_TOP_BUCKET = """
    (select e->>'bucket'
       from jsonb_array_elements(wf.result) e
      order by (e->>'confidence')::float desc
      limit 1)
"""


def scope_clause(scope):
    """-> (sql_fragment, params) restricting sessions by started_at.

    scope is 'all' or 'YYYY-MM'. Anything unrecognised falls back to all
    history rather than raising -- a bad query string should not 500 a
    dashboard.
    """
    if scope and scope != "all" and len(scope) == 7 and scope[4] == "-":
        return (" and s.started_at >= %(m_start)s::date"
                " and s.started_at < (%(m_start)s::date + interval '1 month')",
                {"m_start": scope + "-01"})
    return ("", {})


def available_months(cur):
    """Months that actually contain sessions, newest first.

    Data-driven so the select grows as capture accumulates -- the design ships
    with one option only because capture began 2026-07-09.
    """
    cur.execute("""
        select distinct to_char(date_trunc('month', started_at), 'YYYY-MM') m,
                        to_char(date_trunc('month', started_at), 'FMMonth YYYY') label
        from sessions where started_at is not null order by 1 desc
    """)
    return [{"value": m, "label": label} for m, label in cur.fetchall()]


def scope_summary(cur, scope):
    """The resolved-range line under the month picker."""
    where, params = scope_clause(scope)
    cur.execute(f"""
        select count(*), min(s.started_at)::date, max(s.started_at)::date
        from sessions s where true {where}
    """, params)
    n, lo, hi = cur.fetchone()
    if scope == "all" or not lo:
        first = lo.strftime("%b %-d, %Y") if lo else "—"
        return f"{first} – today · full history · {n} sessions"
    return (f"{lo.strftime('%b %-d')} – {hi.strftime('%b %-d, %Y')}"
            f" · {n} session{'s' if n != 1 else ''}")


def budget_panel(cur, scope):
    """Lead card: spend against budget, plus the by-vendor rows.

    "Projected full month" divides by days elapsed, not days in month -- 12 days
    into a month at $100/day projects $310, and dividing by 31 would report $39
    and read as being comfortably under budget.
    """
    where, params = scope_clause(scope)
    cur.execute(f"""
        select coalesce({_cost_sql()}, 0),
               count(distinct s.session_id),
               min(s.started_at)::date, max(s.started_at)::date
        from sessions s
        left join token_counters tc on tc.session_id = s.session_id
        left join raw_data r on r.id = tc.raw_id
                            and split_part(r.path, '?', 1) = '/v1/messages'
        where true {where}
    """, params)
    total, sessions, lo, hi = cur.fetchone()
    total = float(total or 0)

    days = 1
    if lo and hi:
        days = max(1, (hi - lo).days + 1)
    projected = (total / days) * 31 if scope != "all" else None

    return {
        "total": total,
        "sessions": sessions,
        "budget": BUDGET_USD,
        "pct_used": 100.0 * total / BUDGET_USD if BUDGET_USD else 0,
        "remaining": BUDGET_USD - total,
        # min-width in CSS keeps a sub-pixel bar visible; 0.34% of the width
        # would otherwise round to nothing and read as "no spend".
        "bar_pct": max(0.35, 100.0 * total / BUDGET_USD) if BUDGET_USD else 0,
        "projected": projected,
        "days": days,
        "range_label": (f"{lo.strftime('%b %-d, %Y')} – today" if scope == "all" and lo
                        else f"{lo.strftime('%b %-d')} – {hi.strftime('%b %-d, %Y')}"
                        if lo else "—"),
        # Unconnected vendors are shown on purpose: finance needs to see that
        # the budget covers providers that are not wired up yet.
        "vendors": [
            {"name": "Anthropic · Claude", "cost": total, "connected": True},
            {"name": "OpenAI", "cost": None, "connected": False},
            {"name": "Google Gemini", "cost": None, "connected": False},
        ],
    }


def cost_by_activity(cur, scope, worker="tool_use_fingerprint"):
    """Cost per activity bucket, with the two absences kept separate.

    Joins turn cost to the per-turn classification. Turns no classifier has seen
    fall out of the join and are counted as GAP_NOT_RUN -- they are the single
    largest slice today (40.5% of spend), and folding them into "unclassified"
    would claim a classifier had an opinion it never formed.
    """
    where, params = scope_clause(scope)
    params = dict(params, worker=worker)
    cur.execute(f"""
        with turn_cost as (
            select tc.raw_id, {_cost_sql()} as cost
            from token_counters tc
            join raw_data r on r.id = tc.raw_id
                           and split_part(r.path, '?', 1) = '/v1/messages'
            join sessions s on s.session_id = tc.session_id
            where true {where}
            group by tc.raw_id
        ), labelled as (
            select wf.raw_id, {_TOP_BUCKET} as bucket
            from worker_findings wf
            where wf.worker_name = %(worker)s and wf.target = 'classification'
        )
        select coalesce(l.bucket, %(gap)s) as bucket,
               count(*) as turns, coalesce(sum(t.cost), 0) as cost
        from turn_cost t
        left join labelled l on l.raw_id = t.raw_id
        group by 1 order by 3 desc
    """, dict(params, gap=GAP_NOT_RUN))

    rows = [{"bucket": b, "turns": n, "cost": float(c or 0)} for b, n, c in cur.fetchall()]
    total = sum(r["cost"] for r in rows) or 1.0
    biggest = max((r["cost"] for r in rows), default=1.0) or 1.0
    for r in rows:
        r["is_gap"] = r["bucket"] in (GAP_UNCLASSIFIED, GAP_NOT_RUN)
        r["pct_of_budget"] = 100.0 * r["cost"] / BUDGET_USD if BUDGET_USD else 0
        r["pct_of_spend"] = 100.0 * r["cost"] / total
        # Bars scale to the largest row INCLUDING the gaps, so the gap's size is
        # honest rather than flattered by being excluded from the scale.
        r["bar_pct"] = 100.0 * r["cost"] / biggest
        r["label"] = r["bucket"].replace("_", " ")
    # Real categories first by cost, then the gaps -- the design puts the gap
    # below a dashed rule, so the template needs them last regardless of size.
    rows.sort(key=lambda r: (r["is_gap"], -r["cost"]))
    return {"rows": rows, "total": total,
            "gap_cost": sum(r["cost"] for r in rows if r["is_gap"]),
            "gap_pct": 100.0 * sum(r["cost"] for r in rows if r["is_gap"]) / total}


def cost_by_account(cur, scope):
    """3-up account strip. Ordered by cost so the leader takes the metal."""
    where, params = scope_clause(scope)
    cur.execute(f"""
        select s.account_user, coalesce({_cost_sql()}, 0) cost,
               count(distinct s.session_id) sessions
        from sessions s
        left join token_counters tc on tc.session_id = s.session_id
        left join raw_data r on r.id = tc.raw_id
                            and split_part(r.path, '?', 1) = '/v1/messages'
        where s.account_user is not null {where}
        group by 1 order by 2 desc
    """, params)
    rows = [{"account": a, "name": display_user(a), "cost": float(c or 0), "sessions": n}
            for a, c, n in cur.fetchall()]
    top = rows[0]["cost"] if rows else 1.0
    for i, r in enumerate(rows):
        r["lead"] = (i == 0)
        r["bar_pct"] = 100.0 * r["cost"] / top if top else 0
        r["pct_of_budget"] = 100.0 * r["cost"] / BUDGET_USD if BUDGET_USD else 0
    return rows


def cost_distribution(cur, scope):
    """Log-scale dot strip: one dot per session.

    Log because the median session is $0.14 and the max is $140.86 -- a linear
    axis is one spike and 72 slivers. x maps $0.001 (x=40) to $100 (x=1120)
    across five decades, matching the design's gridline positions exactly.

    Vertical jitter is derived from the session id, not a PRNG: the chart is
    re-rendered on every request, and a random y would make the dots dance
    between page loads on a page that is otherwise static.
    """
    where, params = scope_clause(scope)
    cur.execute(f"""
        select s.session_id, coalesce({_cost_sql()}, 0) cost
        from sessions s
        left join token_counters tc on tc.session_id = s.session_id
        left join raw_data r on r.id = tc.raw_id
                            and split_part(r.path, '?', 1) = '/v1/messages'
        where true {where}
        group by 1 order by 2 desc
    """, params)
    raw = [(sid, float(c or 0)) for sid, c in cur.fetchall()]
    costs = sorted((c for _, c in raw), reverse=True)
    if not costs:
        return None

    import math
    total = sum(costs) or 1.0
    n = len(costs)
    median = costs[n // 2] if n % 2 else (costs[n // 2 - 1] + costs[n // 2]) / 2
    top3 = sum(costs[:3])

    def log_x(v):
        # Clamp: $0.00 sessions have no logarithm. They pin to the left edge,
        # which is truthful -- they are below the smallest decade shown.
        v = max(v, 0.001)
        return round(40 + ((math.log10(v) + 3) / 5) * 1080, 1)

    dots = []
    for sid, c in raw:
        # Stable per-session jitter: bottom 32 bits of the id's own digits.
        h = int("".join(ch for ch in sid if ch.isdigit())[:9] or "0")
        dots.append({
            "x": log_x(c), "y": round(28 + (h % 620) / 10.0, 1),
            "r": 5.5 if c > 20 else 4 if c > 1 else 3.2,
            "session_id": sid, "cost": c,
        })

    return {
        "dots": dots,
        "median": median, "median_x": log_x(median),
        "max": costs[0], "max_x": log_x(costs[0]),
        "max_session": raw[0][0] if raw else None,
        "top3_pct": 100.0 * top3 / total,
        "ratio": costs[0] / median if median else 0,
        "gridlines": [(40, "$0.001"), (256, "$0.01"), (472, "$0.10"),
                      (688, "$1"), (904, "$10"), (1120, "$100")],
    }


_IS_TEST_TICKET = _re.compile(r"^TEST-\d+$", _re.I)


def task_costs(cur, scope):
    """Average price of a task, by activity type.

    Renders its empty state today: only 2 sessions have any ticket correlation
    and 46 of 73 have no attribution at all. That is the point -- this card is
    the argument for FHP-45 (correlator backfill), so it ships showing the gap
    rather than being omitted or faked.
    """
    where, params = scope_clause(scope)
    cur.execute(f"""
        with sess as (
            select s.session_id, s.task_ids, coalesce({_cost_sql()}, 0) cost
            from sessions s
            left join token_counters tc on tc.session_id = s.session_id
            left join raw_data r on r.id = tc.raw_id
                                and split_part(r.path, '?', 1) = '/v1/messages'
            where true {where}
            group by 1, 2
        )
        select session_id, task_ids, cost from sess
    """, params)
    rows = cur.fetchall()

    attributed, unattributed = [], 0
    for sid, task_ids, cost in rows:
        top = session_tickets(task_ids)["top"]
        # TEST-555/777/999 are regex hits from synthetic traffic used while
        # building the ingest path -- real ticket ids, structurally, but no real
        # work behind them. They are excluded here rather than deleted from
        # task_ids, because the rows are also evidence of what the regex worker
        # did and deleting them is not reversible.
        if top and _IS_TEST_TICKET.match(top["ticket_id"]):
            top = None
        if top:
            attributed.append({"session_id": sid, "ticket": top["ticket_id"],
                               "cost": float(cost or 0)})
        else:
            unattributed += 1

    per_ticket = {}
    for a in attributed:
        e = per_ticket.setdefault(a["ticket"], {"ticket": a["ticket"], "cost": 0.0, "sessions": 0})
        e["cost"] += a["cost"]
        e["sessions"] += 1
    tickets = sorted(per_ticket.values(), key=lambda x: -x["cost"])
    total = sum(t["cost"] for t in tickets)

    return {
        "tickets": tickets,
        "task_count": len(tickets),
        "avg": (total / len(tickets)) if tickets else None,
        "total": total,
        "attributed_sessions": len(attributed),
        "unattributed": unattributed,
        "sessions": len(rows),
    }


def trust_tiles(cur, scope):
    """The four "how much of this can you trust" tiles.

    Billing coverage is measured; the other three are all statements about how
    incomplete the inferred data is. Classifier agreement compares the two
    workers' top bucket per session, over sessions where BOTH ran -- comparing
    over all sessions would report a low number that mostly reflects missing
    coverage rather than actual disagreement.
    """
    where, params = scope_clause(scope)

    cur.execute(f"""
        select count(*) filter (where tc.raw_id is not null), count(*)
        from raw_data r
        left join token_counters tc on tc.raw_id = r.id
        join sessions s on s.session_id = r.session_id
        where split_part(r.path, '?', 1) = '/v1/messages' {where}
    """, params)
    priced, turns = cur.fetchone()

    cur.execute(f"""
        select count(*) filter (where s.task_ids is not null
                                 and s.task_ids <> '{{}}'::jsonb
                                 and exists (select 1 from jsonb_each(s.task_ids) kv
                                             where jsonb_array_length(kv.value) > 0)),
               count(*)
        from sessions s where true {where}
    """, params)
    attributed, sessions = cur.fetchone()

    # Agreement is measured PER TURN and only over real buckets. Three
    # granularities give three very different answers on the same data:
    #   per session, any bucket   -> 70%
    #   per turn, any bucket      -> 29%
    #   per turn, real buckets    -> 22%   <- this one
    # The first two are inflated by both workers saying "unclassified", which
    # is not agreement about what the work was -- it is two workers declining
    # to answer. Session level compounds it further, because collapsing a
    # session to its single highest-confidence bucket discards every turn the
    # workers disagreed on. The tile exists to convey that the inferred data
    # cannot be trusted yet, so it must not report the flattering number.
    cur.execute(f"""
        with tops as (
            select wf.raw_id, wf.worker_name, {_TOP_BUCKET} bucket
            from worker_findings wf
            join sessions s on s.session_id = wf.session_id
            where wf.target = 'classification' {where}
        ), per_turn as (
            select raw_id,
                   max(bucket) filter (where worker_name = 'tool_use_fingerprint') a,
                   max(bucket) filter (where worker_name = 'activity_classifier_llm') b
            from tops group by 1
        )
        select count(*) filter (where a = b and a <> %(uncl)s),
               count(*) filter (where a is not null and b is not null
                                 and a <> %(uncl)s and b <> %(uncl)s)
        from per_turn
    """, dict(params, uncl=GAP_UNCLASSIFIED))
    agree, both = cur.fetchone()

    cur.execute("select count(distinct session_id) from session_tags")
    tagged = cur.fetchone()[0]

    return {
        # Deliberately NOT rounded up. 7,321 of 7,357 turns is 99.51%, which
        # renders as "100%" at zero decimals and gets captioned "All turns
        # priced" -- an overclaim on the one tile whose whole job is to state
        # how much of the page can be trusted. `billing_exact` lets the
        # template say "all" only when it is actually all.
        "billing_pct": 100.0 * priced / turns if turns else 0,
        "billing_exact": priced == turns,
        "priced": priced,
        "unpriced": turns - priced,
        "turns": turns,
        "attribution_pct": 100.0 * attributed / sessions if sessions else 0,
        "attributed": attributed, "sessions": sessions,
        "agreement_pct": 100.0 * agree / both if both else None,
        "agree": agree, "both": both,
        # Named so the template can state the denominator honestly.
        "agreement_basis": "turns where both classifiers named a real bucket",
        "tagged": tagged,
    }


def token_vs_cost(cur, scope):
    """The "tokens are not the bill" pair of strips.

    Two stacked bars whose shapes disagree: cache read is 97.5% of volume and
    67% of cost, input is 0.16% of volume and bills at full rate. Showing either
    number alone invites the wrong conclusion, which is the entire point of the
    card.
    """
    where, params = scope_clause(scope)
    rate = lambda field, kind: "sum(tc.{} * (case {} else 0 end))".format(
        field, " ".join(f"when tc.model = '{m}' then {r[kind]}" for m, r in PRICING.items()))
    cur.execute(f"""
        select coalesce(sum(tc.cache_read_tokens), 0),
               coalesce({rate('cache_read_tokens', 'in')}, 0) * {CACHE_READ_MULTIPLIER} / 1e6,
               coalesce(sum(tc.cache_creation_tokens), 0),
               coalesce({rate('cache_creation_tokens', 'in')}, 0) * {CACHE_WRITE_MULTIPLIER} / 1e6,
               coalesce(sum(tc.output_tokens), 0),
               coalesce({rate('output_tokens', 'out')}, 0) / 1e6,
               coalesce(sum(tc.input_tokens), 0),
               coalesce({rate('input_tokens', 'in')}, 0) / 1e6
        from token_counters tc
        join raw_data r on r.id = tc.raw_id
                       and split_part(r.path, '?', 1) = '/v1/messages'
        join sessions s on s.session_id = tc.session_id
        where true {where}
    """, params)
    cr, crc, cw, cwc, out, outc, inp, inpc = cur.fetchone()
    rows = [
        {"name": "Cache read", "tokens": cr, "cost": float(crc or 0), "kind": "green"},
        {"name": "Cache write", "tokens": cw, "cost": float(cwc or 0), "kind": "green-dim"},
        {"name": "Output", "tokens": out, "cost": float(outc or 0), "kind": "gold"},
        {"name": "Input", "tokens": inp, "cost": float(inpc or 0), "kind": "gold-flat"},
    ]
    tok_total = sum(r["tokens"] for r in rows) or 1
    cost_total = sum(r["cost"] for r in rows) or 1.0
    for r in rows:
        r["vol_pct"] = 100.0 * r["tokens"] / tok_total
        r["cost_pct"] = 100.0 * r["cost"] / cost_total
    return {"rows": rows, "tokens": tok_total, "cost": cost_total,
            "input": rows[3]}


def sessions_table(cur, scope, account=None, limit=200):
    """The dashboard sessions table: cost (measured) beside activity and task
    (both inferred), with the disputed state computed per session.

    "Disputed" means the two classifiers named different real buckets for this
    session. Two workers both saying "unclassified" is not a dispute, it is two
    workers declining -- so that case is excluded, same reasoning as the
    agreement tile.
    """
    where, params = scope_clause(scope)
    acct = None
    if account and account != "All":
        acct = next((k for k, v in USER_NAMES.items() if v == account), account)
    params = dict(params, acct=acct, uncl=GAP_UNCLASSIFIED)

    cur.execute(f"""
        with cost as (
            select tc.session_id, {_cost_sql()} c
            from token_counters tc
            join raw_data r on r.id = tc.raw_id
                           and split_part(r.path, '?', 1) = '/v1/messages'
            group by 1
        ), tops as (
            select wf.session_id, wf.worker_name, {_TOP_BUCKET} bucket,
                   (select max((e->>'confidence')::float)
                      from jsonb_array_elements(wf.result) e) conf
            from worker_findings wf where wf.target = 'classification'
        ), ranked as (
            -- A session's label is the REAL bucket covering the most of its
            -- turns, not the highest-confidence one. The fingerprint emits
            -- "unclassified" at confidence 1.0 whenever it cannot tell, so
            -- ranking by confidence hands every session to "unclassified" and
            -- buries a genuine "development" at 0.6. Ranking by turn count with
            -- unclassified pushed last gives the label the session earned;
            -- unclassified survives only when nothing else was ever found.
            select session_id, worker_name, bucket, count(*) n, avg(conf) conf,
                   row_number() over (
                     partition by session_id, worker_name
                     order by (bucket = %(uncl)s), count(*) desc, bucket
                   ) rk
            from tops where bucket is not null
            group by 1, 2, 3
        ), cls as (
            select session_id,
                   max(bucket) filter (where worker_name = 'tool_use_fingerprint') fp,
                   max(bucket) filter (where worker_name = 'activity_classifier_llm') llm,
                   max(conf)   filter (where worker_name = 'tool_use_fingerprint') fp_conf,
                   max(conf)   filter (where worker_name = 'activity_classifier_llm') llm_conf
            from ranked where rk = 1 group by 1
        )
        select s.session_id, s.account_user, s.started_at, s.turn_count,
               coalesce(c.c, 0), s.task_ids,
               cls.fp, cls.llm, greatest(coalesce(cls.fp_conf,0), coalesce(cls.llm_conf,0)),
               (cls.fp is not null and cls.llm is not null and cls.fp <> cls.llm
                and cls.fp <> %(uncl)s and cls.llm <> %(uncl)s) as disputed
        from sessions s
        left join cost c on c.session_id = s.session_id
        left join cls on cls.session_id = s.session_id
        where (%(acct)s::text is null or s.account_user = %(acct)s::text) {where}
        order by coalesce(c.c, 0) desc
        limit {int(limit)}
    """, params)

    rows = []
    for (sid, user, started, turns, cost, task_ids,
         fp, llm, conf, disputed) in cur.fetchall():
        tickets = session_tickets(task_ids)
        top = tickets["top"]
        if top and _IS_TEST_TICKET.match(top["ticket_id"]):
            top = None
        # Prefer the deterministic worker's label: it ran on 53% of turns where
        # the LLM ran on 5%, so it is the one that usually has an opinion.
        bucket = fp or llm
        empty = (turns or 0) <= 1 and float(cost or 0) < 0.0005
        rows.append({
            "session_id": sid,
            "short": (sid[:8] + "…" + sid[-4:]) if sid and len(sid) > 12 else sid,
            "user_name": display_user(user),
            "started": started,
            "turns": turns or 0,
            "cost": float(cost or 0),
            # Above $100 the figure takes the metal: it is the number a buyer
            # will point at, and it is measured, so it is allowed to shout.
            "lead": float(cost or 0) > 100,
            "empty": empty,
            "activity": (bucket.replace("_", " ") if bucket
                         else ("— no classification" if empty else GAP_NOT_RUN)),
            "has_activity": bool(bucket),
            "conf": float(conf or 0) if bucket else None,
            "disputed": bool(disputed),
            "task": top["ticket_id"] if top else ("— nothing to attribute" if empty else "—"),
            "has_task": bool(top),
            "task_conf": top["confidence"] if top and top["source"] == "correlated" else None,
        })
    shown = sum(r["cost"] for r in rows)
    return {"rows": rows, "shown_cost": shown}


def tagging_progress(cur):
    """Queue progress for the tagging header: N of M sessions tagged."""
    cur.execute("select count(distinct session_id) from session_tags")
    tagged = cur.fetchone()[0]
    cur.execute("select count(*) from sessions")
    total = cur.fetchone()[0]
    return {"tagged": tagged, "total": total,
            "pct": 100.0 * tagged / total if total else 0}


# Hebrew, Arabic and Hebrew-presentation-forms ranges. Direction is detected per
# TURN, not per session: one conversation routinely mixes a Hebrew prompt with
# English tool output, and flipping the whole transcript on one Hebrew turn
# makes the English unreadable.
_RTL_CHARS = _re.compile(r"[֐-׿؀-ۿ܀-ݏיִ-ﭏ]")


def is_rtl(text):
    """True when a turn is predominantly right-to-left.

    A ratio, not a presence test: an English turn quoting one Hebrew word is
    still an English turn. 20% of the letters is a deliberate floor -- Hebrew
    text carries no vowels, so a Hebrew sentence has a high letter density and
    clears it easily, while an incidental quotation does not.
    """
    if not text:
        return False
    rtl = len(_RTL_CHARS.findall(text))
    letters = sum(1 for ch in text if ch.isalpha())
    return letters > 0 and rtl / letters > 0.2


def session_turn_costs(cur, session_id):
    """Per-turn cost for the sparkline, plus the most expensive turns.

    A 3,033-turn transcript is not read in order, so the session page leads with
    the turns that cost the most. Both come from one pass over token_counters.
    """
    cur.execute(f"""
        select tc.raw_id, {_cost_sql()} cost,
               sum(tc.input_tokens), sum(tc.output_tokens),
               sum(tc.cache_read_tokens), sum(tc.cache_creation_tokens),
               min(tc.model), min(tc.ts)
        {REAL_TURNS} and tc.session_id = %(sid)s
        group by tc.raw_id order by min(tc.ts)
    """, {"sid": session_id})
    rows = [{"raw_id": r[0], "cost": float(r[1] or 0), "input": r[2], "output": r[3],
             "cache_read": r[4], "cache_write": r[5], "model": r[6], "ts": r[7]}
            for r in cur.fetchall()]
    if not rows:
        # Same shape as the populated case. Returning a shorter dict here made
        # the caller KeyError on the one session type the page most needs to
        # hold gracefully: the empty one.
        return {"turns": [], "bars": [], "top": [], "peak": 0, "per_turn": 0,
                "total": 0, "first": 0, "last": 0, "count": 0}

    for i, r in enumerate(rows, 1):
        r["n"] = i
    peak = max(r["cost"] for r in rows) or 1.0
    total = sum(r["cost"] for r in rows)

    # Bucket into at most 100 bars. 3,033 bars in a 1000-unit viewBox would be
    # a third of a pixel each; bucketing keeps each bar visible and the spikes
    # in the right place.
    n_bars = min(100, len(rows))
    size = max(1, -(-len(rows) // n_bars))
    bars = []
    for i in range(0, len(rows), size):
        chunk = rows[i:i + size]
        c = max(r["cost"] for r in chunk)
        bars.append({"cost": c, "height_pct": 100.0 * c / peak,
                     "lead": c > peak / 2, "first_turn": chunk[0]["n"]})

    top = sorted(rows, key=lambda r: -r["cost"])[:3]
    for t in top:
        t["share"] = 100.0 * t["cost"] / total if total else 0
    return {"turns": rows, "bars": bars, "top": top, "peak": peak,
            "per_turn": total / len(rows), "total": total,
            "first": rows[0]["n"], "last": rows[-1]["n"], "count": len(rows)}


def session_top_turns(cur, session_id, raw_ids):
    """Text for specific turns, cost-ordered by the caller.

    Returns at most one entry per raw_id. Text is truncated hard: the longest
    captured turn is 313,499 characters, and dumping it would hang the page and
    bury everything below it.
    """
    if not raw_ids:
        return []
    cur.execute("""
        select sm.first_seen_raw_id, sm.role, sm.content, sm.position
        from session_messages sm
        where sm.session_id = %(sid)s and sm.agent_id is null
          and sm.first_seen_raw_id = any(%(ids)s)
        order by sm.position
    """, {"sid": session_id, "ids": list(raw_ids)})

    by_raw = {}
    for raw_id, role, content, position in cur.fetchall():
        blocks = content.get("content") if isinstance(content, dict) else None
        if not isinstance(blocks, list):
            continue
        parts = []
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "text":
                t = strip_injected(b.get("text") or "") if role == "user" else (b.get("text") or "")
                if t:
                    parts.append(t)
        text = "\n\n".join(parts)
        if not text:
            continue
        e = by_raw.setdefault(raw_id, {"raw_id": raw_id, "role": role,
                                       "position": position, "text": "", "chars": 0})
        e["text"] = (e["text"] + "\n\n" + text).strip()
        e["chars"] = len(e["text"])

    MAX = 4000
    for e in by_raw.values():
        e["rtl"] = is_rtl(e["text"])
        e["truncated"] = e["chars"] > MAX
        if e["truncated"]:
            e["text"] = e["text"][:MAX]
    return by_raw


def session_inferred(cur, session_id):
    """Everything the models concluded about this session, kept together so the
    template can frame it as one visually separate block.

    Nothing in here is a fact, and the design gives it a dashed border and the
    recessed surface for exactly that reason.
    """
    cur.execute(f"""
        with tops as (
            select wf.worker_name, {_TOP_BUCKET} bucket,
                   (select max((e->>'confidence')::float)
                      from jsonb_array_elements(wf.result) e) conf
            from worker_findings wf
            where wf.target = 'classification' and wf.session_id = %(sid)s
        ), ranked as (
            select worker_name, bucket, count(*) n, avg(conf) conf,
                   row_number() over (partition by worker_name
                                      order by (bucket = %(uncl)s), count(*) desc, bucket) rk
            from tops where bucket is not null group by 1, 2
        )
        select worker_name, bucket, conf, n from ranked where rk = 1
    """, {"sid": session_id, "uncl": GAP_UNCLASSIFIED})
    activity = [{"worker": w, "label": "keyword" if w == "tool_use_fingerprint" else "llm",
                 "bucket": b, "conf": float(c or 0), "turns": n}
                for w, b, c, n in cur.fetchall()]
    buckets = {a["bucket"] for a in activity if a["bucket"] != GAP_UNCLASSIFIED}
    disputed = len(activity) > 1 and len(buckets) > 1

    cur.execute("select task_ids from sessions where session_id = %s", (session_id,))
    row = cur.fetchone()
    tickets = session_tickets(row[0] if row else None)
    strong = [c for c in tickets["correlated"] if not c["weak"]]
    # Show the top five only. Sixteen rows at 0.05 look like sixteen findings;
    # they are one finding ("nothing matched") rendered sixteen times.
    shown = tickets["correlated"][:5]
    noise = tickets["correlated"][5:]

    cur.execute("""select tagged_by, activity_bucket, task_id, notes from session_tags
                   where session_id = %s order by created_at""", (session_id,))
    tags = [{"tagged_by": t, "bucket": b, "task_id": k, "notes": n}
            for t, b, k, n in cur.fetchall()]

    return {"activity": activity, "disputed": disputed,
            "mentioned": tickets["mentioned"], "correlated": shown,
            "noise_count": len(noise),
            "noise_max": max((c["confidence"] for c in noise), default=0),
            "candidates": len(tickets["correlated"]), "strong": len(strong),
            "tags": tags}


# The six choices on the tagging rail. "can_t_tell" is deliberately one of them:
# a human reading the transcript and being unable to determine the work is a
# fact worth recording, and a far better outcome than a coerced guess that later
# gets treated as ground truth.
TAG_BUCKETS = [
    ("development", "Development"),
    ("debugging", "Debugging"),
    ("research", "Research"),
    ("planning_design", "Planning & design"),
    ("operations", "Operations"),
    ("can_t_tell", "Can't tell from the transcript"),
]
TAG_CONFIDENCE = [("sure", "Sure"), ("fairly", "Fairly"), ("guessing", "Guessing")]


def tagging_queue(cur, tagger, session_id=None):
    """Position in the queue, and the next untagged session for this tagger.

    Ordered oldest-first rather than by cost. Ordering by cost would hand the
    tagger the three sessions that dominate spend before anything else, and a
    ground-truth set skewed to outliers is worse than a smaller balanced one.
    """
    cur.execute("""
        select s.session_id
        from sessions s
        where not exists (select 1 from session_tags t
                          where t.session_id = s.session_id and t.tagged_by = %(who)s)
          and coalesce(s.turn_count, 0) > 0
        -- Readable sessions first, oldest-first within that. Ordering purely by
        -- date put a session whose entire transcript is "quota" / "#" at the
        -- front of the queue: nothing to judge, so the only correct action is
        -- to skip, and a queue that opens with unjudgeable work burns the
        -- tagger's attention before any real judgement happens.
        --
        -- Readability is the TOTAL text across the session, not the length of
        -- any single message. The first version tested one user message
        -- against 400 characters, which on captured traffic is really
        -- measuring injected system-reminder bulk rather than anything a human
        -- wrote — so a corpus of genuine, concise prompts scored zero and the
        -- queue opened on a session with no transcript at all.
        order by (select coalesce(sum(length(m.content::text)), 0)
                    from session_messages m
                   where m.session_id = s.session_id
                     and m.agent_id is null
                     and m.role in ('user', 'assistant')) >= 400 desc,
                 s.started_at nulls last
    """, {"who": tagger})
    pending = [r[0] for r in cur.fetchall()]

    cur.execute("select count(*) from session_tags where tagged_by = %s", (tagger,))
    done = cur.fetchone()[0]
    cur.execute("select count(*) from sessions where coalesce(turn_count,0) > 0")
    total = cur.fetchone()[0]

    current = session_id or (pending[0] if pending else None)
    try:
        idx = pending.index(current) + 1
    except ValueError:
        idx = None
    nxt = None
    if current in pending:
        i = pending.index(current)
        nxt = pending[i + 1] if i + 1 < len(pending) else None
    elif pending:
        nxt = pending[0]

    return {"current": current, "next": nxt, "position": idx,
            "pending": len(pending), "done": done, "total": total,
            "pct": 100.0 * done / total if total else 0}


def tagging_transcript(cur, session_id, mode="first"):
    """The transcript, for reading. Deliberately returns no cost, no model and
    no classifier output -- see the note on the page itself.

    mode: 'first' (opening user turns), 'user' (user turns only), 'all'.
    """
    cur.execute("""
        select position, role, content from session_messages
        where session_id = %s and agent_id is null and role <> 'system'
        order by position
    """, (session_id,))
    out = []
    for position, role, content in cur.fetchall():
        blocks = content.get("content") if isinstance(content, dict) else None
        if not isinstance(blocks, list):
            continue
        parts = []
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "text":
                t = strip_injected(b.get("text") or "") if role == "user" else (b.get("text") or "")
                if t:
                    parts.append(t)
        text = "\n\n".join(parts)
        if not text:
            continue
        out.append({"position": position, "role": role, "text": text,
                    "rtl": is_rtl(text), "chars": len(text)})

    if mode == "user":
        out = [m for m in out if m["role"] == "user"]
    elif mode == "first":
        users, keep = 0, []
        for m in out:
            keep.append(m)
            if m["role"] == "user":
                users += 1
                if users >= 3:
                    break
        out = keep
    # Long turns are clipped for reading. The tagger is judging what the session
    # was ABOUT, and a 313k-character turn does not help them do that.
    for m in out:
        m["truncated"] = m["chars"] > 6000
        if m["truncated"]:
            m["text"] = m["text"][:6000]
    return out


def jira_recent_tickets(limit=8):
    """Tickets for the tagging rail, ordered by the tagger's recent Jira
    activity -- never by model score.

    Ordering by correlation confidence would put the model's answer at the top
    of the list and quietly make it the default choice, which is precisely the
    anchoring this page exists to avoid. Returns [] on any failure: the ticket
    field is optional, and a Jira outage must not block tagging.
    """
    try:
        import os
        from jira import JIRA
        client = JIRA(server=os.environ["JIRA_URL"],
                      basic_auth=(os.environ["JIRA_USER"], os.environ["JIRA_API_TOKEN"]))
        issues = client.search_issues(
            'assignee = currentUser() AND status in ("To Do","In Progress") ORDER BY updated DESC',
            maxResults=limit)
        return [{"key": i.key, "summary": i.fields.summary} for i in issues]
    except Exception:
        return []


def save_tag_full(cur, session_id, tagged_by, bucket, task_id, confidence, notes, flagged):
    """Upsert one tagger's verdict. Re-saving replaces that tagger's own row and
    never touches anyone else's -- two taggers on one session is the point."""
    cur.execute("""
        insert into session_tags (session_id, tagged_by, activity_bucket, task_id,
                                  confidence, notes, flagged)
        values (%s,%s,%s,%s,%s,%s,%s)
        on conflict (session_id, tagged_by) do update
          set activity_bucket = excluded.activity_bucket,
              task_id = excluded.task_id,
              confidence = excluded.confidence,
              notes = excluded.notes,
              flagged = excluded.flagged,
              updated_at = now()
    """, (session_id, tagged_by, bucket or None, task_id or None,
          confidence or None, notes or None, bool(flagged)))


def daily_spend(cur, scope):
    """Spend per calendar day, with zero-spend days present.

    generate_series fills the gaps deliberately: 15 of the 29 captured days have
    any spend at all, and plotting only those would compress two weeks of
    silence into adjacent columns and misrepresent the shape as steady daily
    usage. A day with no spend is information.

    Linear, not log, unlike the session distribution: there the question is
    "what does a typical session cost", so an outlier crushes the answer. Here
    the question is "when did the money go", and the three days that dominate
    the month ARE the answer.
    """
    where, params = scope_clause(scope)
    cur.execute(f"""
        with spend as (
            select r.captured_at::date d, {_cost_sql()} cost
            from token_counters tc
            join raw_data r on r.id = tc.raw_id
                           and split_part(r.path, '?', 1) = '/v1/messages'
            join sessions s on s.session_id = tc.session_id
            where true {where}
            group by 1
        ), bounds as (
            select min(d) lo, max(d) hi from spend
        )
        select g::date, coalesce(sp.cost, 0)
        from bounds, generate_series(bounds.lo, bounds.hi, interval '1 day') g
        left join spend sp on sp.d = g::date
        order by 1
    """, params)
    rows = [{"date": d, "cost": float(c or 0)} for d, c in cur.fetchall()]
    if not rows:
        return None

    peak = max(r["cost"] for r in rows) or 1.0
    total = sum(r["cost"] for r in rows)
    for r in rows:
        r["height_pct"] = 100.0 * r["cost"] / peak
        r["zero"] = r["cost"] == 0
    top = max(rows, key=lambda r: r["cost"])
    active = sum(1 for r in rows if not r["zero"])
    # The average INCLUDING zero days is the real burn rate -- it is what the
    # month actually costs per calendar day, and it is the figure a budget is
    # tracked against. Averaging over active days only would flatter it by
    # roughly 2x here (15 active days out of 29).
    avg = total / len(rows)
    return {"days": rows, "peak": peak, "peak_date": top["date"],
            "total": total, "count": len(rows), "active": active,
            "avg": avg, "avg_pct": 100.0 * avg / peak if peak else 0,
            "avg_active": total / max(1, active)}


# ═══════════════════════════════════════════════════════════════════════════
# Engineer-centric metrics ("AI-era DORA"). Consumed by the parallel UI on
# 8092; the spend UI does not use these.
#
# THE LIMITATION, STATED ONCE HERE SO EVERY CALLER INHERITS IT: we have no
# outcome data. DORA measures deployments and failures -- events with a
# definite result. We observe conversations. Nothing in this schema says
# whether a PR merged, a ticket closed, or an incident actually resolved.
#
# So "cost per task" below is cost per ticket TOUCHED, not per ticket
# delivered, and throughput counts tickets worked rather than shipped. Both are
# honest activity measures and neither is a delivery measure. Closing that gap
# needs Jira transitions and Git history joined in (FHP-44/45). Every figure
# these functions return is labelled accordingly in the UI.
# ═══════════════════════════════════════════════════════════════════════════

# Buckets that count as building versus fixing, for the rework ratio. research,
# planning_design and operations are neither -- folding them in either
# direction would move the number without meaning anything.
BUILD_BUCKETS = ("development",)
FIX_BUCKETS = ("debugging",)


def _people_base(where, params):
    """Shared CTE: one row per session with cost, ticket and owner."""
    return f"""
        with per_session as (
            select s.session_id, s.account_user, s.started_at, s.turn_count,
                   s.task_ids, coalesce({_cost_sql()}, 0) cost
            from sessions s
            left join token_counters tc on tc.session_id = s.session_id
            left join raw_data r on r.id = tc.raw_id
                                and split_part(r.path, '?', 1) = '/v1/messages'
            where true {where}
            group by 1,2,3,4,5
        ),
        buckets as (
            select s.account_user,
                   (select e->>'bucket' from jsonb_array_elements(wf.result) e
                     order by (e->>'confidence')::float desc limit 1) bucket,
                   count(*) n
            from worker_findings wf
            join sessions s on s.session_id = wf.session_id
            where wf.worker_name = 'tool_use_fingerprint'
              and wf.target = 'classification' {where}
            group by 1,2
        )
    """


def people_metrics(cur, scope):
    """Per-person metrics, plus the org roll-up.

    Ordered by cost because that is the axis someone acts on, but the metrics
    themselves are deliberately RATIOS -- a person who spends more is not
    thereby worse, and a table sorted by spend with only spend on it invites
    exactly that reading.
    """
    where, params = scope_clause(scope)
    cur.execute(_people_base(where, params) + """
        select p.account_user,
               coalesce(an.display_name, p.account_user) name,
               coalesce(an.kind, 'subscription') kind,
               coalesce(an.role, '') role,
               count(*) sessions,
               sum(p.cost) cost,
               count(distinct d.ticket) tickets,
               sum(p.cost) filter (where d.ticket is not null) attributed_cost,
               count(*) filter (where d.ticket is not null) ticketed_sessions,
               count(distinct p.started_at::date) active_days,
               coalesce(avg(p.turn_count), 0) avg_turns,
               (select coalesce(sum(n),0) from buckets b
                 where b.account_user = p.account_user and b.bucket = any(%(fix)s)) fix_n,
               (select coalesce(sum(n),0) from buckets b
                 where b.account_user = p.account_user
                   and b.bucket = any(%(build)s || %(fix)s)) buildfix_n
        from per_session p
        left join account_names an on an.account_user = p.account_user
        left join lateral (
            select (jsonb_array_elements(coalesce(p.task_ids->'ticket_correlator_llm','[]'))->>'ticket_id') ticket
            limit 1
        ) d on true
        group by 1,2,3,4
        order by 6 desc
    """, dict(params, fix=list(FIX_BUCKETS), build=list(BUILD_BUCKETS)))

    rows = []
    for (acct, name, kind, role, sessions, cost, tickets, attr_cost,
         ticketed, days, avg_turns, fix_n, buildfix_n) in cur.fetchall():
        # Postgres sum() over a count returns numeric, which psycopg maps to
        # Decimal. Mixing that with float ratios raises TypeError rather than
        # coercing, so every aggregate is normalised at the boundary here
        # instead of being guarded at each use.
        cost = float(cost or 0)
        attr_cost = float(attr_cost or 0)
        fix_n = int(fix_n or 0)
        buildfix_n = int(buildfix_n or 0)
        tickets = int(tickets or 0)
        sessions = int(sessions or 0)
        ticketed = int(ticketed or 0)
        days = int(days or 0)
        weeks = max(1.0, (days or 1) / 5.0)   # working weeks, not calendar
        rows.append({
            "account": acct, "name": name, "kind": kind, "role": role,
            "sessions": sessions, "cost": cost,
            "cost_per_session": cost / sessions if sessions else 0,
            "tickets": tickets,
            # Cost per ticket uses only ATTRIBUTED spend. Dividing total spend
            # by tickets would load unattributed work onto the tickets that
            # happen to have been matched, inflating the figure by however bad
            # attribution coverage is -- which is the one thing it must not do.
            "cost_per_ticket": (attr_cost / tickets) if tickets else None,
            "attributed_cost": attr_cost,
            "attribution_pct": 100.0 * ticketed / sessions if sessions else 0,
            "throughput": tickets / weeks,
            "active_days": days, "avg_turns": float(avg_turns or 0),
            "rework": (100.0 * fix_n / buildfix_n) if buildfix_n else None,
            "rework_basis": buildfix_n,
        })

    total = sum(r["cost"] for r in rows) or 1.0
    auto = sum(r["cost"] for r in rows if r["kind"] == "autonomous")
    all_fix = sum(r["rework"] * r["rework_basis"] for r in rows if r["rework"] is not None)
    all_basis = sum(r["rework_basis"] for r in rows)
    all_tickets = sum(r["tickets"] for r in rows)
    all_attr = sum(r["attributed_cost"] for r in rows)
    for r in rows:
        r["cost_share"] = 100.0 * r["cost"] / total

    return {
        "people": rows,
        "org": {
            "cost": total,
            "autonomy": 100.0 * auto / total,
            "autonomous_cost": auto, "human_cost": total - auto,
            "rework": (all_fix / all_basis) if all_basis else None,
            "tickets": all_tickets,
            "cost_per_ticket": (all_attr / all_tickets) if all_tickets else None,
            "attributed_pct": 100.0 * all_attr / total,
            "people": len(rows),
            "humans": sum(1 for r in rows if r["kind"] == "subscription"),
            "agents": sum(1 for r in rows if r["kind"] == "autonomous"),
        },
    }


def person_activity(cur, scope, account):
    """Activity mix for one person, as shares of their classified turns."""
    where, params = scope_clause(scope)
    cur.execute(f"""
        select (select e->>'bucket' from jsonb_array_elements(wf.result) e
                 order by (e->>'confidence')::float desc limit 1) bucket, count(*)
        from worker_findings wf
        join sessions s on s.session_id = wf.session_id
        where wf.worker_name = 'tool_use_fingerprint'
          and wf.target = 'classification'
          and s.account_user = %(acct)s {where}
        group by 1 order by 2 desc
    """, dict(params, acct=account))
    rows = [{"bucket": b or GAP_UNCLASSIFIED, "n": n} for b, n in cur.fetchall()]
    total = sum(r["n"] for r in rows) or 1
    for r in rows:
        r["pct"] = 100.0 * r["n"] / total
        r["label"] = r["bucket"].replace("_", " ")
    return rows
