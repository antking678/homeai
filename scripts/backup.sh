#!/usr/bin/env bash
# Encrypted backup: database + OpenClaw data (assistant memory, sessions, config) + .env
# Encrypted (AES-256) with BACKUP_KEY from .env. Restoring needs that key: keep a copy elsewhere (homeai backup-key).
# Not included: local model files (download again) and raw iPad backups (too big; back up the device again).
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
dest="${BACKUP_DIR:-$PWD/backups}"; keep="${BACKUP_KEEP_DAYS:-14}"
mkdir -p "$dest" data/status
ts=$(date +%Y%m%d-%H%M%S); tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
status() { printf '{"at":"%s","ok":%s,"file":"%s","size":%s,"dest":"%s","error":"%s"}\n' \
  "$(date -Iseconds)" "$1" "${2:-}" "${3:-0}" "$dest" "${4:-}" > data/status/backup.json; }
fail() { status false "" 0 "$1"; echo "Backup failed: $1" >&2; exit 1; }

docker compose exec -T postgres pg_dump -U platform -d platform --clean --if-exists | gzip > "$tmp/db.sql.gz" || fail "database export failed"
# OpenClaw keeps writing while it runs: skip its scratch folders, and treat "file changed as we read it" (tar exit 1) as fine
rc=0; tar -C data -czf "$tmp/openclaw.tgz" --warning=no-file-changed --exclude='openclaw/browser' --exclude='openclaw/media/cache' \
  --exclude='openclaw/tmp' --exclude='openclaw/logs' --exclude='*.sock' openclaw || rc=$?
[ "$rc" -le 1 ] || fail "packing OpenClaw data failed"
cp .env "$tmp/env"
echo "${HOMEAI_VERSION:-$(cat VERSION)}" > "$tmp/version"
out="$dest/homeai-$ts.tar.enc"
tar -C "$tmp" -cf - . | openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass env:BACKUP_KEY -out "$out" || fail "encryption failed"
chmod 600 "$out"
find "$dest" -name 'homeai-*.tar.enc' -mtime +"$keep" -delete
status true "$(basename "$out")" "$(stat -c %s "$out")"
echo "Backed up: $out"
