#!/usr/bin/env bash
# Server-side deploy/update — what CI (and a human) runs over SSH as `deploy`:
#
#   deploy.sh                  update to origin/$BRANCH (default: main)
#   deploy.sh --ref <sha>      deploy exactly this commit (CI passes the SHA whose
#                              CI run succeeded, so "what was tested" == "what runs")
#                              add --allow-downgrade to move to an OLDER commit
#   deploy.sh --rollback       go back to the commit that was running before the
#                              last deploy that changed anything
#   deploy.sh --status         print current / previous / last-healthy and exit
#
#   ssh deploy@<ip> /opt/console/app/scripts/deploy.sh          # the usual update
#   REPO_URL=... APP_DIR=... ./deploy.sh                        # overridable for tests
#
# Idempotent: clones on first run, otherwise hard-resets the checkout to the
# target commit (the checkout is a deploy artifact, not a workspace — local edits
# are expected to be lost; the 2026-07 VPS kept an uncommitted compose edit and
# that bit us). Re-running with the same target rebuilds from cache and changes
# nothing.
#
# Rollback bookkeeping lives inside the checkout's .git dir (survives the hard
# reset, needs no extra directory):
#   .git/console-deploy/previous    commit to return to on --rollback
#   .git/console-deploy/last-good   last commit whose container turned healthy
#
# Exit codes (the Deploy workflow decides on its automatic rollback from these —
# keep them stable):
#   0  healthy (or nothing to do)
#   1  failed AFTER this run started changing the release (reset, build, up, or
#      not healthy in time) — the box may be on the new commit: roll back
#   3  refused / failed BEFORE anything was changed (bad arguments, missing
#      config or .env, git fetch failed, commit unknown or not on the branch,
#      nothing to roll back to). The running release is untouched: a rollback
#      would only undo a healthy release
#   4  another deploy holds the lock; this run changed nothing
# Never 255 (that is ssh's own "connection failed").
#
# The whole script is one function called on the last line: bash reads scripts
# incrementally, and `git reset` rewrites this very file mid-run.
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/PronaturaNoroeste/catalog-review-app.git}"
APP_DIR="${APP_DIR:-/opt/console/app}"
DEPLOY_ENV="${DEPLOY_ENV:-/opt/console/deploy.env}"
BRANCH="${BRANCH:-main}"
HEALTH_TRIES="${HEALTH_TRIES:-30}"   # × HEALTH_SLEEP seconds = how long to wait for "healthy"
HEALTH_SLEEP="${HEALTH_SLEEP:-5}"
LOCK_FILE="${LOCK_FILE:-/tmp/console-deploy.lock}"
# uid:gid the console container runs as (Dockerfile `USER`).
RUN_UID="${RUN_UID:-10001}"

EXIT_FAILED=1
EXIT_UNTOUCHED=3
EXIT_LOCKED=4
RELEASE_TOUCHED=0   # set to 1 right before the first step that changes the release
LOCK_HELD=0

die() { echo "deploy: $*" >&2; exit 1; }

# Every non-zero exit — `die`, or a command failing under `set -e` — leaves
# through here and is mapped to the documented codes above.
# shellcheck disable=SC2317,SC2329  # reached through the EXIT trap below
on_exit() {
  local rc=$?
  trap - EXIT
  [ "$rc" -ne 0 ] || exit 0
  if [ "$RELEASE_TOUCHED" = 1 ]; then
    exit "$EXIT_FAILED"
  fi
  if [ "$LOCK_HELD" = 1 ]; then
    exit "$EXIT_LOCKED"
  fi
  echo "deploy: nothing was changed — the running release is untouched (exit $EXIT_UNTOUCHED)" >&2
  exit "$EXIT_UNTOUCHED"
}
trap on_exit EXIT

usage() {
  sed -n '2,14p' "${BASH_SOURCE[0]:-/dev/null}" 2>/dev/null | sed 's/^# \{0,1\}//' || true
}

read_state() { # read_state <name> → prints the recorded sha, or nothing
  local f="$APP_DIR/.git/console-deploy/$1"
  if [ -s "$f" ]; then head -n 1 "$f"; fi
}

write_state() { # write_state <name> <sha>
  mkdir -p "$APP_DIR/.git/console-deploy"
  printf '%s\n' "$2" > "$APP_DIR/.git/console-deploy/$1"
}

console_health() {
  local cid
  cid="$(docker compose ps -q console 2>/dev/null || true)"
  [ -n "$cid" ] || { echo starting; return 0; }
  docker inspect --format '{{.State.Health.Status}}' "$cid" 2>/dev/null || echo starting
}

main() {
  local mode=update ref="" allow_downgrade=0 cur target prev good status i

  while [ $# -gt 0 ]; do
    case "$1" in
      --ref)
        [ $# -ge 2 ] || die "--ref needs a commit sha"
        ref="$2"; mode=ref; shift 2 ;;
      --ref=*) ref="${1#--ref=}"; mode=ref; shift ;;
      --rollback) mode=rollback; shift ;;
      --allow-downgrade) allow_downgrade=1; shift ;;
      --status) mode=status; shift ;;
      -h | --help) usage; exit 0 ;;
      -*) die "unknown option: $1 (see --help)" ;;
      *) ref="$1"; mode=ref; shift ;;
    esac
  done

  if [ "$mode" = ref ]; then
    # A full or abbreviated hex sha only — never a branch/tag name or anything
    # that git could read as an option.
    [[ "$ref" =~ ^[0-9a-fA-F]{7,40}$ ]] || die "not a commit sha: '$ref'"
  fi

  if [ "$mode" = status ]; then
    [ -d "$APP_DIR/.git" ] || die "no checkout at $APP_DIR yet"
    echo "current:   $(git -C "$APP_DIR" rev-parse HEAD)"
    echo "previous:  $(read_state previous)"
    echo "last-good: $(read_state last-good)"
    exit 0
  fi

  # One deploy at a time (CI and a human over SSH can collide).
  if command -v flock >/dev/null 2>&1; then
    exec 9>"$LOCK_FILE"
    flock -n 9 || { LOCK_HELD=1; die "another deploy is already running (lock: $LOCK_FILE) — this run changed nothing (exit $EXIT_LOCKED)"; }
  fi

  # CONSOLE_DOMAIN is required by docker-compose interpolation (Caddy's vhost).
  if [ -f "$DEPLOY_ENV" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$DEPLOY_ENV"
    set +a
  fi
  [ -n "${CONSOLE_DOMAIN:-}" ] || die "CONSOLE_DOMAIN not set (expected in $DEPLOY_ENV)"

  if [ ! -d "$APP_DIR/.git" ]; then
    [ "$mode" != rollback ] || die "nothing to roll back: no checkout at $APP_DIR"
    echo "deploy: first run — cloning $REPO_URL"
    git clone --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
  fi
  cd "$APP_DIR"

  [ -f .env ] || die "no $APP_DIR/.env — create it from .env.example with the PROD secrets first"

  cur="$(git rev-parse HEAD)"

  case "$mode" in
    rollback)
      target="$(read_state previous)"
      [ -n "$target" ] || die "nothing to roll back to (no previous deploy recorded)"
      # The commit is already local; a GitHub outage must not block a rollback.
      git fetch origin "$BRANCH" 2>/dev/null || echo "deploy: (fetch failed — rolling back from the local copy)"
      git cat-file -e "${target}^{commit}" 2>/dev/null || die "recorded previous commit $target is not in this checkout"
      ;;
    ref)
      git fetch origin "$BRANCH"
      target="$(git rev-parse --verify --quiet "${ref}^{commit}")" \
        || die "commit $ref not found on origin/$BRANCH"
      if [ "${ALLOW_OFF_BRANCH:-0}" != 1 ]; then
        git merge-base --is-ancestor "$target" "origin/$BRANCH" \
          || die "commit $ref is not part of origin/$BRANCH — refusing (ALLOW_OFF_BRANCH=1 overrides)"
      fi
      # Two CI runs can finish out of order; the deploy of the OLDER commit must
      # not undo the newer one that is already running. Not an error: exit 0.
      if [ "$target" != "$cur" ] && [ "$allow_downgrade" != 1 ] \
        && git merge-base --is-ancestor "$target" "$cur"; then
        echo "deploy: $(git rev-parse --short "$target") is older than the running $(git rev-parse --short "$cur") — nothing to do (--allow-downgrade or --rollback to go back)"
        exit 0
      fi
      ;;
    *)
      git fetch origin "$BRANCH"
      target="$(git rev-parse "origin/$BRANCH")"
      ;;
  esac

  # Point of no return: everything above only read state (or cloned a checkout
  # that was not there); from here on a failure means "exit 1, maybe roll back".
  RELEASE_TOUCHED=1

  # Remember where to go back to — only when this run actually changes the
  # commit, so re-running the same deploy never overwrites the rollback point.
  # Prefer the last commit that was seen healthy over a HEAD that never was.
  if [ "$mode" != rollback ] && [ "$target" != "$cur" ]; then
    good="$(read_state last-good)"
    prev="${good:-$cur}"
    if [ "$prev" != "$target" ]; then
      write_state previous "$prev"
    fi
  fi

  echo "deploy: [$mode] $(git rev-parse --short "$cur") → $(git rev-parse --short "$target")"
  git reset --hard "$target"

  docker compose build console

  # The image runs as uid $RUN_UID. A `decisions` volume created by the older
  # root-running image is root-owned and would be read-only for it — fix the
  # ownership (no-op when already right; a brand-new volume inherits it from the
  # image). Never fatal: only the Duplicados screen writes there.
  docker compose run --rm --no-deps --user 0:0 --cap-add CHOWN --entrypoint chown \
    console -R "$RUN_UID:$RUN_UID" /app/decisions \
    || echo "deploy: WARNING — could not chown the decisions volume; if «Duplicados» cannot save, see docs/RUNBOOK.md" >&2

  docker compose up -d console caddy

  # Old images pile up on a 60 GB disk; prune only dangling layers.
  docker image prune -f >/dev/null

  echo "deploy: waiting for the console healthcheck…"
  i=0
  while [ "$i" -lt "$HEALTH_TRIES" ]; do
    status="$(console_health)"
    if [ "$status" = healthy ]; then
      write_state last-good "$target"
      echo "deploy: OK — $(git rev-parse --short "$target") healthy at https://$CONSOLE_DOMAIN"
      return 0
    fi
    i=$((i + 1))
    sleep "$HEALTH_SLEEP"
  done
  echo "deploy: console did NOT turn healthy in $((HEALTH_TRIES * HEALTH_SLEEP)) s — check: docker compose logs console" >&2
  if [ "$mode" != rollback ] && [ -n "$(read_state previous)" ]; then
    echo "deploy: to return to the previous commit: $0 --rollback" >&2
  fi
  return 1
}

main "$@"; exit
