"""Evaluation for the Ask page. NOT part of the unit suite.

Kept separate from test_ui.py on purpose: every question here costs two Claude
CLI round trips and takes 10-40 seconds, so putting them in the suite would
make the suite something nobody runs. The unit tests assert the plumbing is
right; this asserts the agent can actually answer.

Each case computes its own ground truth from the database at run time and then
checks the model's prose against it. Expected values are never hardcoded --
the corpus changes, and a test that asserts "$1,502.45" starts failing for
reasons that have nothing to do with the agent.

Grading is deliberately loose about wording and strict about facts: the answer
must contain the right name or the right number. Prose style is not what is
being tested.

Run:  ui/tests/eval_chat.sh          (all cases, against the demo corpus)
      ui/tests/eval_chat.sh --live   (against captured traffic)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

import psycopg

sys.path.insert(0, "/app")
import app as ui_app  # noqa: E402


def money_variants(v):
    """A figure the model might render several ways.

    It may write $1,502.45 or $1502.45 or 1,502 or "about $1,500" -- so accept
    the number with and without separators, and to zero or two decimals. Being
    stricter than this fails on formatting rather than on correctness.
    """
    out = set()
    for s in (f"{v:,.2f}", f"{v:.2f}", f"{v:,.0f}", f"{v:.0f}"):
        out.add(s)
        out.add(s.replace(",", ""))
    return out


def int_variants(v):
    return {f"{v:,}", f"{v}"}


def norm(text):
    return re.sub(r"\s+", " ", (text or "")).lower()


# ── cases ───────────────────────────────────────────────────────────────────
# Each: question, a truth() that queries the DB, and a check() over the answer.

def case_top_spender_this_month(cur):
    cur.execute(f"""
        select coalesce(an.display_name, s.account_user), {ui_app.queries._cost_sql()} c
        from token_counters tc
        join raw_data r on r.id = tc.raw_id
                       and split_part(r.path,'?',1) = '/v1/messages'
        join sessions s on s.session_id = tc.session_id
        left join account_names an on an.account_user = s.account_user
        where date_trunc('month', s.started_at) = date_trunc('month', now())
        group by 1 order by 2 desc limit 1
    """)
    name, cost = cur.fetchone()
    return ({"name": name, "cost": float(cost)},
            f"the top spender this month is {name} at ${float(cost):,.2f}")


def check_top_spender(ans, truth):
    return truth["name"].lower() in norm(ans)


def case_top_activity(cur):
    cur.execute(f"""
        with turn_cost as (
            select tc.raw_id, {ui_app.queries._cost_sql()} c
            from token_counters tc
            join raw_data r on r.id = tc.raw_id
                           and split_part(r.path,'?',1) = '/v1/messages'
            group by tc.raw_id
        ), lab as (
            select wf.raw_id,
                   (select e->>'bucket' from jsonb_array_elements(wf.result) e
                     order by (e->>'confidence')::float desc limit 1) b
            from worker_findings wf
            where wf.worker_name='tool_use_fingerprint' and wf.target='classification'
        )
        select lab.b, sum(turn_cost.c) c
        from turn_cost join lab on lab.raw_id = turn_cost.raw_id
        where lab.b is not null and lab.b <> 'unclassified'
        group by 1 order by 2 desc limit 1
    """)
    row = cur.fetchone()
    if not row:
        return None, "no classified spend"
    b, cost = row
    return ({"bucket": b, "cost": float(cost)}, f"most spend went to {b}")


def check_top_activity(ans, truth):
    return truth["bucket"].replace("_", " ").lower() in norm(ans) \
        or truth["bucket"].lower() in norm(ans)


def case_autonomy_share(cur):
    cur.execute(f"""
        select coalesce(an.kind,'subscription'), {ui_app.queries._cost_sql()} c
        from token_counters tc
        join raw_data r on r.id = tc.raw_id
                       and split_part(r.path,'?',1) = '/v1/messages'
        join sessions s on s.session_id = tc.session_id
        left join account_names an on an.account_user = s.account_user
        group by 1
    """)
    by_kind = {k: float(v) for k, v in cur.fetchall()}
    total = sum(by_kind.values()) or 1.0
    auto = by_kind.get("autonomous", 0.0)
    pct = 100.0 * auto / total
    return ({"pct": pct, "auto": auto}, f"agents are {pct:.0f}% of spend")


def check_autonomy(ans, truth):
    n = norm(ans)
    # Within 3 points either way -- the model may compute it over a slightly
    # different denominator and still be right about the claim.
    return any(f"{p}%" in n for p in range(int(truth["pct"]) - 3, int(truth["pct"]) + 4))


def case_priciest_model(cur):
    cur.execute(f"""
        select tc.model, {ui_app.queries._cost_sql()} c
        from token_counters tc
        join raw_data r on r.id = tc.raw_id
                       and split_part(r.path,'?',1) = '/v1/messages'
        group by 1 order by 2 desc limit 1
    """)
    m, cost = cur.fetchone()
    return ({"model": m, "cost": float(cost)}, f"{m} costs the most")


def check_priciest_model(ans, truth):
    n = norm(ans)
    # "claude-opus-4-8" may be written "opus 4.8" or "Opus"
    stem = truth["model"].replace("claude-", "").replace("-", " ")
    return truth["model"].lower() in n or stem.lower() in n or stem.split()[0] in n


def case_sessions_without_ticket(cur):
    cur.execute("""
        select count(*) from sessions s
        where coalesce(jsonb_array_length(s.task_ids->'ticket_correlator_llm'), 0) = 0
    """)
    n = cur.fetchone()[0]
    return ({"n": n}, f"{n} sessions have no ticket")


def check_sessions_without_ticket(ans, truth):
    n = norm(ans)
    return any(v.lower() in n for v in int_variants(truth["n"]))


def case_most_expensive_session(cur):
    cur.execute(f"""
        select tc.session_id, {ui_app.queries._cost_sql()} c
        from token_counters tc
        join raw_data r on r.id = tc.raw_id
                       and split_part(r.path,'?',1) = '/v1/messages'
        group by 1 order by 2 desc limit 1
    """)
    sid, cost = cur.fetchone()
    return ({"sid": sid, "cost": float(cost)},
            f"the priciest session is {sid[:8]} at ${float(cost):,.2f}")


def check_most_expensive_session(ans, truth):
    n = norm(ans)
    return truth["sid"][:8].lower() in n or any(v in n for v in money_variants(truth["cost"]))


CASES = [
    ("which account had the highest spend this month?", case_top_spender_this_month, check_top_spender),
    ("which type of activity did we spend the most money on?", case_top_activity, check_top_activity),
    ("what share of our spend is autonomous agents rather than people?", case_autonomy_share, check_autonomy),
    ("which model costs us the most?", case_priciest_model, check_priciest_model),
    ("how many sessions have no ticket attributed to them?", case_sessions_without_ticket, check_sessions_without_ticket),
    ("what is the single most expensive session?", case_most_expensive_session, check_most_expensive_session),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="run against captured traffic")
    ap.add_argument("--only", type=int, help="run one case by index")
    args = ap.parse_args()

    dsn = os.environ["UI_READONLY_DSN"]
    if not args.live:
        dsn = re.sub(r"dbname=\S+", "dbname=finops_demo", dsn)
    corpus = "live" if args.live else "demo"

    # answer_question reaches for the Flask session (corpus) and for g
    # (connection pooling), so it needs a request context even though no HTTP
    # request is involved. Pinning both DSN and corpus keeps the eval
    # independent of cookie state.
    ui_app.readonly_dsn = lambda: dsn
    ui_app.use_demo = lambda: not args.live

    print(f"corpus: {corpus} ({dsn.split('dbname=')[1].split()[0]})\n")
    passed, failed = 0, []
    with ui_app.app.test_request_context(), psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cases = enumerate(CASES)
        for i, (question, truth_fn, check_fn) in cases:
            if args.only is not None and i != args.only:
                continue
            truth, summary = truth_fn(cur)
            if truth is None:
                print(f"[skip] {question}\n       ({summary})")
                continue
            t0 = time.time()
            res = ui_app.answer_question(question)
            dt = time.time() - t0
            ans = res.get("answer") or ""
            err = res.get("error")
            ok = bool(ans) and check_fn(ans, truth)
            print(f"[{'PASS' if ok else 'FAIL'}] {question}   ({dt:.0f}s)")
            print(f"       expected: {summary}")
            print(f"       answer:   {(ans or err)[:190]}")
            if not ok:
                failed.append(question)
                if res.get("sql"):
                    print(f"       sql:      {' '.join(res['sql'].split())[:190]}")
            else:
                passed += 1
            print()

    print(f"{passed} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
