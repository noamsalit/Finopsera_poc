"""Minimal POC smoke tests for the Finops UI.

Scope is deliberately small: the security gates, and the one query rule that
is easy to silently break. Not a full suite -- see the design doc's POC-mode
note.

Run:  ui/tests/run.sh
"""
import os

import psycopg
import pytest

import app as ui_app
import queries

TEST_DSN = os.environ["UI_ADMIN_DSN"]
LIVE_READONLY_DSN = os.environ.get("LIVE_READONLY_DSN", "")

PAGES = ["/", "/chat", "/tag"]


@pytest.fixture()
def client():
    ui_app.app.config.update(TESTING=True, SECRET_KEY="test")
    with ui_app.app.test_client() as c:
        yield c


@pytest.fixture()
def auth(client):
    client.post("/login", data={"password": os.environ["UI_PASSWORD"], "tagger": "tester"})
    return client


@pytest.fixture()
def db():
    conn = psycopg.connect(TEST_DSN)
    with conn.cursor() as cur:
        # Two turns for one session: one real /v1/messages, one count_tokens.
        # Both get a token_counters row -- exactly the shape that made the live
        # table overcount by 144 rows.
        cur.execute("delete from session_tags")
        cur.execute("delete from token_counters")
        cur.execute("delete from worker_findings")
        cur.execute("delete from raw_data")
        cur.execute("delete from sessions")
        cur.execute("insert into sessions (session_id, account_user) values ('S1','U1')")
        for rid, path in ((1, "/v1/messages"), (2, "/v1/messages/count_tokens")):
            cur.execute(
                "insert into raw_data (id, dedupe_key, session_id, path, data, captured_at) "
                "values (%s, %s, 'S1', %s, '{}'::jsonb, now())", (rid, f"k{rid}", path))
            cur.execute(
                "insert into token_counters (raw_id, session_id, ts, model, input_tokens, "
                "output_tokens, cache_read_tokens) values (%s,'S1',now(),'claude-sonnet-5',10,5,1000)",
                (rid,))
    conn.commit()
    yield conn
    conn.close()


# --------------------------------------------------------------- security ---

@pytest.mark.parametrize("page", PAGES)
def test_pages_require_login(client, page):
    r = client.get(page)
    assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_wrong_password_rejected(client):
    r = client.post("/login", data={"password": "nope", "tagger": "x"})
    assert b"Wrong password" in r.data
    assert client.get("/").status_code == 302  # still locked out


def test_login_grants_access(auth):
    assert auth.get("/").status_code == 200


@pytest.mark.skipif(not LIVE_READONLY_DSN, reason="LIVE_READONLY_DSN not set")
@pytest.mark.parametrize("sql", [
    "insert into session_tags (session_id, tagged_by) values ('a','b')",
    "update sessions set turn_count = 0",
    "drop table session_tags",
])
def test_chat_role_cannot_write(sql):
    """The load-bearing guarantee: the chat's SQL runs as finops_readonly, so
    Postgres refuses mutations regardless of what the model generates.

    The SELECT below is not filler -- an earlier version of this check passed
    only because the DSN's password was wrong and the connection failed
    outright. A blocked write means nothing unless reads actually work."""
    with psycopg.connect(LIVE_READONLY_DSN) as c, c.cursor() as cur:
        cur.execute("select 1")
        assert cur.fetchone()[0] == 1
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with psycopg.connect(LIVE_READONLY_DSN) as c, c.cursor() as cur:
            cur.execute(sql)


@pytest.mark.parametrize("sql", [
    "insert into sessions values ('x')",
    "DROP TABLE sessions",
    "update sessions set turn_count=1",
])
def test_forbidden_regex_rejects_mutations(sql):
    result, err = ui_app.run_readonly_sql(sql)
    assert result is None and "only SELECT" in err


# ----------------------------------------------------------------- queries ---

def test_turn_counts_exclude_count_tokens(db):
    """The single easiest bug to reintroduce. token_counters holds rows for
    /v1/messages/count_tokens which are NOT real turns; without the path
    filter, turn counts silently overcount (144 rows on the live DB)."""
    with db.cursor() as cur:
        t = queries.totals(cur)
    assert t["turns"] == 1, "count_tokens row must not be counted as a turn"
    assert t["billable"] == 15


def test_cache_ratio_computed(db):
    with db.cursor() as cur:
        t = queries.totals(cur)
    assert t["cache_read"] == 1000
    assert t["cache_ratio"] == round(1000 / 15, 1)


def test_activity_coverage_uses_real_denominator(db):
    """The coverage badge must report the true denominator -- a hardcoded
    string would let a 1% sample render as if it were the population."""
    with db.cursor() as cur:
        a = queries.activity_breakdown(cur)
    assert a["total"] == 1        # real turns only, not the count_tokens row
    assert a["classified"] == 0
    assert a["pct"] == 0


def test_save_tag_roundtrip_and_update(db):
    with db.cursor() as cur:
        queries.save_tag(cur, "S1", "tester", "development", "PROJ-1", "note")
        db.commit()
        d = queries.session_detail(cur, "S1")
        assert d["tags"][0]["bucket"] == "development"
        # re-saving updates that tagger's own row rather than duplicating
        queries.save_tag(cur, "S1", "tester", "debugging", "PROJ-2", "")
        db.commit()
        d = queries.session_detail(cur, "S1")
    assert len(d["tags"]) == 1
    assert d["tags"][0]["bucket"] == "debugging"


def test_two_taggers_both_persist(db):
    """Multiple taggers per session is the point -- inter-rater disagreement is
    the signal that tells you whether the taxonomy is reliably applicable."""
    with db.cursor() as cur:
        queries.save_tag(cur, "S1", "alice", "research", None, None)
        queries.save_tag(cur, "S1", "bob", "debugging", None, None)
        db.commit()
        d = queries.session_detail(cur, "S1")
    assert {t["tagged_by"] for t in d["tags"]} == {"alice", "bob"}


# ----------------------------------------------------- design-port queries ---
# These four guard bugs that were live during the port and produced
# plausible-looking wrong output rather than an error.

def _classify(cur, raw_id, worker, entries):
    """Insert a classification finding. `entries` is [(bucket, confidence)]."""
    import json
    cur.execute(
        "insert into worker_findings (raw_id, session_id, scope, worker_name, target, result) "
        "values (%s,'S1','turn',%s,'classification',%s::jsonb)",
        (raw_id, worker, json.dumps([{"bucket": b, "confidence": c} for b, c in entries])))


def test_session_bucket_is_the_mode_not_the_alphabetical_max(db):
    """A session's label must be the bucket covering most turns.

    The first implementation used `max(bucket)`, which is an ALPHABETICAL max.
    "unclassified" sorts after every real bucket, so every session in the table
    was labelled "unclassified" -- with a confident 1.00 beside it, because the
    fingerprint emits unclassified at confidence 1.0 when it cannot tell.
    """
    with db.cursor() as cur:
        cur.execute("insert into raw_data (id, dedupe_key, session_id, path, data, captured_at) "
                    "values (3,'k3','S1','/v1/messages','{}'::jsonb, now())")
        _classify(cur, 1, "tool_use_fingerprint", [("development", 0.6)])
        _classify(cur, 3, "tool_use_fingerprint", [("development", 0.6)])
        _classify(cur, 2, "tool_use_fingerprint", [("unclassified", 1.0)])
        db.commit()
        rows = queries.sessions_table(cur, "all", "All")["rows"]
    assert rows and rows[0]["activity"] == "development", (
        "two development turns must outweigh one unclassified turn")


def test_agreement_excludes_mutual_unclassified(db):
    """Both workers saying "unclassified" is not agreement about the work.

    Counting it inflates the trust tile from 22% to 70% -- the tile exists to
    say the inferred data is unreliable, so the flattering number defeats it.
    """
    with db.cursor() as cur:
        _classify(cur, 1, "tool_use_fingerprint", [("unclassified", 1.0)])
        _classify(cur, 1, "activity_classifier_llm", [("unclassified", 1.0)])
        db.commit()
        t = queries.trust_tiles(cur, "all")
    assert t["both"] == 0, "a mutually-unclassified turn is not a comparison"
    assert t["agreement_pct"] is None


def test_absent_classification_is_not_folded_into_unclassified(db):
    """"No classifier ran" and "a classifier could not tell" are different
    claims, and merging them would understate the coverage gap."""
    with db.cursor() as cur:
        # A SECOND real turn. The fixture's raw_id=2 is a count_tokens call,
        # which cost_by_activity excludes by design, so it cannot stand in for
        # an unclassified turn here.
        cur.execute("insert into raw_data (id, dedupe_key, session_id, path, data, captured_at) "
                    "values (4,'k4','S1','/v1/messages','{}'::jsonb, now())")
        cur.execute("insert into token_counters (raw_id, session_id, ts, model, input_tokens, "
                    "output_tokens, cache_read_tokens) "
                    "values (4,'S1',now(),'claude-sonnet-5',10,5,1000)")
        _classify(cur, 1, "tool_use_fingerprint", [("unclassified", 1.0)])
        db.commit()
        buckets = {r["bucket"] for r in queries.cost_by_activity(cur, "all")["rows"]}
    assert queries.GAP_UNCLASSIFIED in buckets, "turn 1 was labelled unclassified"
    assert queries.GAP_NOT_RUN in buckets, "turn 4 has no classification and must stay separate"


def test_sub_cent_costs_do_not_render_as_zero(client):
    """14 of 78 sessions round to $0.00 at two decimals. Printing "$0.00" for a
    session that did cost money is the kind of quiet lie that makes a finance
    page untrustworthy."""
    money = ui_app.app.jinja_env.filters["money"]
    assert money(0.0004) == "$0.0004"
    assert money(0) == "$0.0000" or money(0) == "$0.00"
    assert money(140.8578) == "$140.86"
    assert money(99641.5) == "$99,642"


# ----------------------------------------------------------------- chat ------
# Fast checks on the plumbing only. Whether the agent ANSWERS well is a
# different question and costs two model round trips per case, so it lives in
# tests/eval_chat.py and is run deliberately.

def test_chat_follows_the_selected_corpus(client):
    """The chat queried finops unconditionally while the UI defaulted to
    finops_demo, so every question about a demo persona hit a database where
    that account does not exist and came back empty -- which reads as the
    feature being broken rather than as pointing at the wrong data."""
    with ui_app.app.test_request_context():
        from flask import session as flask_session
        flask_session["corpus"] = "live"
        live = ui_app.readonly_dsn()
        flask_session["corpus"] = "demo"
        demo = ui_app.readonly_dsn()
    assert "dbname=finops " in live or live.endswith("dbname=finops")
    assert "finops_demo" in demo
    assert live != demo, "the two corpora must not resolve to one database"


def test_chat_never_uses_admin_credentials(client):
    """Read-only is enforced by Postgres grants; the point of this test is that
    the chat cannot quietly stop asking for them. Both corpus DSNs must carry
    the readonly role, never finops_admin."""
    with ui_app.app.test_request_context():
        from flask import session as flask_session
        for corpus in ("live", "demo"):
            flask_session["corpus"] = corpus
            dsn = ui_app.readonly_dsn()
            assert "finops_readonly" in dsn, f"{corpus} DSN is not the readonly role"
            assert "finops_admin" not in dsn


def test_schema_prompt_is_built_from_the_database(db):
    """The prompt used to carry hand-typed figures that had all gone stale, two
    of them flatly wrong. A prompt asserting stale numbers teaches the model to
    answer from the prompt rather than from the data."""
    with db.cursor() as cur:
        cur.execute("insert into account_names (account_user, display_name, kind, role) "
                    "values ('U1','Test Persona','autonomous','Robot') "
                    "on conflict (account_user) do nothing")
        db.commit()
        skill = ui_app.schema_skill(cur)
    assert "Test Persona" in skill, "roster must come from account_names"
    assert "cache_read_tokens * " in skill, "the canonical cost expression must be injected"
    assert "Real conversation turns:" in skill
    # The figures that rotted last time must not be back as literals.
    for stale in ("~3518", "144 rows", "has produced ZERO findings"):
        assert stale not in skill, f"hardcoded stale fact reintroduced: {stale}"


def test_schema_prompt_says_when_nothing_is_verified(db):
    """Zero human tags is the single most important caveat on any activity
    answer, so the prompt has to state it rather than leave the model to
    discover it."""
    with db.cursor() as cur:
        cur.execute("delete from session_tags")
        db.commit()
        skill = ui_app.schema_skill(cur)
    assert "0 session(s)" in skill and "every activity label is a guess" in skill


def test_mutations_are_refused_before_reaching_the_database(client):
    for sql in ("delete from sessions",
                "update sessions set turn_count = 0",
                "drop table sessions",
                "select 1; delete from sessions"):
        out, err = ui_app.run_readonly_sql(sql)
        assert out is None and "Refused" in err, f"not refused: {sql}"
