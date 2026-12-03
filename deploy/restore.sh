#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

if [ "$#" -ne 2 ]; then
    printf '%s\n' 'Usage: sh deploy/restore.sh BACKUP_DIRECTORY NEW_DATABASE' >&2
    exit 2
fi
archive=$1/db.dump
target=$2
if ! printf '%s\n' "$target" | grep -Eq '^[a-z][a-z0-9_]{0,62}$'; then
    printf '%s\n' 'Invalid database name' >&2
    exit 2
fi
compose() {
    docker compose --env-file "${BILET_ENV_FILE:-.env.deploy}" -f compose.yaml -f compose.deploy.yaml "$@"
}

require_recent_backup() {
    now=$(date -u +%s)
    if [ "$created" -gt "$now" ] || [ "$((now - created))" -ge 604800 ]; then
        printf '%s\n' 'A backup from the past seven days is required' >&2
        exit 2
    fi
}

# File timestamps can change when an archive is transferred. Read the UTC date written by pg_dump.
if [ ! -f "$archive" ] || ! created=$(compose exec -T -e TZ=UTC -e LC_ALL=C db sh -ec '
    listing=$(pg_restore --list)
    stamp=$(printf "%s\n" "$listing" | sed -n "2s/^; Archive created at //p")
    test -n "$stamp"
    date -u -d "$stamp" +%s
' < "$archive"); then
    printf '%s\n' 'Could not read the backup creation time' >&2
    exit 2
fi
require_recent_backup

# createdb requires a new database name for restore checks.
compose exec -T db sh -ec 'createdb -U "$POSTGRES_USER" --template=template0 -- "$1"' sh "$target"
compose exec -T db sh -ec 'pg_restore --exit-on-error --single-transaction --no-owner --no-privileges -U "$POSTGRES_USER" -d "$1"' sh "$target" < "$archive"
compose exec -T db sh -ec 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$1" -f /db/migrate.sql' sh "$target"
compose run --rm --no-deps -T worker python -m app.operations replay-restored --database-name "$target" \
    ${BILET_ALLOW_UNBOUND_LEDGER:+--allow-unbound-ledger}
# The dump still grants access to members who left their groups after it was made.
if ! compose run --rm --no-deps -T worker python -m app.telegram.membership --database-name "$target"; then
    printf '%s\n' "Membership check incomplete. Repeat it before switching:" \
        "python -m app.telegram.membership --database-name $target" >&2
    exit 1
fi
# The deletion ledger must still cover the archive while reapplying deletions.
require_recent_backup
printf '%s\n' "Restored and sanitized: $target"
