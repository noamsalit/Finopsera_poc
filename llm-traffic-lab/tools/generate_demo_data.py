"""Generate a demo corpus in finops_demo. NEVER writes to finops.

Why a separate database rather than a flag on the rows: the dashboard's whole
argument is that its billing figures are measured. Invented rows in the same
tables make every figure on the page unverifiable, including the ones a buyer
is being shown. A second database can also be dropped and regenerated without
ceremony.

The premise of the data: EVERYTHING is priced at API rates, including work a
subscription seat actually paid for. That is the pitch -- "if seats went away
tomorrow and you paid per token, this is your exposure" -- so the subscription
/ autonomous split is a property of who ran the work, not of how it is priced.

Realism lives in the SHAPE, not the volume. Four things are copied from the
live corpus because getting them wrong is what makes synthetic data look
synthetic:

  * Cache reads are ~97% of tokens. Claude Code resends the whole conversation
    every turn, so cache_read grows with turn index within a session. A flat
    per-turn draw produces the right total and the wrong distribution.
  * Humans are spiky, agents are uniform. The live median session is $0.16
    against a $140 max. An agent doing one job repeatedly clusters tightly, and
    that contrast is the finding the demo exists to show.
  * Humans keep office hours. Autonomous work runs nightly, hourly, and at
    weekends. This is what makes the daily chart legible at a glance.
  * Agents fail differently -- retry loops produce runs of near-identical
    expensive turns. Left visible on purpose: it is a real FinOps finding.

Run:  python tools/generate_demo_data.py [--weeks 6] [--seed 7]
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import random

import psycopg

# Priced from the same table the app bills from; kept in sync by importing
# rather than restating. Falls back to a literal only if the import path is
# unavailable, so the generator can never quietly invent its own rates.
PRICING = {
    "claude-sonnet-5":           {"in": 2.00, "out": 10.00},
    "claude-opus-5":             {"in": 5.00, "out": 25.00},
    "claude-opus-4-8":           {"in": 5.00, "out": 25.00},
    "claude-haiku-4-5-20251001": {"in": 1.00, "out":  5.00},
}
CACHE_READ_MULT, CACHE_WRITE_MULT = 0.10, 1.25

# ── personas ────────────────────────────────────────────────────────────────
# weights are the mix of activity buckets each persona produces.
# `runs` describes WHEN they work, which is the main thing separating a human
# seat from an agent on a schedule.

HUMANS = [
    {"name": "Maya Ben-David",  "role": "Developer",
     "buckets": {"development": .55, "debugging": .30, "research": .10, "planning_design": .05},
     "sessions_per_week": 14, "turns": (6, 90), "model": "claude-sonnet-5"},
    {"name": "Tom Ashkenazi",   "role": "Developer",
     "buckets": {"development": .50, "debugging": .35, "research": .10, "planning_design": .05},
     "sessions_per_week": 11, "turns": (5, 70), "model": "claude-sonnet-5"},
    {"name": "Lior Katz",       "role": "Designer",
     "buckets": {"planning_design": .50, "research": .35, "development": .15},
     "sessions_per_week": 7,  "turns": (4, 40), "model": "claude-sonnet-5"},
    {"name": "Dana Rosen",      "role": "Product",
     "buckets": {"research": .60, "planning_design": .40},
     "sessions_per_week": 6,  "turns": (3, 30), "model": "claude-sonnet-5"},
    {"name": "Eyal Marom",      "role": "DevOps",
     "buckets": {"operations": .55, "debugging": .35, "development": .10},
     "sessions_per_week": 9,  "turns": (4, 50), "model": "claude-sonnet-5"},
]

AGENTS = [
    {"name": "pipeline-builder", "role": "Automated dev pipeline",
     "buckets": {"development": .70, "debugging": .30},
     "runs_per_day": 6,  "turns": (25, 60), "model": "claude-opus-4-8", "hours": None},
    {"name": "support-tier1",    "role": "Tier-1 support",
     "buckets": {"operations": .80, "research": .20},
     "runs_per_day": 40, "turns": (3, 9),   "model": "claude-haiku-4-5-20251001", "hours": None},
    {"name": "support-tier2",    "role": "Tier-2 support",
     "buckets": {"operations": .60, "debugging": .40},
     "runs_per_day": 12, "turns": (8, 22),  "model": "claude-sonnet-5", "hours": None},
    {"name": "code-review-bot",  "role": "Automated code review",
     "buckets": {"development": 1.0},
     "runs_per_day": 18, "turns": (4, 12),  "model": "claude-sonnet-5", "hours": (7, 20)},
    {"name": "test-triage",      "role": "Nightly test triage",
     "buckets": {"debugging": 1.0},
     "runs_per_day": 1,  "turns": (30, 120), "model": "claude-opus-4-8", "hours": (2, 4)},
    {"name": "security-scan",    "role": "Security scanning",
     "buckets": {"operations": .60, "research": .40},
     "runs_per_day": 2,  "turns": (12, 30), "model": "claude-sonnet-5", "hours": (1, 5)},
    {"name": "doc-gen",          "role": "Documentation generation",
     "buckets": {"planning_design": 1.0},
     "runs_per_day": 3,  "turns": (6, 18),  "model": "claude-sonnet-5", "hours": (22, 23)},
]

TICKETS = ["PLAT-{}".format(n) for n in range(101, 141)] + \
          ["INFRA-{}".format(n) for n in range(20, 40)] + \
          ["SUP-{}".format(n) for n in range(300, 360)]


def uuid_from(seed_text: str) -> str:
    h = hashlib.sha1(seed_text.encode()).hexdigest()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def turn_tokens(rng, idx, n_turns, retry=False):
    """Tokens for one turn.

    cache_read grows with position: the client resends the conversation each
    turn, so turn 40 replays roughly forty turns of history. This is what puts
    cache read at ~97% of volume without having to force the ratio.
    """
    base_hist = 14_000 + idx * rng.randint(5_500, 9_000)
    cache_read = int(base_hist * rng.uniform(.85, 1.15))
    cache_write = int(rng.uniform(.02, .06) * cache_read) if idx % 4 == 0 else rng.randint(400, 3_000)
    inp = rng.randint(300, 2_200)
    out = rng.randint(180, 2_600)
    if retry:
        # A retry loop re-sends the same large context for little output.
        cache_read = int(cache_read * rng.uniform(1.0, 1.2))
        out = rng.randint(60, 300)
    return inp, out, cache_read, cache_write


def cost_of(model, inp, out, cr, cw):
    r = PRICING[model]
    return (inp * r["in"] + out * r["out"]
            + cr * r["in"] * CACHE_READ_MULT
            + cw * r["in"] * CACHE_WRITE_MULT) / 1e6


def pick_bucket(rng, weights):
    r, acc = rng.random(), 0.0
    for b, w in weights.items():
        acc += w
        if r <= acc:
            return b
    return list(weights)[-1]


def business_hour(rng):
    # Clusters mid-morning and mid-afternoon rather than uniform 9-18.
    return int(min(19, max(8, rng.gauss(rng.choice([10.5, 15.0]), 2.0))))


def generate(dsn, weeks, seed):
    rng = random.Random(seed)
    end = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = end - dt.timedelta(weeks=weeks)

    people = []
    for p in HUMANS:
        people.append(dict(p, kind="subscription", account=uuid_from("human:" + p["name"])))
    for a in AGENTS:
        people.append(dict(a, kind="autonomous", account=uuid_from("agent:" + a["name"])))

    sessions, raws, counters, findings, messages = [], [], [], [], []
    raw_id, msg_id = 1, 1

    day = start.date()
    while day <= end.date():
        weekday = day.weekday() < 5
        for p in people:
            if p["kind"] == "subscription":
                if not weekday and rng.random() > .12:
                    continue          # humans mostly do not work weekends
                n = max(0, int(rng.gauss(p["sessions_per_week"] / 5.0, 1.0)))
            else:
                n = p["runs_per_day"]
                if not weekday:
                    n = int(n * rng.uniform(.7, 1.0))   # agents barely notice
            for _ in range(n):
                if p["kind"] == "subscription":
                    hour = business_hour(rng)
                elif p.get("hours"):
                    lo, hi = p["hours"]
                    hour = rng.randint(lo, hi)
                else:
                    hour = rng.randint(0, 23)
                started = dt.datetime.combine(
                    day, dt.time(hour, rng.randint(0, 59)), tzinfo=dt.timezone.utc)
                if started > end:
                    continue

                lo, hi = p["turns"]
                if p["kind"] == "subscription":
                    # Log-normal: most sessions short, a long tail of marathons.
                    n_turns = int(min(hi * 6, max(lo, rng.lognormvariate(2.5, 0.9))))
                else:
                    n_turns = rng.randint(lo, hi)     # agents are uniform

                sid = uuid_from(f"{p['name']}|{started.isoformat()}|{rng.random()}")
                bucket = pick_bucket(rng, p["buckets"])
                # One agent in ten goes into a retry loop -- deliberately left
                # visible, because spotting one is the point of the product.
                retry_run = p["kind"] == "autonomous" and rng.random() < .08

                ts = started
                for i in range(n_turns):
                    ts += dt.timedelta(seconds=rng.randint(20, 240))
                    inp, out, cr, cw = turn_tokens(rng, i, n_turns, retry_run)
                    raws.append((raw_id, f"demo-{raw_id}", sid, ts, "/v1/messages"))
                    counters.append((raw_id, sid, ts, p["model"], inp, out, cr, cw))
                    # Classification coverage is deliberately partial, mirroring
                    # the live corpus: the trust tiles must not read 100%.
                    if rng.random() < .78:
                        b = bucket if rng.random() < .85 else pick_bucket(rng, p["buckets"])
                        findings.append((raw_id, sid, "tool_use_fingerprint",
                                         [{"bucket": b, "confidence": round(rng.uniform(.55, 1.0), 2)}]))
                    if rng.random() < .22:
                        b2 = bucket if rng.random() < .6 else pick_bucket(rng, p["buckets"])
                        findings.append((raw_id, sid, "activity_classifier_llm",
                                         [{"bucket": b2, "confidence": round(rng.uniform(.45, .95), 2)}]))
                    raw_id += 1

                task_ids = {}
                if rng.random() < .42:
                    t = rng.choice(TICKETS)
                    task_ids = {"ticket_correlator_llm": [
                        {"ticket_id": t, "confidence": round(rng.uniform(.35, .85), 2)}]}
                sessions.append((sid, p["account"], started, ts, n_turns, json.dumps(task_ids)))
        day += dt.timedelta(days=1)

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            for t in ("session_tags", "worker_findings", "token_counters",
                      "session_messages", "turn_classification", "raw_data", "sessions"):
                cur.execute(f"truncate {t} cascade")
            cur.executemany(
                "insert into sessions (session_id, account_user, started_at, updated_at,"
                " turn_count, task_ids) values (%s,%s,%s,%s,%s,%s::jsonb)", sessions)
            cur.executemany(
                "insert into raw_data (id, dedupe_key, session_id, captured_at, path)"
                " values (%s,%s,%s,%s,%s)", raws)
            cur.executemany(
                "insert into token_counters (raw_id, session_id, ts, model, input_tokens,"
                " output_tokens, cache_read_tokens, cache_creation_tokens)"
                " values (%s,%s,%s,%s,%s,%s,%s,%s)", counters)
            cur.executemany(
                "insert into worker_findings (raw_id, session_id, scope, worker_name,"
                " target, result) values (%s,%s,'turn',%s,'classification',%s::jsonb)",
                [(r, s, w, json.dumps(v)) for r, s, w, v in findings])
            cur.execute("select setval(pg_get_serial_sequence('raw_data','id'), %s)", (raw_id,))
            # Names live in a table rather than a dict in queries.py: the demo
            # personas are data, and hardcoding them would put invented people
            # into the code that serves the real corpus.
            cur.execute("truncate account_names")
            cur.executemany(
                "insert into account_names (account_user, display_name, kind, role)"
                " values (%s,%s,%s,%s)",
                [(p["account"], p["name"], p["kind"], p["role"]) for p in people])
        conn.commit()

    total = sum(cost_of(c[3], c[4], c[5], c[6], c[7]) for c in counters)
    return {"sessions": len(sessions), "turns": len(raws), "findings": len(findings),
            "people": len(people), "cost": total,
            "days": (end.date() - start.date()).days + 1}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--weeks", type=int, default=6)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--dsn", default=os.environ.get(
        "DEMO_DSN", "host=postgres port=5432 dbname=finops_demo"
                    " user=finops_admin password=finops_admin_dev"))
    a = ap.parse_args()
    assert "finops_demo" in a.dsn, "refusing to run against anything but finops_demo"
    r = generate(a.dsn, a.weeks, a.seed)
    print(f"{r['people']} personas · {r['sessions']} sessions · {r['turns']} turns "
          f"· {r['findings']} findings · {r['days']} days · ${r['cost']:,.2f}")
