"""Boot smoke of the real app.py through Streamlit's AppTest — no DB, no network.

Covers what the container smoke test in CI cannot see (it only probes
/_stcore/health, which answers before any script runs): the script itself must
reach the login screen with the database unreachable, must not leak driver /
network details to the public login page, and must keep an ANALISTA out of
admin-only screens even if the session asks for one.
"""
import time

import pytest
from streamlit.testing.v1 import AppTest

import console_auth

APP = str(__import__("pathlib").Path(__file__).resolve().parent.parent / "app.py")


@pytest.fixture
def app(monkeypatch):
    # Guard against a script-style test having replaced st.session_state with a dict.
    import streamlit as st
    from streamlit.runtime.state import SessionStateProxy
    if not isinstance(st.session_state, SessionStateProxy):
        monkeypatch.setattr(st, "session_state", SessionStateProxy())
    # Deterministic regardless of whether the integration harness has a DB up.
    monkeypatch.setattr(console_auth, "_admins_exist", lambda: True)
    console_auth.LOGIN_THROTTLE.clear("ana@example.org")
    return AppTest.from_file(APP, default_timeout=60)


def test_boots_to_the_login_screen_without_a_database(app):
    at = app.run()
    assert not at.exception
    assert any("Consola de monitoreo" in t.value for t in at.title)
    assert [b.label for b in at.button if b.key == "login_btn"] == ["Entrar"]


def test_login_outage_shows_a_generic_error(app, monkeypatch):
    def boom(email, password):
        raise ConnectionError("HTTPSConnectionPool(host='internal-host.example', port=443)")
    monkeypatch.setattr(console_auth, "_password_grant", boom)
    at = app.run()
    at.text_input(key="login_email").set_value("ana@example.org")
    at.text_input(key="login_pass").set_value("x")
    at.run()
    at.button(key="login_btn").click().run()
    assert not at.exception
    errors = " ".join(e.value for e in at.error)
    assert "problema del servidor" in errors
    assert "internal-host" not in errors and "HTTPSConnectionPool" not in errors
    # an outage is not a wrong password: it must not burn the throttle budget
    assert console_auth.LOGIN_THROTTLE.retry_after("ana@example.org") == 0


def test_bad_credentials_message(app, monkeypatch):
    def bad(email, password):
        raise console_auth._BadCredentials("Credenciales inválidas.")
    monkeypatch.setattr(console_auth, "_password_grant", bad)
    at = app.run()
    at.text_input(key="login_email").set_value("ana@example.org")
    at.text_input(key="login_pass").set_value("x")
    at.run()
    at.button(key="login_btn").click().run()
    assert [e.value for e in at.error] == ["Correo o contraseña incorrectos."]
    console_auth.LOGIN_THROTTLE.clear("ana@example.org")


def test_analista_cannot_reach_admin_modes(app):
    now = time.time()
    for mode in ("usuarios", "registros", "mantenimiento", "formularios", "no-existe"):
        at = app
        at.session_state["auth_rol"] = "ANALISTA"
        at.session_state["auth_nombre"] = "Ana"
        at.session_state["auth_uid"] = "00000000-0000-0000-0000-000000000001"
        at.session_state["auth_last_seen"] = now
        at.session_state["auth_checked_at"] = now
        at.session_state["console_mode"] = mode
        at.run()
        assert not at.exception
        assert at.session_state["console_mode"] == "inicio", mode
        nav = {b.key for b in at.sidebar.button}
        assert nav == {"nav_inicio", "nav_exportar", "console_logout"}, nav
