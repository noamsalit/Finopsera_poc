"""Finops UI -- dashboard, chat, tagging. POC: hardcoded queries, no tests.
See docs/superpowers/specs/2026-07-28-finops-ui-design.md.

SECURITY (the one thing not traded away for speed):
  1. Binds 127.0.0.1 only. Port 8091 is NEVER opened in the Hetzner firewall.
     Access is via `ssh -N -L 8091:localhost:8091 root@<vm>` -- so this adds
     zero internet-facing attack surface, and the shared password sits behind
     SSH key auth rather than being the only gate.
  2. The chat page's DB connection uses the finops_readonly role. Generated
     SQL CANNOT mutate anything -- enforced by Postgres grants, not by asking
     the model nicely.
  3. App writes (tags) use a separate admin connection. The two are never
     shared, so a prompt injection in captured conversation text still can't
     reach a writable cursor.
"""
import functools
import html
import json
import os
import re
import secrets
import subprocess

import psycopg
from flask import (Flask, g, redirect, render_template, request, session,
                   url_for, jsonify)

import queries

app = Flask(__name__)
app.secret_key = os.environ.get("UI_SECRET_KEY", secrets.token_hex(32))
# Templates grey out correlations below this and name the number in the caption,
# so it comes from queries.py rather than being duplicated as a literal.
app.jinja_env.globals["correlation_min"] = queries.CORRELATION_MIN
# Direction is a property of each turn, so the template decides per row.
app.jinja_env.globals["is_rtl"] = queries.is_rtl

UI_PASSWORD = os.environ["UI_PASSWORD"]
ADMIN_DSN = os.environ["UI_ADMIN_DSN"]
READONLY_DSN = os.environ["UI_READONLY_DSN"]
# The chat queried finops unconditionally while the UI defaulted to
# finops_demo, so every question about a demo persona hit a database where that
# account does not exist and came back "no rows" -- which reads as the feature
# being broken rather than as pointing at the wrong data. Derived from the
# readonly DSN by swapping the database name so the chat keeps READ-ONLY
# credentials on both corpora; it must never inherit the admin DSN.
READONLY_DEMO_DSN = os.environ.get(
    "UI_DEMO_READONLY_DSN",
    re.sub(r"dbname=\S+", "dbname=finops_demo", READONLY_DSN))


# The demo corpus lives in its own database, never mixed into the live tables:
# the dashboard's argument is that its billing figures are measured, and
# invented rows alongside real ones make every figure unverifiable. The choice
# is sticky per browser session so it survives navigation, and every page shows
# a banner while it is on -- a demo you cannot tell from production is a
# liability, not a feature.
DEMO_DSN = os.environ.get("UI_DEMO_DSN", "")


def use_demo():
    """Demo is the DEFAULT when a demo database is configured.

    The live corpus is 79 sessions of one team's real traffic; the demo is 12
    personas and six weeks, which is what the product looks like in use. A
    visitor landing on the live one sees an empty-looking tool and draws the
    wrong conclusion about the product rather than about the data.

    Safe to default to only because the banner is unmissable and sits on every
    page — the risk of a demo default is someone mistaking generated figures
    for real ones, and that is a labelling problem, not a routing one. Explicit
    "live" in the session always wins.
    """
    if not DEMO_DSN:
        return False
    return session.get("corpus", "demo") != "live"


def readonly_dsn():
    """Read-only credentials, pointed at whichever corpus is selected."""
    return READONLY_DEMO_DSN if use_demo() else READONLY_DSN


def admin_conn():
    if "admin" not in g:
        g.admin = psycopg.connect(DEMO_DSN if use_demo() else ADMIN_DSN)
        # Persona names are data, not code: loaded per request so the demo's
        # generated people resolve without ever entering queries.py.
        with g.admin.cursor() as cur:
            queries.load_account_names(cur)
    return g.admin


# Registered here, not beside the other globals near the top: both close over
# helpers defined just above, and hoisting them crashed the app at import.
app.jinja_env.globals["use_demo"] = use_demo
app.jinja_env.globals["demo_available"] = lambda: bool(DEMO_DSN)


@app.teardown_appcontext
def _close(_exc):
    conn = g.pop("admin", None)
    if conn is not None:
        conn.close()


def login_required(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        if not session.get("ok"):
            return redirect(url_for("login", next=request.path))
        return fn(*a, **kw)
    return wrapper


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        # compare_digest: constant-time, so response timing doesn't leak how
        # many leading characters of the password were correct.
        if secrets.compare_digest(request.form.get("password", ""), UI_PASSWORD):
            session["ok"] = True
            session["tagger"] = (request.form.get("tagger") or "anon").strip()[:60]
            return redirect(request.args.get("next") or url_for("dashboard"))
        error = "Wrong password"
    return render_template("login.html", error=error)


@app.route("/corpus/<name>")
@login_required
def set_corpus(name):
    session["corpus"] = "demo" if name == "demo" else "live"
    return redirect(request.referrer or url_for("dashboard"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def dashboard():
    """Scope is a month or full history; account filters the sessions table only.

    Both live in the query string rather than the session, so a dashboard state
    is a URL someone can paste into Slack -- which is the whole point of the
    page being a demo surface.
    """
    scope = request.args.get("scope") or "all"
    account = request.args.get("account") or "All"
    with admin_conn().cursor() as cur:
        data = dict(
            months=queries.available_months(cur),
            scope_label=queries.scope_summary(cur, scope),
            budget=queries.budget_panel(cur, scope),
            daily=queries.daily_spend(cur, scope),
            activity=queries.cost_by_activity(cur, scope),
            tasks=queries.task_costs(cur, scope),
            accounts=queries.cost_by_account(cur, scope),
            dist=queries.cost_distribution(cur, scope),
            table=queries.sessions_table(cur, scope, account, limit=200),
            tokens=queries.token_vs_cost(cur, scope),
            trust=queries.trust_tiles(cur, scope),
        )
    return render_template("dashboard.html", scope=scope, account=account, **data)


@app.route("/people")
@login_required
def people():
    """Engineer-centric view: the same corpus framed around who did the work.

    Merged in from the parallel prototype that ran on 8092. It shares this
    app's auth, corpus switch and scope handling rather than duplicating them,
    which is the main reason to fold it in — two apps meant two of everything,
    and they had already started to drift.
    """
    scope = request.args.get("scope") or "all"
    with admin_conn().cursor() as cur:
        data = queries.people_metrics(cur, scope)
        months = queries.available_months(cur)
        label = queries.scope_summary(cur, scope)
    return render_template("people.html", scope=scope, months=months,
                           scope_label=label, **data)


@app.route("/person/<account>")
@login_required
def person(account):
    scope = request.args.get("scope") or "all"
    with admin_conn().cursor() as cur:
        data = queries.people_metrics(cur, scope)
        activity = queries.person_activity(cur, scope, account)
        months = queries.available_months(cur)
    who = next((p for p in data["people"] if p["account"] == account), None)
    if who is None:
        return "No such account", 404
    return render_template("person.html", scope=scope, months=months, p=who,
                           org=data["org"], activity=activity)


@app.route("/session/")
@login_required
def session_latest():
    """The Session nav tab needs a target before a session is chosen. Land on the
    most expensive one: it is the session anybody demoing this would open first,
    and it is the one that exercises every edge case the layout has to hold."""
    with admin_conn().cursor() as cur:
        cur.execute(f"""
            select tc.session_id
            from token_counters tc
            join raw_data r on r.id = tc.raw_id
                           and split_part(r.path, '?', 1) = '/v1/messages'
            group by 1 order by {queries._cost_sql()} desc limit 1
        """)
        row = cur.fetchone()
    if not row:
        return redirect(url_for("dashboard"))
    return redirect(url_for("session_view", session_id=row[0]))


@app.route("/tag")
@login_required
def tag_list():
    """Send the tagger straight to work rather than to a menu.

    Choosing which session to tag is not a decision worth making 78 times, and
    a list of sessions would have to describe them somehow -- any description
    rich enough to choose from starts leaking what the session was about.
    """
    with admin_conn().cursor() as cur:
        q = queries.tagging_queue(cur, session.get("tagger", "anon"))
    if q["current"]:
        return redirect(url_for("tag_detail", session_id=q["current"]))
    return render_template("tag_done.html", q=q)


@app.route("/session/<session_id>")
@login_required
def session_view(session_id):
    """Dashboard's read-only session view: shows what the classifiers concluded,
    and deliberately offers NO tagging form. Tagging happens only on /tag/<id>,
    which in turn hides the classification -- so a tagger never sees the
    machine's answer before forming their own. Splitting the two views is what
    makes that separation hold; a single page with both could only ever hide
    one behind a toggle a tagger might open."""
    with admin_conn().cursor() as cur:
        detail = queries.session_detail(cur, session_id)
        if detail is None:
            return "No such session", 404
        costs = queries.session_turn_costs(cur, session_id)
        texts = queries.session_top_turns(cur, session_id,
                                          [t["raw_id"] for t in costs["top"]])
        inferred = queries.session_inferred(cur, session_id)
        all_spend = queries.budget_panel(cur, "all")["total"]
    return render_template("session_view.html", d=detail, costs=costs,
                           texts=texts, inf=inferred, all_spend=all_spend)


@app.route("/tag/<session_id>", methods=["GET", "POST"])
@login_required
def tag_detail(session_id):
    """The tagging view. It shows NO model output -- no cost, no model name, no
    classifier verdict, no correlated ticket -- and says so on the page.

    Taggers produce the ground truth these classifiers will be judged against.
    Showing them the machine's answer first would anchor the judgement and
    quietly convert an independent label into agreement with the model, which
    is worth nothing as evaluation data.
    """
    tagger = session.get("tagger", "anon")
    conn = admin_conn()

    if request.method == "POST":
        bucket = request.form.get("bucket") or None
        if not bucket and request.form.get("action") != "skip":
            # Saving with no bucket is a slip, not an opinion. "Can't tell" is
            # on the rail for the genuine case and is stored as a real value.
            return redirect(url_for("tag_detail", session_id=session_id, err="bucket"))
        with conn.cursor() as cur:
            if request.form.get("action") != "skip":
                queries.save_tag_full(
                    cur, session_id, tagger, bucket,
                    request.form.get("task_id", "").strip(),
                    request.form.get("confidence") or None,
                    request.form.get("notes", "").strip(),
                    request.form.get("flagged") == "1",
                )
            q = queries.tagging_queue(cur, tagger, session_id)
        conn.commit()
        nxt = q["next"]
        return redirect(url_for("tag_detail", session_id=nxt) if nxt
                        else url_for("tag_list"))

    with conn.cursor() as cur:
        cur.execute("select session_id, account_user, started_at, updated_at, turn_count "
                    "from sessions where session_id = %s", (session_id,))
        row = cur.fetchone()
        if row is None:
            return "No such session", 404
        mode = request.args.get("mode", "first")
        meta = {"session_id": row[0], "user_name": queries.display_user(row[1]),
                "started": row[2], "updated": row[3], "turns": row[4] or 0,
                "duration": queries._humanise_span(row[2], row[3])}
        turns = queries.tagging_transcript(cur, session_id, mode)
        q = queries.tagging_queue(cur, tagger, session_id)
        cur.execute("""select activity_bucket, task_id, confidence, notes, flagged
                       from session_tags where session_id = %s and tagged_by = %s""",
                    (session_id, tagger))
        mine = cur.fetchone()
    existing = ({"bucket": mine[0], "task_id": mine[1], "confidence": mine[2],
                 "notes": mine[3], "flagged": mine[4]} if mine else {})
    return render_template("tag_detail.html", d=meta, turns=turns, q=q, mode=mode,
                           buckets=queries.TAG_BUCKETS,
                           confidences=queries.TAG_CONFIDENCE,
                           tickets=queries.jira_recent_tickets(),
                           existing=existing, err=request.args.get("err"))


# ---------------------------------------------------------------- chat ------

def live_context(cur):
    """Facts about the corpus, measured now rather than written down.

    The previous prompt carried hand-typed figures -- "144 non-turn rows",
    "~3518 classified turns (54%)", "ticket_correlator_llm has produced ZERO
    findings". Every one had drifted, and two were flatly wrong by the time
    anyone read them. A prompt that asserts stale numbers teaches the model to
    answer from the prompt instead of from the database, which is the exact
    failure this section exists to prevent.
    """
    def one(sql, default=0):
        try:
            cur.execute(sql)
            r = cur.fetchone()
            return r[0] if r and r[0] is not None else default
        except Exception:
            cur.connection.rollback()
            return default

    turns = one("select count(*) from raw_data where split_part(path,'?',1)='/v1/messages'")
    sessions = one("select count(*) from sessions")
    tagged = one("select count(distinct session_id) from session_tags")
    lo = one("select min(started_at)::date::text from sessions", "?")
    hi = one("select max(started_at)::date::text from sessions", "?")

    cur.execute("""select worker_name, count(*) from worker_findings
                   where target='classification' group by 1 order by 2 desc""")
    workers = cur.fetchall()
    cur.execute("""select tc.model, count(*) from token_counters tc
                   join raw_data r on r.id=tc.raw_id
                    and split_part(r.path,'?',1)='/v1/messages'
                   group by 1 order by 2 desc""")
    models = cur.fetchall()
    cur.execute("select display_name, kind, coalesce(role,'') from account_names order by 1")
    people = cur.fetchall()

    lines = [
        f"* Sessions: {sessions:,}. Real conversation turns: {turns:,}. "
        f"Date range: {lo} to {hi}.",
        f"* Human ground-truth tags: {tagged} session(s). If that is 0, NOTHING "
        f"has been verified by a person and every activity label is a guess.",
    ]
    if workers:
        lines.append("* Classification coverage, per worker (turns): " +
                     ", ".join(f"{w} {n:,} ({100.0*n/turns:.0f}% of turns)"
                               for w, n in workers) + ".")
    else:
        lines.append("* No classification findings exist at all in this corpus.")
    if models:
        lines.append("* Models present: " + ", ".join(f"{m} ({n:,} turns)" for m, n in models) + ".")
    if people:
        lines.append("* account_names maps sessions.account_user to real names. "
                     "ALWAYS join it for any question about who or which agent. "
                     "Present: " + "; ".join(f"{n} ({k}{', ' + r if r else ''})"
                                             for n, k, r in people) + ".")
    else:
        lines.append("* account_names is EMPTY in this corpus, so account_user "
                     "is an opaque uuid. Do not invent names for it.")
    return "\n".join(lines)


SCHEMA_SKILL_TEMPLATE = """You are the query engine behind FinopsEra Hub, an
internal tool that measures what a team spends on AI coding assistants. It
captures Claude Code traffic through a proxy and stores every turn in Postgres.

The person asking works at the company whose traffic this is. They want a real
answer about their own data, not a lecture. Your ONLY job right now is to write
ONE Postgres SELECT that retrieves what is needed to answer them. Someone else
turns your rows into prose afterwards.

The single worst outcome is a query that runs, returns nothing, and looks like
a fact. If a question cannot be answered from these tables, write a query that
returns the closest thing that CAN be answered rather than one that returns
zero rows.

TABLES
  sessions(session_id pk, account_user, started_at, updated_at, turn_count,
           classification jsonb, task_ids jsonb)
  account_names(account_user pk, display_name, kind, role)
      kind is 'subscription' (a person) or 'autonomous' (an agent).
  raw_data(id pk, session_id, agent_id, captured_at, path, data jsonb)
  token_counters(raw_id, session_id, agent_id, turn_index, ts, model, stop_reason,
           input_tokens, output_tokens, thinking_tokens,
           cache_read_tokens, cache_creation_tokens)
  session_messages(session_id, agent_id, position, role, content jsonb,
           first_seen_raw_id)
  worker_findings(raw_id, session_id, scope, worker_name, target, result jsonb)
  session_tags(session_id, activity_bucket, task_id, confidence, notes, tagged_by)
  logs(ts, level, source, event, session_id, raw_id, message, context)

THIS CORPUS, RIGHT NOW
{FACTS}

RULES THAT CHANGE ANSWERS
* A "turn" is a row in raw_data where split_part(path,'?',1) = '/v1/messages'.
  Everything else is telemetry. token_counters also carries count_tokens rows,
  so ALWAYS join raw_data and filter the path before counting turns.
* sessions.classification is ALWAYS NULL and sessions.task_ids is usually
  empty. Never answer an activity question from the sessions table -- it
  returns 0 rows and looks like a real answer. Activity lives in
  worker_findings, one row per TURN:
      select (select e->>'bucket' from jsonb_array_elements(wf.result) e
               order by (e->>'confidence')::float desc limit 1) bucket,
             count(*)
      from worker_findings wf
      where wf.worker_name = 'tool_use_fingerprint' and wf.target='classification'
      group by 1
  Buckets: development, debugging, research, planning_design, operations,
  unclassified. A session spans several, so it has no single bucket.
* Ticket attribution lives in sessions.task_ids ->'ticket_correlator_llm',
  an array of {{"ticket_id","confidence"}}. Most sessions have none.
* output_tokens INCLUDES thinking_tokens. Never add them together.
* cache_read_tokens dwarfs every other count. Say which measure you used.
* agent_id NULL means the MAIN THREAD, which is a real value and not missing.
  Non-null identifies a Claude Code sub-agent sharing the session id.
* Human labels are in session_tags. If someone asks what work REALLY was, that
  is the only non-inferred source.

COST -- USE THIS EXPRESSION VERBATIM. Do not write your own pricing.
There is no cost column: dollars come from token counts and per-model rates.
Inventing rates produces numbers that disagree with every other page in this
app, which is worse than no answer.

{COST_SQL}

Use it with the real-turns join:

    from token_counters tc
    join raw_data r on r.id = tc.raw_id
                   and split_part(r.path, '?', 1) = '/v1/messages'

WORKED SHAPES
* "who spends the most" -> join sessions to account_names, group by
  display_name, order by the cost expression desc.
* "how much on debugging" -> join turn cost to worker_findings on raw_id,
  group by bucket. State the coverage figure from THIS CORPUS above.
* "how many sessions last week" -> filter sessions.started_at, count(*).

RULES
* Output ONLY the SQL. No prose, no markdown fences, no explanation.
* SELECT only. Always add a LIMIT (max 200).
* Any question about cost, spend, dollars or price MUST use the COST
  expression above, unchanged.
"""


def schema_skill(cur):
    return (SCHEMA_SKILL_TEMPLATE
            .replace("{COST_SQL}", "    " + queries._cost_sql())
            .replace("{FACTS}", live_context(cur)))

# Belt-and-braces only. The REAL guarantee is that this runs as finops_readonly,
# which has no write grants -- so even a query that slips past this regex cannot
# mutate anything. This check exists to fail fast with a clear message.
FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|copy)\b", re.I)


def run_readonly_sql(sql):
    if FORBIDDEN.search(sql):
        return None, "Refused: only SELECT queries are allowed."
    try:
        with psycopg.connect(readonly_dsn()) as conn, conn.cursor() as cur:
            cur.execute("set statement_timeout = '20s'")
            cur.execute(sql)
            cols = [d.name for d in cur.description] if cur.description else []
            rows = cur.fetchmany(200)
        return {"cols": cols, "rows": [[str(v) for v in r] for r in rows]}, None
    except Exception as exc:
        return None, f"Query failed: {exc}"


def _claude(prompt):
    """One CLI round trip. Returns the model's text, or None."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN")}
    # Prompt on STDIN, not argv -- argv raises `[Errno 7] Argument list too
    # long` past ARG_MAX (~128KB). The schema block below is already sizeable
    # and a long question would push it over.
    out = subprocess.run(
        ["claude", "-p", "--output-format", "json"],
        input=prompt, env=env, capture_output=True, text=True, timeout=120,
    )
    try:
        return json.loads(out.stdout)["result"].strip(), None
    except Exception:
        return None, f"CLI returned no usable result: {out.stderr[:400] or out.stdout[:400]}"


def _strip_fences(text):
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text
        text = text.rsplit("```", 1)[0]
        if text.lstrip().startswith("sql"):
            text = text.lstrip()[3:]
    return text.strip()


# Tables whose contents are model output. A query that touches any of them is
# answering from inference, and the answer has to say so -- the entire design
# rests on measured and inferred never looking alike, and an answer in prose is
# the easiest place for that distinction to quietly disappear.
_INFERRED_SOURCES = ("worker_findings", "turn_classification", "task_ids",
                     "classification", "session_tags")


def classify_provenance(sql):
    """-> 'inferred' | 'measured', from what the query actually reads."""
    low = (sql or "").lower()
    return "inferred" if any(t in low for t in _INFERRED_SOURCES) else "measured"


def reliability_note(cur):
    """The reasons an inferred answer cannot be trusted yet, with live numbers.

    Computed rather than hardcoded: the whole point is that these figures move
    as tagging progresses, and a stale "21%" in the copy would itself become a
    thing the page asserts without checking.
    """
    trust = queries.trust_tiles(cur, "all")
    activity = queries.cost_by_activity(cur, "all")
    return {
        "agreement": trust["agreement_pct"],
        "agree": trust["agree"], "both": trust["both"],
        "gap_pct": activity["gap_pct"],
        "tagged": trust["tagged"], "sessions": trust["sessions"],
        # Below this, an inferred answer is not worth stating as a number.
        # Zero human labels means nothing has ever checked the classifiers.
        "answerable": trust["tagged"] > 0,
    }


def answer_question(question):
    """Two round trips: question -> SQL, then SQL + rows -> prose.

    The second call is the point. A result grid answers "what rows match" but
    not "how many sessions were development work yesterday" -- the user still
    has to read the grid and do the interpreting. Feeding the rows back lets
    the model state the answer, and lets it say when the rows do not actually
    support one. Costs ~2x latency, which is why the UI warns about it.
    """
    # The schema prompt is built per request so its facts come from the corpus
    # actually being queried -- demo and live differ by 40x in size and one has
    # no account_names at all.
    with psycopg.connect(readonly_dsn()) as c, c.cursor() as cur:
        skill = schema_skill(cur)

    sql, err = _claude(f"{skill}\n\nQuestion: {question}\n\nSQL:")
    if err:
        return {"error": err}
    sql = _strip_fences(sql)

    result, err = run_readonly_sql(sql)
    if err:
        return {"sql": sql, "error": err}

    rows_text = json.dumps(result["rows"][:100])
    answer, err = _claude(
        "You asked a database a question on the user's behalf and got results "
        "back. Answer the user's question in plain English, in 1-3 sentences.\n\n"
        f"Question: {question}\n"
        f"SQL run: {sql}\n"
        f"Columns: {json.dumps(result['cols'])}\n"
        f"Rows (up to 100): {rows_text}\n\n"
        "Rules:\n"
        "* Quote the actual numbers from the rows. Do not invent any.\n"
        "* If there are NO rows, do not just say the query returned nothing. Say "
        "what that means about the data: the thing genuinely did not occur in "
        "this period, or the table that would record it is empty, or the "
        "question needs data this system does not capture. Name which.\n"
        "* Mention a caveat ONLY when it changes how the number should be read "
        "(e.g. classification covers a small share of turns).\n"
        "* No preamble, no markdown headers, no restating the question.\n"
        "* If the question asks what KIND of work the spend went on, or which "
        "ticket it belongs to, the underlying labels are model guesses that no "
        "human has ever checked. Give the figures, but open by saying plainly "
        "that they are not reliable enough to repeat as fact. Do not hedge in "
        "a footnote -- say it first."
    )
    if err:
        return {"sql": sql, "result": result, "error": err}

    provenance = classify_provenance(sql)
    note = None
    if provenance == "inferred":
        with admin_conn().cursor() as cur:
            note = reliability_note(cur)
    return {"sql": sql, "result": result, "answer": answer,
            "provenance": provenance, "reliability": note}


@app.route("/chat")
@login_required
def chat():
    return render_template("chat.html")


@app.route("/chat/ask", methods=["POST"])
@login_required
def chat_ask():
    question = (request.json or {}).get("question", "").strip()
    if not question:
        return jsonify({"error": "empty question"})
    return jsonify(answer_question(question))


@app.template_filter("money")
def _money(v):
    """$0.0004 -> "$0.0004"; $338.15 -> "$338.15"; $99662 -> "$99,662".

    Sub-cent values keep four decimals instead of rounding to $0.00: 14 of 78
    sessions round to zero, and printing "$0.00" for a session that did cost
    something is the kind of small lie that makes a finance page untrustworthy.
    """
    if v is None:
        return "—"
    v = float(v)
    if v and abs(v) < 0.01:
        return "${:,.4f}".format(v)
    if abs(v) >= 10000:
        return "${:,.0f}".format(v)
    return "${:,.2f}".format(v)


@app.template_filter("pct")
def _pct(v, places=None):
    if v is None:
        return "—"
    v = float(v)
    if places is not None:
        return "{:.{p}f}%".format(v, p=places)
    # Two places below 1%, not below 0.1%. Spend against a $100k budget lives
    # entirely in this range -- at one decimal the panel reads "0.4%" and every
    # activity row collapses to "0.1%", losing the comparison the card exists
    # to make. The handover's own figures ("0.34%") assume two places here.
    return ("{:.2f}%" if v < 1 else "{:.1f}%").format(v)


@app.template_filter("num")
def fmt_exact(v):
    """Comma-grouped, exact. Used wherever the figure IS the evidence.

    The abbreviating filter below is fine for prose, but "3.03k turns" in a
    table beside a dollar amount reads as an estimate, and the whole design
    rests on measured figures looking measured. The handover specifies exact
    counts throughout -- 3,033 turns, 1,073,732,915 tokens.
    """
    return "—" if v is None else "{:,}".format(int(v))


@app.template_filter("n")
def fmt_num(v):
    if v is None:
        return "-"
    v = int(v)
    for unit, div in (("B", 1_000_000_000), ("M", 1_000_000), ("k", 1_000)):
        if abs(v) >= div:
            return f"{v/div:.2f}".rstrip("0").rstrip(".") + unit
    return str(v)


if __name__ == "__main__":
    # 0.0.0.0 is correct HERE and is not a weakening: this binds inside the
    # container's own network namespace, which is not reachable from anywhere
    # except via Docker's port mapping. The localhost restriction is enforced
    # one level up, by `127.0.0.1:8091:8091` in docker-compose.ui.yml -- that
    # is what actually keeps this off the VM's public interface.
    # Binding 127.0.0.1 here instead makes the app unreachable through the
    # port mapping entirely (the container's loopback is not the host's), so
    # it looks like a security win while simply breaking the service.
    app.run(host="0.0.0.0", port=8091)
