#!/usr/bin/env bash
# Restore from an encrypted backup. Overwrites the current database and OpenClaw data (after backing up the current state).
#   homeai restore <backup file> [backup key] [--yes]   (--yes: no question, for scripts and the maintenance AI)
set -euo pipefail
cd "$(dirname "$0")/.."
YES=""; args=(); for a in "$@"; do [ "$a" = --yes ] && YES=1 || args+=("$a"); done; set -- "${args[@]}"
file="${1:?usage: homeai restore <backup file> [backup key]}"
[ -f "$file" ] || { echo "File not found: $file"; exit 1; }
key="${2:-}"
if [ -z "$key" ] && [ -f .env ]; then key=$(grep '^BACKUP_KEY=' .env | cut -d= -f2-); fi
[ -n "$key" ] || { read -rsp "Backup key: " key </dev/tty; echo; }
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
BACKUP_KEY="$key" openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:BACKUP_KEY -in "$file" | tar -C "$tmp" -xf - \
  || { echo "Decryption failed: wrong backup key or damaged file"; exit 1; }
echo "Backup is from version $(cat "$tmp/version" 2>/dev/null || echo unknown)"
ok="$YES"; [ -n "$ok" ] || read -rp "Overwrite the current data with it? Type yes to continue: " ok </dev/tty
[ "$ok" = yes ] || [ "$ok" = 1 ] || { echo "Cancelled"; exit 1; }
if [ -f .env ] && docker compose ps -q postgres >/dev/null 2>&1; then
  echo "· backing up the current state first"; ./scripts/backup.sh || echo "(backup of the current state failed; restoring anyway)"
fi
cp "$tmp/env" .env; chmod 600 .env
docker compose stop openclaw platform
docker compose up -d postgres
until docker compose exec -T postgres pg_isready -U platform >/dev/null 2>&1; do sleep 2; done
# on a new machine the database was initialised with a new password: switch to the one in the backup's .env
pw=$(grep '^POSTGRES_PASSWORD=' .env | cut -d= -f2-)
docker compose exec -T postgres psql -q -U platform -d platform -v pw="$pw" <<<"ALTER USER platform PASSWORD :'pw';" >/dev/null
gunzip -c "$tmp/db.sql.gz" | docker compose exec -T postgres psql -q -U platform -d platform >/dev/null
rm -rf data/openclaw.restore-old; [ -d data/openclaw ] && mv data/openclaw data/openclaw.restore-old
tar -C data -xzf "$tmp/openclaw.tgz"
docker compose up -d
echo "Restore done. The previous OpenClaw data is kept in data/openclaw.restore-old; delete it once all looks fine."
