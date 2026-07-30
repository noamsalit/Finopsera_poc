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
