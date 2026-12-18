"""Integration test (marker `db`): the shared connection survives the server
killing it — the production failure mode behind «every screen errors until the
container is restarted» (pooler idle-timeout, Supabase restart, NAT drop).

Also checks that the Excel importer's transaction runs on its own connection.
"""
import pytest

pytestmark = pytest.mark.db               # DSN de DEV o BD efímera local (ver pytest.ini)
from _db_guard import require_db          # noqa: E402
require_db()

import form_builder as fb                 # noqa: E402


def _kill_shared_backend():
    pid = fb._q("SELECT pg_backend_pid() AS pid")[0]["pid"]
    killer = fb.new_conn()
    try:
        cur = killer.cursor()
        cur.execute("SELECT pg_terminate_backend(%s)", (pid,))
        cur.close()
    finally:
        killer.close()
    return pid


def test_read_recovers_transparently_after_the_backend_is_killed():
    old = _kill_shared_backend()
    rows = fb._q("SELECT pg_backend_pid() AS pid")      # retried on a fresh connection
    assert rows[0]["pid"] != old


def test_write_fails_once_then_the_next_statement_reconnects():
    _kill_shared_backend()
    with pytest.raises(Exception) as ei:
        fb._exec("/* not a plain SELECT → treated as a write */ SELECT 1")
    assert fb._is_conn_error(ei.value)
    assert fb._q("SELECT 1 AS n") == [{"n": 1}]


def test_direct_cursor_users_self_heal_on_the_next_call():
    _kill_shared_backend()
    with pytest.raises(Exception):
        cur = fb.get_conn().cursor()                     # the export screens do this
        cur.execute("SELECT 1")
    cur = fb.get_conn().cursor()                         # closed flag seen → new connection
    cur.execute("SELECT 1")
    assert cur.fetchone() == (1,)
    cur.close()


def test_new_conn_is_private_and_autocommit():
    a, b = fb.new_conn(), fb.get_conn()
    try:
        assert a is not b and a.autocommit is True
    finally:
        a.close()
    assert not b.closed
