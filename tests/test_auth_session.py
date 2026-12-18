"""Unit tests for the session re-validation in console_auth (no DB, no network):
a live session must lose access when its account is deactivated / demoted, and
a bootstrap session must end once a real admin exists.
"""
import time

import pytest

import console_auth as ca


class FakeSt:
    def __init__(self, **state):
        self.session_state = dict(state)


@pytest.fixture
def session(monkeypatch):
    def make(**state):
        st = FakeSt(**state)
        monkeypatch.setattr(ca, "st", st)
        return st.session_state
    monkeypatch.setattr(ca, "CONSOLE_REVALIDATE_SEC", 60)
    return make


def _profile(monkeypatch, *row):
    calls = []
    monkeypatch.setattr(ca, "_profile_of", lambda uid: (calls.append(uid), row)[1])
    return calls


ADMIN = dict(auth_rol="ADMINISTRADOR", auth_nombre="Ana", auth_uid="u1")


def test_fresh_check_is_not_repeated(session, monkeypatch):
    session(**ADMIN, auth_checked_at=time.time())
    calls = _profile(monkeypatch, None, None, None, None, None)
    assert ca._still_authorized() is True
    assert calls == []


def test_deactivated_account_loses_the_session(session, monkeypatch):
    ss = session(**ADMIN, auth_checked_at=time.time() - 120)
    _profile(monkeypatch, "ADMINISTRADOR", "Ana", False, None, None)
    assert ca._still_authorized() is False
    assert "auth_rol" not in ss and "auth_uid" not in ss
    assert "desactivado" in ss["auth_notice"]


@pytest.mark.parametrize("row", [(None, None, None, None, None),          # usuario row deleted
                                 ("TECNICO", "Ana", True, None, None)])   # demoted out of the console
def test_removed_or_non_console_role_loses_the_session(session, monkeypatch, row):
    ss = session(**ADMIN, auth_checked_at=0)
    _profile(monkeypatch, *row)
    assert ca._still_authorized() is False
    assert "auth_rol" not in ss


def test_role_and_region_change_apply_in_place(session, monkeypatch):
    ss = session(**ADMIN, auth_checked_at=0)
    _profile(monkeypatch, "ANALISTA", "Ana", True, "r1", "Norte")
    assert ca._still_authorized() is True
    assert ss["auth_rol"] == "ANALISTA"
    assert ss["auth_region"] == "r1" and ss["auth_region_nombre"] == "Norte"
    assert ss["auth_checked_at"] > 0


def test_db_outage_keeps_the_session_and_retries_next_time(session, monkeypatch):
    ss = session(**ADMIN, auth_checked_at=0)

    def boom(uid):
        raise OSError("db down")
    monkeypatch.setattr(ca, "_profile_of", boom)
    assert ca._still_authorized() is True
    assert ss["auth_rol"] == "ADMINISTRADOR"
    assert ss["auth_checked_at"] == 0          # not stamped → checked again on the next rerun


def test_bootstrap_session_ends_when_an_admin_exists(session, monkeypatch):
    ss = session(auth_rol="ADMINISTRADOR", auth_nombre="(configuración inicial)", auth_checked_at=0)
    monkeypatch.setattr(ca, "_q", lambda sql, args=None: [{"n": 1}])
    assert ca._still_authorized() is False
    assert "auth_rol" not in ss

    ss = session(auth_rol="ADMINISTRADOR", auth_nombre="(configuración inicial)", auth_checked_at=0)
    monkeypatch.setattr(ca, "_q", lambda sql, args=None: [{"n": 0}])
    assert ca._still_authorized() is True


def test_disabled_by_config(session, monkeypatch):
    session(**ADMIN, auth_checked_at=0)
    monkeypatch.setattr(ca, "CONSOLE_REVALIDATE_SEC", 0)
    calls = _profile(monkeypatch, None, None, None, None, None)
    assert ca._still_authorized() is True and calls == []


class FakeResp:
    def __init__(self, status):
        self.status_code = status

    def json(self):
        return {"user": {"id": "u1"}}


@pytest.mark.parametrize("status,exc", [(400, ca._BadCredentials), (401, ca._BadCredentials),
                                        (429, ConnectionError), (503, ConnectionError)])
def test_password_grant_separates_bad_credentials_from_outages(monkeypatch, status, exc):
    seen = {}

    def fake_post(url, **kw):
        seen.update(kw)
        return FakeResp(status)
    monkeypatch.setattr(ca.requests, "post", fake_post)
    with pytest.raises(exc):
        ca._password_grant("a@x.mx", "pw")
    assert seen["timeout"]                     # every outbound call must carry a timeout


def test_public_error_hides_driver_and_network_details():
    assert ca._public_error(RuntimeError("Código inválido o expirado.")) == "Código inválido o expirado."
    msg = ca._public_error(ConnectionError("HTTPSConnectionPool(host='secret-host.supabase.co')"))
    assert "secret-host" not in msg and msg == ca._GENERIC_ERROR


def test_mask_email():
    from console_log import mask_email
    assert mask_email("Maria.Lopez@Pronatura.org") == "ma***@pronatura.org"
    assert mask_email("") == "?" and mask_email(None) == "?"
    assert "@" not in mask_email("no-es-correo")
