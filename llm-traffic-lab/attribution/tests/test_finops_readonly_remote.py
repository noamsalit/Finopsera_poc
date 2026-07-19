# attribution/tests/test_finops_readonly_remote.py
"""Same assertions as test_finops_readonly.py, but pointed at the
remote VM through the SSH tunnel used for admin access -- this is the
first real end-to-end exercise of that path, not just the role split
itself. Run manually (not part of the default local pytest run): the
SSH tunnel must be started first, see the Run instructions below."""
import psycopg
import pytest

# Requires: ssh -N -L 15432:localhost:5432 root@<VM_IP>  (running in another terminal)
READONLY_DSN = "host=localhost port=15432 dbname=finops user=finops_readonly password=finops_readonly_dev connect_timeout=3"
ADMIN_DSN = "host=localhost port=15432 dbname=finops user=finops_admin password=finops_admin_dev connect_timeout=3"


@pytest.fixture()
def both_reachable():
    try:
        psycopg.connect(READONLY_DSN).close()
        psycopg.connect(ADMIN_DSN).close()
    except Exception:
        pytest.skip("Remote Postgres not reachable on localhost:15432 -- "
                     "start the SSH tunnel first: ssh -N -L 15432:localhost:5432 root@<VM_IP>")


def test_finops_readonly_can_read_remote(both_reachable):
    with psycopg.connect(READONLY_DSN) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from sessions")
        assert cur.fetchone() is not None


def test_finops_readonly_cannot_write_remote(both_reachable):
    with psycopg.connect(READONLY_DSN) as conn, conn.cursor() as cur:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cur.execute(
                "insert into sessions (session_id) values ('TEST-REMOTE-READONLY-CHECK')"
            )
        conn.rollback()


def test_finops_admin_can_write_remote(both_reachable):
    with psycopg.connect(ADMIN_DSN) as conn, conn.cursor() as cur:
        cur.execute(
            "insert into sessions (session_id) values ('TEST-REMOTE-ADMIN-WRITE-CHECK') "
            "on conflict (session_id) do nothing"
        )
        conn.commit()
        cur.execute("delete from sessions where session_id = 'TEST-REMOTE-ADMIN-WRITE-CHECK'")
        conn.commit()
