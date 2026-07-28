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

UI_PASSWORD = os.environ["UI_PASSWORD"]
ADMIN_DSN = os.environ["UI_ADMIN_DSN"]
READONLY_DSN = os.environ["UI_READONLY_DSN"]


def admin_conn():
    if "admin" not in g:
        g.admin = psycopg.connect(ADMIN_DSN)
    return g.admin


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


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def dashboard():
    user = request.args.get("user") or None
    with admin_conn().cursor() as cur:
        data = dict(
            totals=queries.totals(cur, user),
            top_model=queries.top_model(cur, user),
            timeseries=queries.tokens_over_time(cur, user),
            users=queries.users(cur),
            sessions=queries.sessions_list(cur, user, limit=100),
            activity=queries.activity_breakdown(cur, user),
            agents=queries.agent_split(cur, user),
        )
    return render_template("dashboard.html", selected_user=user, **data)


@app.route("/tag")
@login_required
def tag_list():
    with admin_conn().cursor() as cur:
        rows = queries.untagged_sessions(cur)
    return render_template("tag_list.html", sessions=rows)


@app.route("/tag/<session_id>", methods=["GET", "POST"])
@login_required
def tag_detail(session_id):
    conn = admin_conn()
    if request.method == "POST":
        with conn.cursor() as cur:
            queries.save_tag(
                cur, session_id, session.get("tagger", "anon"),
                request.form.get("bucket") or None,
                request.form.get("task_id", "").strip(),
                request.form.get("notes", "").strip(),
            )
        conn.commit()
        return redirect(url_for("tag_list"))
    with conn.cursor() as cur:
        detail = queries.session_detail(cur, session_id)
    if detail is None:
        return "No such session", 404
    return render_template("tag_detail.html", d=detail, buckets=queries.BUCKETS)


# ---------------------------------------------------------------- chat ------

SCHEMA_SKILL = """You answer questions about a Postgres DB of captured Claude
Code traffic by writing ONE SQL SELECT query.

TABLES:
  sessions(session_id pk, account_user, started_at, updated_at, turn_count,
           classification jsonb, task_ids jsonb)
  raw_data(id pk, session_id, agent_id, captured_at, path, data jsonb, dedup_complete)
  token_counters(raw_id, session_id, agent_id, turn_index, ts, model, stop_reason,
           input_tokens, output_tokens, thinking_tokens,
           cache_read_tokens, cache_creation_tokens)
  session_messages(session_id, agent_id, position, role, content jsonb, first_seen_raw_id)
  worker_findings(raw_id, session_id, scope, worker_name, target, result jsonb)
  session_tags(session_id, activity_bucket, task_id, notes, tagged_by)
  logs(ts, level, source, event, session_id, raw_id, message, context)

CRITICAL FACTS -- ignoring these produces wrong answers:
* token_counters holds 144 rows that are NOT real turns (/v1/messages/count_tokens
  and claude.ai web calls). They are zero-token so sums are fine, but count(*)
  overcounts. For turn counts ALWAYS:
    join raw_data r on r.id = tc.raw_id
    where split_part(r.path,'?',1) = '/v1/messages'
* cache_read_tokens dwarfs everything (~1.02B vs 5.4M billable). "Billable" =
  input_tokens + output_tokens. Say which you mean.
* output_tokens INCLUDES thinking_tokens. Never add them together.
* agent_id identifies Claude Code SUB-AGENTS (web search, task agents, status
  monitors) that share one session_id. NULL means the MAIN THREAD -- a real
  value, not missing. Sub-agents are ~43% of billable tokens and run
  cache-cold. Caveat: rows deduped before agent_id was captured also have NULL
  but are genuinely unknown; those are the ones where data ? 'request' is false.
* Classification coverage differs sharply by worker: tool_use_fingerprint
  covers ~3518 turns (~54%), activity_classifier_llm only ~330 (~5%). Never
  merge them into one coverage number, and always state which worker and what
  coverage a classification answer is based on.
* worker_name 'ticket_correlator_llm' has produced ZERO findings (missing Jira
  credentials). Its absence is a config gap, not a finding.
* raw_data holds ~21k non-conversation telemetry rows. Filter by path.

RULES:
* Output ONLY the SQL. No prose, no markdown fences, no explanation.
* SELECT only. Always add a LIMIT (max 200).
"""

# Belt-and-braces only. The REAL guarantee is that this runs as finops_readonly,
# which has no write grants -- so even a query that slips past this regex cannot
# mutate anything. This check exists to fail fast with a clear message.
FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|copy)\b", re.I)


def run_readonly_sql(sql):
    if FORBIDDEN.search(sql):
        return None, "Refused: only SELECT queries are allowed."
    try:
        with psycopg.connect(READONLY_DSN) as conn, conn.cursor() as cur:
            cur.execute("set statement_timeout = '20s'")
            cur.execute(sql)
            cols = [d.name for d in cur.description] if cur.description else []
            rows = cur.fetchmany(200)
        return {"cols": cols, "rows": [[str(v) for v in r] for r in rows]}, None
    except Exception as exc:
        return None, f"Query failed: {exc}"


def ask_claude(question):
    prompt = f"{SCHEMA_SKILL}\n\nQuestion: {question}\n\nSQL:"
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
        sql = json.loads(out.stdout)["result"].strip()
    except Exception:
        return None, f"CLI returned no usable result: {out.stderr[:400] or out.stdout[:400]}"
    if sql.startswith("```"):
        sql = sql.split("\n", 1)[1] if "\n" in sql else sql
        sql = sql.rsplit("```", 1)[0]
        if sql.lstrip().startswith("sql"):
            sql = sql.lstrip()[3:]
    return sql.strip(), None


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
    sql, err = ask_claude(question)
    if err:
        return jsonify({"error": err})
    result, err = run_readonly_sql(sql)
    if err:
        return jsonify({"sql": sql, "error": err})
    return jsonify({"sql": sql, "result": result})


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
