# syntax=docker/dockerfile:1
# Python minor is pinned in ONE place per file: here, `env.PYTHON_VERSION` in
# .github/workflows/*.yml, and scripts/integration_db.sh. Keep them equal.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# curl for the container healthcheck; no build toolchain needed (psycopg2-binary is a wheel)
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# Unprivileged runtime user (fixed uid/gid so volume ownership is predictable —
# scripts/deploy.sh chowns the `decisions` volume to 10001 for volumes created
# by the older root-running image).
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app

WORKDIR /app

# requirements.txt pins every package (direct AND transitive) exactly — see its header.
COPY requirements.txt .
RUN pip install -r requirements.txt

# Runtime modules (the full Supabase-backed console, not the old CSV-only tool).
# Wildcard on purpose: new modules must not need a Dockerfile edit to ship
# (see 2ac0ad6, f13ab3b for the ModuleNotFoundError bugs this caused).
# .dockerignore already excludes test_*.py / tests/.
COPY --chown=app:app *.py ./
COPY --chown=app:app .streamlit/ ./.streamlit/
# Static CSV snapshots the Duplicados (dedup) screen reads (and rewrites on rename).
COPY --chown=app:app catalogos_export/ ./catalogos_export/

# decisions/ (dedup decisions) is written at runtime — mount it as a volume, don't COPY it.
# Created app-owned here so a NEW named volume inherits that ownership.
RUN mkdir -p decisions && chown app:app /app decisions

# NOTE: no secrets are baked in. DATABASE_URL / SUPABASE_URL / SUPABASE_ANON_KEY /
# SUPABASE_SERVICE_ROLE_KEY are injected at runtime (compose env_file or -e). See DEPLOY.md.

USER 10001:10001

EXPOSE 8501

# /_stcore/health answers as soon as the Streamlit server is up; it does not
# touch the database (a DB outage must not make Docker restart-loop the app).
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
  CMD ["curl", "-fsS", "http://localhost:8501/_stcore/health"]

CMD ["streamlit", "run", "app.py", \
     "--server.port=8501", \
     "--server.address=0.0.0.0", \
     "--server.headless=true", \
     "--browser.gatherUsageStats=false"]
