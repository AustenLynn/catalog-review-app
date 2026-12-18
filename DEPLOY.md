# Deploying the console (Docker on a VPS)

> **AWS (Lightsail + Route 53) is now the first-class target** — the server, DNS, S3 backups,
> alarms and budget are all Terraform in [`infra/`](infra/README.md) (cloud-init installs Docker
> and the backup cron; `scripts/deploy.sh` is what CI runs over SSH). Day-2 operations live in
> [`docs/RUNBOOK.md`](docs/RUNBOOK.md). The manual steps below still apply to any plain VPS.
>
> **Going live?** Every owner action still open — GitHub secrets/variables, the
> `production` environment, branch protection, `terraform apply`, DNS — is listed in
> [`docs/PRODUCTION_CHECKLIST.md`](docs/PRODUCTION_CHECKLIST.md).

## How code reaches production (CI/CD)

1. A pull request runs **CI** (`.github/workflows/ci.yml`: lint, unit + integration
   tests, shellcheck/actionlint, image build + container smoke test, Terraform
   validation) and **Security** (`security.yml`: `pip-audit`, `gitleaks`).
2. Merging to `main` runs CI again on the merge commit.
3. **Only if that CI run succeeds**, **Deploy** (`deploy.yml`) starts for that exact
   commit: it waits for approval in the GitHub environment `production`, SSHes to the
   box, runs `scripts/deploy.sh --ref <sha>`, then probes
   `https://<CONSOLE_DOMAIN>/_stcore/health`. If the deploy or the probe fails it runs
   `scripts/deploy.sh --rollback` and reports which of the two happened — unless the
   deploy changed nothing (refused before touching the release, lock held, or the box
   is not on that commit): then nothing is rolled back.

Deploying is **off by default**: until the repository variable `DEPLOY_ENABLED` is
`true`, Deploy runs end green with a "Deploy skipped — not configured" notice.
Details, outcomes and manual rollback: [`docs/RUNBOOK.md`](docs/RUNBOOK.md) → *CI/CD*.

The admin console is a Streamlit app. It talks to the **prod** Supabase DB directly
(psycopg2) for the catalog/form/lista tooling and uses the Supabase Auth admin API to
create users. It is fronted by Caddy for automatic HTTPS.

## Prerequisites
- A VPS with Docker + Docker Compose.
- A DNS **A record** for your console hostname (e.g. `consola.tu-dominio.org`) → the VPS IP.
- The prod Supabase project stood up per `../Planning/supabase/PROD_ROLLOUT.md`.

## Secrets
`console_config.py` reads env first, then `.env`. Copy and fill:

```bash
cp .env.example .env      # gitignored — never commit
```

Required: `DATABASE_URL`, `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`.
Optional knobs (defaults in `.env.example`): `CONSOLE_IDLE_TIMEOUT_MIN` (60),
`CONSOLE_REVALIDATE_SEC` (60), `CONSOLE_LOG_LEVEL` (INFO), and the day-0-only
`CONSOLE_ALLOW_BOOTSTRAP`.
The **service-role key is a secret** — it stays only in this server's env. It is never
baked into the image (the Dockerfile COPYs named source files only; `.dockerignore` excludes
`.env`).

## Run

```bash
CONSOLE_DOMAIN=consola.tu-dominio.org docker compose up -d --build
docker compose logs -f console      # watch startup / health
```

Caddy provisions a Let's Encrypt cert on first boot (needs ports 80+443 open and DNS
pointing at the box). Then open `https://consola.tu-dominio.org`.

**Local smoke (no TLS):** uncomment the `console` `ports:` mapping in `docker-compose.yml`,
`docker compose up --build console`, and hit `http://localhost:8501`.

**What the container is:** `python:3.12-slim`, every Python package pinned exactly
(`requirements.txt`), running as an unprivileged user (uid 10001) with all Linux
capabilities dropped and `no-new-privileges`. Its healthcheck is
`/_stcore/health`, which does not touch the database — a Supabase outage shows as
errors in the UI, not as a container restart loop. Logs go to stdout
(`docker compose logs console`; see the RUNBOOK for what the lines mean).

> **Upgrading a box that ran the older (root) image:** the `decisions` volume is
> root-owned there. `scripts/deploy.sh` fixes the ownership on every deploy; if you
> start the stack by hand instead, run once:
> `docker compose run --rm --no-deps --user 0:0 --cap-add CHOWN --entrypoint chown console -R 10001:10001 /app/decisions`

## Access control
The app has its own login gate (`console_auth`): ADMINISTRADOR → every screen, ANALISTA →
*Descargar datos* only (scoped to their region), anything else → no access. Failed logins
are rate-limited, sessions expire after `CONSOLE_IDLE_TIMEOUT_MIN` idle minutes, and an
open session loses access within `CONSOLE_REVALIDATE_SEC` of its account being deactivated
or demoted.

**Bootstrap (fresh DB only):** with no active ADMINISTRADOR the console refuses to open
unless `CONSOLE_ALLOW_BOOTSTRAP=1` is set — then the first visitor gets an admin session
to create the first admin (👤 Usuarios). Set the flag, create the admin, **remove the
flag and restart**; the bootstrap session ends by itself once a real admin exists. The
current prod DB already has admins, so the flag is not needed there. Use strong admin
passwords; Caddy `basic_auth` (commented in `Caddyfile`) is available as a second gate.

## Persistence & updates
- `decisions/` (dedup decisions) is a named volume — survives restarts/rebuilds.
- Update: `scripts/deploy.sh` (latest `origin/main`; `--ref <sha>` for a specific commit,
  `--rollback` to go back, `--status` to see what is running). On a plain VPS without the
  `/opt/console` layout: `APP_DIR=$PWD DEPLOY_ENV=/path/to/deploy.env scripts/deploy.sh`,
  or the bare `git pull && CONSOLE_DOMAIN=… docker compose up -d --build`.
- `catalogos_export/*.csv` live **inside the image**: a rename made in 🔎 Duplicados edits
  the container's copy and is lost on the next rebuild (the decision itself is kept in
  `decisions/`). Known limitation, not new.

## Verify
- `https://…` loads with a valid cert; log in as admin.
- Every mode renders (Duplicados, Catálogos, Propuestas, Formularios, Listas, Usuarios,
  Descargar datos). Create a TECNICO. Export a small dataset.
- Restart the stack and confirm `decisions/` persisted.
