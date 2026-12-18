#!/usr/bin/env bash
# Nightly prod backup: pg_dump -Fc of the `public` schema → S3, keep last 7 local.
# Runs from cron as `deploy` (set up by infra/templates/user_data.sh.tpl):
#   10 9 * * * deploy /opt/console/app/scripts/backup_db.sh >> /var/log/console-backup.log
#
# Inputs (no arguments):
#   /opt/console/backup.env   BACKUP_BUCKET + AWS_* creds (0600, deploy-owned)
#   /opt/console/app/.env     DATABASE_URL — read from the app's own env so the
#                             DSN lives in exactly one place
#
# The host has no pg tools; pg_dump runs in a postgres:17-alpine container.
# The DSN is passed via environment (-e), never argv, and never echoed.
set -euo pipefail

ENV_FILE="${BACKUP_ENV_FILE:-/opt/console/backup.env}"
APP_ENV_FILE="${APP_ENV_FILE:-/opt/console/app/.env}"
BACKUP_DIR="${BACKUP_DIR:-/opt/console/backups}"
MIN_BYTES=1000000 # prod dump is ~33 MB; anything under 1 MB means something broke

die() { echo "backup_db: $*" >&2; exit 1; }

[ -f "$ENV_FILE" ] || die "missing $ENV_FILE"
[ -f "$APP_ENV_FILE" ] || die "missing $APP_ENV_FILE"
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
[ -n "${BACKUP_BUCKET:-}" ] || die "BACKUP_BUCKET not set in $ENV_FILE"
[ -n "${AWS_ACCESS_KEY_ID:-}" ] || die "AWS keys not filled in $ENV_FILE (terraform output backup_access_key_id)"

# DATABASE_URL=... possibly quoted; take everything after the first '='.
DATABASE_URL="$(grep -E '^DATABASE_URL=' "$APP_ENV_FILE" | head -1 | cut -d= -f2-)"
DATABASE_URL="${DATABASE_URL%\"}"; DATABASE_URL="${DATABASE_URL#\"}"
DATABASE_URL="${DATABASE_URL%\'}"; DATABASE_URL="${DATABASE_URL#\'}"
[ -n "$DATABASE_URL" ] || die "DATABASE_URL not found in $APP_ENV_FILE"

# Supabase requires TLS; the console adds sslmode at runtime, so mirror that here.
case "$DATABASE_URL" in
  *sslmode=*) : ;;
  *\?*) DATABASE_URL="${DATABASE_URL}&sslmode=require" ;;
  *) DATABASE_URL="${DATABASE_URL}?sslmode=require" ;;
esac
export DATABASE_URL

mkdir -p "$BACKUP_DIR"
STAMP="$(date -u +%F)"
OUT="$BACKUP_DIR/prod_public_${STAMP}.dump"

echo "backup_db: dumping schema public → $(basename "$OUT")"
docker run --rm -e DATABASE_URL postgres:17-alpine \
  sh -c 'exec pg_dump "$DATABASE_URL" --format=custom --schema=public --no-owner' \
  > "$OUT"

SIZE=$(stat -c %s "$OUT")
[ "$SIZE" -ge "$MIN_BYTES" ] || die "dump suspiciously small ($SIZE bytes) — NOT uploaded, investigate"

aws s3 cp "$OUT" "s3://$BACKUP_BUCKET/pg/$(basename "$OUT")" --only-show-errors

# Local retention: newest 7 stay.
# shellcheck disable=SC2012  # our own fixed-pattern names (prod_public_YYYY-MM-DD.dump) — ls -t is fine
ls -1t "$BACKUP_DIR"/prod_public_*.dump 2>/dev/null | tail -n +8 | xargs -r rm --

echo "backup_db: OK — $(basename "$OUT") ($SIZE bytes) uploaded to s3://$BACKUP_BUCKET/pg/"
