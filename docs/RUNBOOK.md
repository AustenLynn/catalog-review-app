# Console RUNBOOK (prod ops)

Audience: whoever gets the alarm e-mail. The stack: one Lightsail box →
Docker Compose (`console` = Streamlit, `caddy` = TLS proxy) → Supabase prod DB
(`boeysdpistpvdvcwzddm`, us-west-1). Infra defined in `infra/` (Terraform).

## Access

- SSH: `ssh deploy@<static-ip>` (key-only; IP = `terraform output static_ip`).
- App checkout on the box: `/opt/console/app`. Secrets: `/opt/console/app/.env`
  (app) and `/opt/console/backup.env` (S3 creds) — 0600, never in git.

## Everyday commands

```bash
cd /opt/console/app
docker compose ps                      # both services should be Up (console: healthy)
docker compose logs -f console        # app logs
docker compose logs -f caddy          # TLS / proxy logs
docker compose restart console        # restart just the app
scripts/deploy.sh                     # update to origin/main + rebuild
scripts/deploy.sh --status            # current / previous / last-healthy commit
scripts/deploy.sh --rollback          # back to the previous commit (see Deploys)
```

### Reading the logs

`docker compose logs console` carries two kinds of lines:

- **`console.*` loggers** (one line per event, ISO timestamp first):
  `console.auth` — `login ok uid=… rol=…`, `login failed (bad credentials) email=ma***@…`,
  `login blocked by throttle`, `session expired (idle)`, `session revoked`,
  `password recovery requested`, `BOOTSTRAP: console opened without login`;
  `console.db` — `connected`, `connection lost … retrying read once`.
  E-mails are masked; passwords, tokens, keys and DSNs are never logged.
  More detail: set `CONSOLE_LOG_LEVEL=DEBUG` in `.env` and restart.
- **Streamlit's own output**, including the full traceback of any unhandled
  error. The browser only shows a generic error box
  (`client.showErrorDetails = "none"` in `.streamlit/config.toml`) — when a
  user reports "ocurrió un error", the traceback is here, at that timestamp.

`docker compose logs caddy` has one JSON line per HTTP request (access log) plus
TLS/ACME events. Both services rotate at 3 × 10 MB.

Health endpoint (what the Route 53 check probes): `https://<domain>/_stcore/health` → `ok`.

## Alarms — what each one means

| Alarm | Meaning | First moves |
|---|---|---|
| `…-https-down` (SNS mail) | Console not answering over HTTPS | `docker compose ps` / `logs console`; cert? (`logs caddy`); box up at all? |
| `…-status-check` (Lightsail) | The VM itself failed AWS's checks | Lightsail console → reboot instance |
| `…-cpu-high` | Sustained ≥90% CPU | A runaway export/import? `docker stats`; restart console |
| `…-burst-capacity-low` | Burst credits nearly gone — box about to crawl | Transient load? If recurring, move up a bundle (`infra/variables.tf`) |
| Budget 80%/100% | Account spend past threshold | Cost Explorer; anything created outside Terraform? |

## Known failure modes

- **Exit 139 / every session dies after login — the pyarrow lesson.**
  2026-07-13: an unpinned rebuild pulled pyarrow 25.0.0, which segfaulted
  `libarrow` on every real browser session; AppTest and imports did NOT
  reproduce it. `requirements.txt` is pinned exact since then. **Verify any
  dependency bump with a real browser login, one package at a time.** Symptom
  signature: container restarts on dashboard render, kernel log shows
  `segfault … libarrow`, users report "login bounces back".
- **Cert not provisioning.** Caddy needs: DNS A record live → this IP, ports
  80+443 open, `CONSOLE_DOMAIN` set (comes from `/opt/console/deploy.env` via
  deploy.sh). `docker compose logs caddy` names the ACME failure. Let's Encrypt
  rate limits: don't delete the `caddy_data` volume casually — it holds the
  ACME account + certs.
- **Login loops / DB errors.** Supabase outage or paused project (free tier
  pauses after inactivity — shouldn't happen with nightly backups hitting it,
  but check status.supabase.com and the dashboard). The console holds one
  shared DB connection and **reconnects by itself** when Supabase drops it
  (`console.db … reconnecting` in the logs): a read is retried transparently, a
  write shows its error once and works on the next click. A restart is no
  longer the fix for a dropped connection — if errors persist, the DB really is
  unreachable. The login page shows only "problema del servidor"; the cause is
  in the log (`console.auth login could not be completed`).
- **«Duplicados» can't save decisions (PermissionError on `/app/decisions`).**
  The container runs as uid 10001 (not root). `deploy.sh` chowns the
  `decisions` volume on every deploy; if you start the stack by hand on a box
  whose volume was created by the old root-running image, do it once yourself:
  `docker compose run --rm --no-deps --user 0:0 --cap-add CHOWN --entrypoint chown console -R 10001:10001 /app/decisions`.
- **A user was deactivated but is still inside.** Open sessions re-check their
  account every `CONSOLE_REVALIDATE_SEC` (default 60 s), so access ends within
  a minute of deactivating / changing the role in 👤 Usuarios. To cut everyone
  off immediately: `docker compose restart console` (all sessions die).
- **Disk full.** `df -h`; `docker system df`; old images: `docker image prune -a`
  (safe: deploy rebuilds); local dumps live in `/opt/console/backups` (last 7).

## Backups

- Nightly 09:10 UTC cron (`/etc/cron.d/console-backup`) runs
  `scripts/backup_db.sh`: `pg_dump -Fc --schema=public` → local
  `/opt/console/backups/` (last 7) + `s3://<bucket>/pg/` (30 d → IA, expires 180 d).
- Log: `/var/log/console-backup.log`. **Check it after any deploy that touches
  the backup path, and once a month regardless** — a silently failing backup is
  the classic disaster precursor.
- Manual run: `sudo -u deploy /opt/console/app/scripts/backup_db.sh`.

### Restore (practice this once before you need it)

```bash
# 1. Fetch a dump (your own admin AWS creds — the box's backup key can't read):
aws s3 cp s3://<bucket>/pg/prod_public_YYYY-MM-DD.dump /tmp/restore.dump

# 2. Restore into the TARGET db (ask: restore-in-place, or into dev first? —
#    default to dev first, always):
docker run --rm -v /tmp/restore.dump:/r.dump -e DSN postgres:17-alpine \
  sh -c 'pg_restore --clean --if-exists --no-owner -d "$DSN" /r.dump'
```

`--clean` drops objects before recreating: on prod this is a **full overwrite**
of schema `public`. For partial recovery, `pg_restore -l` + `-L` to cherry-pick.

## Secret rotation

- **Supabase service-role key**: Supabase dashboard → Settings → API → rotate;
  update `/opt/console/app/.env`; `docker compose up -d console`. The old key
  dies instantly — expect a minute of user-creation breakage, nothing else.
- **DB password**: Supabase → Settings → Database → reset; update
  `DATABASE_URL` in `.env`; restart console. The backup cron reads the same
  file — nothing else to touch.
- **Backup AWS key**: `terraform apply -replace=aws_iam_access_key.backup`,
  then refill `/opt/console/backup.env`.
- **CI deploy key** (`DEPLOY_SSH_KEY`): mint a new pair
  (`PRODUCTION_CHECKLIST.md` step 4), append the new public key to
  `/home/deploy/.ssh/authorized_keys`, update the GitHub secret, run a manual
  Deploy to prove it, then delete the old line from `authorized_keys`.
  If the box is rebuilt (new host key), refresh `DEPLOY_KNOWN_HOSTS` too.

## CI/CD — how a change reaches production

```
PR ──▶ CI + Security ──▶ merge to main ──▶ CI on main ──success──▶ Deploy
                                                         │
                 preflight (which commit? is deploying enabled?) ──▶ approval
                 (environment `production`) ──▶ ssh deploy.sh --ref <sha>
                 ──▶ smoke check https://<domain>/_stcore/health
                 ──▶ on failure, and only if the box is on that <sha>:
                     deploy.sh --rollback + re-check
```

| Workflow | File | Runs on | Blocks a deploy? |
|---|---|---|---|
| **CI** | `.github/workflows/ci.yml` | every PR, every push to `main`, manual | **Yes** — Deploy only starts from a *successful* CI run on `main`, and deploys that run's exact commit |
| **Deploy** | `.github/workflows/deploy.yml` | after CI succeeds on `main`; manual (`workflow_dispatch`) | — |
| **Security** | `.github/workflows/security.yml` | every PR/push, Mondays, manual | No (on purpose: a new CVE must not block an unrelated fix) — but treat red as a to-do |

**CI jobs** — `lint` (ruff), `test` (unit suite, incl. `deploy.sh` behaviour and
an app boot smoke), `integration` (full suite on a throwaway `postgres:17`),
`scripts` (shellcheck + actionlint), `docker` (Dockerfile checks, build, compose
and Caddyfile validation, container smoke test: non-root, every module imports,
`/_stcore/health` answers with no DB), `infra` (`terraform fmt` + `validate`, no
credentials), and `ci-ok` (the single status to require in branch protection).

**Security jobs** — `pip-audit` on `requirements.txt`, judged by
`scripts/pip_audit_gate.py` against `scripts/pip_audit_accepted.json` (accepted
findings need a reason and an **expiry date**; after it they fail again), and
`gitleaks` over the full git history.

**Deploy is off until you turn it on.** With the repository variable
`DEPLOY_ENABLED` unset, every Deploy run ends green with a "Deploy skipped —
not configured" notice and reads no secret. Go-live steps:
[`PRODUCTION_CHECKLIST.md`](PRODUCTION_CHECKLIST.md).

**Reading a Deploy run.** Open it → the job summary table shows mode, commit,
`deploy.sh` result, smoke check, rollback. Outcomes:

| What you see | Meaning | Do |
|---|---|---|
| green, notice "Deploy skipped" | `DEPLOY_ENABLED` is not `true` | nothing (or finish the checklist) |
| run "skipped" (grey) | CI failed / was a PR run — nothing to deploy | fix CI |
| waiting | needs approval in the `production` environment | review the commit, approve |
| green | deployed, container healthy, public URL answers `ok` | — |
| green, notice "Deploy superseded" | CI already succeeded for a newer commit of `main`; that commit's Deploy run does the rollout | nothing |
| red, "Could not reach the server" | the SSH probe failed before anything was run; **production untouched** | host down? IP changed? key/known_hosts rotated? |
| red, "Deploy refused — production untouched" | `deploy.sh` stopped before changing anything (exit 3: `deploy.env` / `.env` missing, `git fetch` failed, commit not on `main`). **No rollback ran**; the previous release keeps running | read the step log, fix the cause, re-run |
| red, "Another deploy is in progress" | `deploy.sh` on the box holds the lock (exit 4) — someone is deploying over SSH. This run changed nothing, **no rollback ran** | wait, then re-run |
| red, "Connection lost during the deploy" | SSH dropped while `deploy.sh` was running: state unknown until the rollback step has asked the box (next rows) | read the rollback step |
| red, "No rollback — production is not on this run's commit" | the box runs a different commit than the one this run tried to deploy, so this run changed nothing and nothing was rolled back | if the console is down it is not this commit: "Known failure modes" |
| red, "STATE OF PRODUCTION UNKNOWN" | the deploy failed and `deploy.sh --status` could not be run (SSH) | SSH in → `deploy.sh --status`, "Rollback by hand" below |
| red, "Deploy failed — rolled back" | new commit was bad; production is back on the previous commit and healthy | fix forward in git |
| red, "ROLLED BACK BUT STILL UNHEALTHY" | not the commit's fault (DNS, TLS, the box) | "Alarms" + "Known failure modes" above |
| red, "Rollback not performed — another deploy is running" | the box is on the failed commit but the deploy lock is held (a deploy over SSH, or this run's own deploy still going after a lost connection) | SSH in when it has finished → `deploy.sh --status`, roll back by hand if needed |
| red, "NO ROLLBACK POSSIBLE" | the box is on the failed commit and no previous release is recorded (first deploy) — **production may be down** | SSH in → fix or deploy a known-good SHA |
| red, "AUTOMATIC ROLLBACK FAILED" | **production may be down** | SSH in → "Rollback by hand" below |
| red, "Deploy is enabled but not configured" | `DEPLOY_ENABLED=true` but a `DEPLOY_*` secret is empty | set the secret |

**Manual deploy.** Actions → Deploy → *Run workflow* (branch `main`): leave
`ref` empty for the current `main`, or give a commit SHA **on main whose CI
succeeded** (anything else is refused). An older SHA is allowed here — that is
the manual way to pin production to a known-good commit.

**One deploy at a time.** The `deploy` job is in the concurrency group
`deploy-production`: a running deploy is never cancelled, and GitHub keeps at
most one *pending* deploy — a newer one replaces it (the replaced run shows as
"cancelled"; that also applies to a manual run that is still waiting when a
newer one arrives — just start it again). Runs that deploy nothing (CI failed,
`DEPLOY_ENABLED` off) never enter the group. An older commit cannot overtake a
newer one: `preflight` stands down when CI already succeeded for a newer commit
of `main`, and `deploy.sh` refuses to go backwards without `--allow-downgrade`.

## Deploys

- Normal path: merge to `main` → CI → Deploy (above). On the box it runs
  `scripts/deploy.sh --ref <sha>`: fetch, hard-reset the checkout to that
  commit, build, chown the `decisions` volume, `up -d`, wait for the container
  healthcheck (150 s). Manual fallback: SSH in, `/opt/console/app/scripts/deploy.sh`
  (no arguments = latest `origin/main`, as before).
- The checkout is a deploy artifact: **local edits on the box are discarded**
  by the next deploy (`git reset --hard`) — config belongs in `.env` /
  `deploy.env`, fixes belong in git.
- `deploy.sh` refuses: a ref that is not a commit SHA, a commit that is not on
  `origin/main`, a second deploy while one is running (lock), and — unless
  `--allow-downgrade` — a commit *older* than the running one (two CI runs
  finishing out of order must not undo the newer deploy; it exits 0, "nothing
  to do").
- **Exit codes of `deploy.sh`** (the workflow decides on the rollback from them):
  `0` healthy / nothing to do · `1` failed *after* it started changing the
  release (reset, build, `up`, not healthy in time) — roll back · `3` refused or
  failed *before* anything changed (arguments, `deploy.env` / `.env`, `git
  fetch`, commit not on the branch, nothing to roll back to) — the running
  release is untouched · `4` another deploy holds the lock, nothing changed.
- The box runs **its own checked-out copy** of `deploy.sh`, i.e. the version
  from the *previous* deploy. A change to `deploy.sh` itself only takes effect
  from the deploy after the one that ships it.

### Rollback

`deploy.sh` records, inside the checkout's `.git/console-deploy/`:
`previous` (where `--rollback` goes) and `last-good` (last commit whose
container turned healthy). `previous` is only updated when a deploy actually
changes the commit, and it prefers the last *healthy* commit — two bad deploys
in a row still roll back to the good one.

- **Automatic**: the Deploy workflow runs `deploy.sh --rollback` when
  `deploy.sh` fails or the public smoke check fails, then re-checks the URL.
  It does **not** roll back when the deploy changed nothing: exit 3 / 4 of
  `deploy.sh` (above), or — checked with `deploy.sh --status` right before the
  rollback — the box is not on the commit this run tried to deploy. Otherwise a
  deploy that was merely refused would reset a healthy production to the
  release before it. The run stays red either way (the deploy did fail) and
  says which case it was.
- **From GitHub**: Actions → Deploy → *Run workflow* → tick `rollback`.
- **Rollback by hand** (works with GitHub down — the commit is already local):
  ```bash
  ssh deploy@<static-ip>
  /opt/console/app/scripts/deploy.sh --status      # what is running / where rollback goes
  /opt/console/app/scripts/deploy.sh --rollback
  ```
- **To a specific commit**: `deploy.sh --ref <sha> --allow-downgrade`.
- Last resort, if `deploy.sh` itself is broken:
  `cd /opt/console/app && git reset --hard <good-sha> && docker compose up -d --build console caddy`.

A rollback only moves the **code**. It does not undo data changes or database
migrations — for data, see *Restore* above. After any rollback, **revert or fix
the bad commit on `main`**: the next green CI deploys `main` again.

## Dependency bumps

`requirements.txt` pins every package, direct and transitive (its header says
how to re-resolve). Dependabot opens **one grouped PR a month** per ecosystem
(`.github/dependabot.yml`); streamlit / pandas / numpy / pyarrow are excluded
from routine bumps and upgraded by hand, one at a time.

**A green CI is not enough for a Python bump** — the pyarrow-25 segfault passed
imports and AppTest and only crashed a live browser session. Before merging:

1. Check out the PR branch somewhere with Docker and build:
   `docker compose build console`.
2. Run it against a **non-prod** database and open it in a real browser
   (uncomment the `ports:` mapping in `docker-compose.yml` for a local run).
3. **Log in**, open *Inicio*, then *Descargar datos* → generate a preview
   (dataframes are the pyarrow path), and *Formularios*.
4. Watch `docker compose logs -f console` and `docker compose ps` for a restart
   / exit 139 while clicking.
5. Merge, let it deploy, and repeat step 3 on production.

GitHub Actions bumps (`ci` PRs) and the `dev-tooling` group (pytest, ruff) are
safe to merge on green. Docker base-image bumps: rebuild + the browser check.

**Red Security workflow?** `pip-audit`: bump the named package (rules above); if
no fix exists or it is blocked by another pin, add it to
`scripts/pip_audit_accepted.json` with a reason and an expiry — currently one
entry: Pillow 12.3.0 (fixed in 13.0.0, which Streamlit 1.58 forbids; clearing it
means the Streamlit upgrade). `gitleaks`: a secret is in git history — **rotate
it first** (see *Secret rotation*), then deal with the history.
