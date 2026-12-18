"""Unit tests for the shared-connection layer in form_builder (no real DB):
reconnect after a lost connection, read-only retry, and identifier quoting.
"""
import psycopg2
import pytest

import form_builder as fb


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = [("n",)]

    def execute(self, sql, args=None):
        self.conn.executed.append(sql)
        if self.conn.fail_with is not None:
            exc, self.conn.fail_with = self.conn.fail_with, None
            if self.conn.dies:
                self.conn.closed = 2
            raise exc

    def fetchall(self):
        return [(1,)]

    def close(self):
        pass


class FakeConn:
    def __init__(self, fail_with=None, dies=True):
        self.closed = 0
        self.fail_with = fail_with
        self.dies = dies
        self.executed = []
        self.autocommit = True

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        self.closed = 1


@pytest.fixture
def conns(monkeypatch):
    """Queue of fake connections handed out by new_conn(), in order."""
    queue: list[FakeConn] = []
    opened: list[FakeConn] = []

    def fake_new_conn():
        c = queue.pop(0)
        opened.append(c)
        return c

    monkeypatch.setattr(fb, "new_conn", fake_new_conn)
    monkeypatch.setattr(fb, "_conn", None)
    return queue, opened


def test_read_is_retried_once_on_a_lost_connection(conns):
    queue, opened = conns
    dead = FakeConn(fail_with=psycopg2.OperationalError("server closed the connection"))
    good = FakeConn()
    queue += [dead, good]
    assert fb._q("SELECT 1 AS n") == [{"n": 1}]
    assert opened == [dead, good]
    assert good.executed == ["SELECT 1 AS n"]


def test_write_is_not_retried_but_next_call_reconnects(conns):
    queue, opened = conns
    dead = FakeConn(fail_with=psycopg2.OperationalError("SSL SYSCALL error: EOF detected"))
    good = FakeConn()
    queue += [dead, good]
    with pytest.raises(psycopg2.OperationalError):
        fb._exec("UPDATE t SET a=1")
    assert opened == [dead]                      # no silent second attempt at a write
    fb._exec("UPDATE t SET a=1")                 # the user's retry gets a fresh connection
    assert opened == [dead, good]
    assert good.executed == ["UPDATE t SET a=1"]


def test_insert_returning_through_q_is_not_retried(conns):
    queue, opened = conns
    queue += [FakeConn(fail_with=psycopg2.OperationalError("gone")), FakeConn()]
    with pytest.raises(psycopg2.OperationalError):
        fb._q("INSERT INTO t (a) VALUES (1) RETURNING id")
    assert len(opened) == 1


def test_sql_error_keeps_the_connection(conns):
    queue, opened = conns
    c = FakeConn(fail_with=psycopg2.errors.UniqueViolation("dup"), dies=False)
    queue += [c]
    with pytest.raises(psycopg2.errors.UniqueViolation):
        fb._q("SELECT 1 AS n")
    assert fb._q("SELECT 1 AS n") == [{"n": 1}]  # same connection, still usable
    assert opened == [c]


def test_get_conn_replaces_a_connection_closed_elsewhere(conns):
    queue, opened = conns
    first, second = FakeConn(), FakeConn()
    queue += [first, second]
    assert fb.get_conn() is first
    assert fb.get_conn() is first
    first.closed = 2          # e.g. a direct get_conn().cursor() user hit a dead socket
    assert fb.get_conn() is second


def test_no_dsn_means_no_connection_attempt(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert fb._dsn() is None                     # CONSOLE_NO_DOTENV=1 (conftest): .env ignored
    monkeypatch.setattr(fb, "_conn", None)
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        fb.new_conn()


@pytest.mark.parametrize("name", ["faena", "cat_especie", "_x9", "Fecha"])
def test_ident_quotes_plain_identifiers(name):
    assert fb.ident(name) == f'"{name}"'


@pytest.mark.parametrize("name", ['a"b', "a b", "a;drop", "a-b", "", "1a", 'x" OR 1=1 --',
                                  "a.b", None, 5])
def test_ident_rejects_everything_else(name):
    with pytest.raises(ValueError):
        fb.ident(name)
