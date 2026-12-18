"""Logging for the console: one line per event on stdout, so `docker compose
logs console` is useful (the json-file driver adds rotation — see compose).

Loggers live under the `console.` namespace (console.auth, console.db, …).
Rules: never log secrets (passwords, tokens, keys, DSNs) and never log a full
exception from the DB driver at INFO — connection errors can carry the host and
user name. E-mail addresses are masked (`mask_email`).
"""
from __future__ import annotations

import logging
import os
import sys

_FMT = "%(asctime)s %(levelname)s %(name)s %(message)s"
_configured = False


def setup_logging() -> None:
    """Idempotent — app.main() calls it on every Streamlit rerun."""
    global _configured
    if _configured:
        return
    level = getattr(logging, os.environ.get("CONSOLE_LOG_LEVEL", "INFO").upper(), logging.INFO)
    root = logging.getLogger("console")
    root.setLevel(level)
    if not root.handlers:
        h = logging.StreamHandler(sys.stdout)
        h.setFormatter(logging.Formatter(_FMT, datefmt="%Y-%m-%dT%H:%M:%S%z"))
        root.addHandler(h)
    root.propagate = False   # Streamlit configures the root logger; don't double-print
    _configured = True


def mask_email(email: str | None) -> str:
    """`maria.lopez@pronatura.org` → `ma***@pronatura.org` (enough to recognise
    an account in an incident, without writing the full address to disk)."""
    e = (email or "").strip().lower()
    if "@" not in e:
        return (e[:2] + "***") if e else "?"
    local, _, domain = e.partition("@")
    return f"{local[:2]}***@{domain}"
