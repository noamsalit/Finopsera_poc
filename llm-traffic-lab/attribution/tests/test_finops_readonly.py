import psycopg
import pytest

READONLY_DSN = "host=localhost port=5432 dbname=finops user=finops_readonly password=finops_readonly_dev connect_timeout=3"
ADMIN_DSN = "host=localhost port=5432 dbname=finops user=finops_admin password=finops_admin_dev connect_timeout=3"


@pytest.fixture()
def both_reachable():
    try:
        psycopg.connect(READONLY_DSN).close()
        psycopg.connect(ADMIN_DSN).close()
    except Exception:
        pytest.skip("Postgres not reachable with both roles on localhost:5432 "
                     "(apply attribution/sql/003_finops_readonly_and_admin_role.sql first)")


def test_finops_readonly_can_read(both_reachable):
    with psycopg.connect(READONLY_DSN) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from sessions")
        assert cur.fetchone() is not None


def test_finops_readonly_cannot_write(both_reachable):
    with psycopg.connect(READONLY_DSN) as conn, conn.cursor() as cur:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cur.execute(
                "insert into sessions (session_id) values ('TEST-READONLY-CHECK')"
            )
        conn.rollback()


def test_finops_admin_can_write(both_reachable):
    with psycopg.connect(ADMIN_DSN) as conn, conn.cursor() as cur:
        cur.execute(
            "insert into sessions (session_id) values ('TEST-ADMIN-WRITE-CHECK') "
            "on conflict (session_id) do nothing"
        )
        conn.commit()
        cur.execute("delete from sessions where session_id = 'TEST-ADMIN-WRITE-CHECK'")
        conn.commit()


def test_finops_admin_owns_the_database_and_app_tables(both_reachable):
    # Table-level grants alone aren't enough: on Postgres 15+, schema
    # `public` is owned by the pseudo-role pg_database_owner, which
    # transparently grants the privileges of whoever owns the *database*.
    # finops_admin must own both the database and the app tables for
    # finops_readonly's grants (and the absence of any grant to write)
    # to actually mean what they appear to mean.
    with psycopg.connect(ADMIN_DSN) as conn, conn.cursor() as cur:
        cur.execute("select pg_get_userbyid(datdba) from pg_database where datname = 'finops'")
        assert cur.fetchone()[0] == "finops_admin"
        cur.execute(
            "select tableowner from pg_tables where schemaname = 'public' and tablename = 'sessions'"
        )
        assert cur.fetchone()[0] == "finops_admin"
