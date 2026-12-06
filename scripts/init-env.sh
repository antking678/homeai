#!/usr/bin/env bash
# Create / complete .env: existing values stay, missing ones are added. Safe to run again.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
touch .env
chmod 600 .env

rand() { LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c "${1:-32}" || true; }
# setup code: no look-alike characters (0/O, 1/I/L)
code() { local a b; a=$(LC_ALL=C tr -dc 'ABCDEFGHJKMNPQRSTUVWXYZ23456789' </dev/urandom | head -c 4 || true)
         b=$(LC_ALL=C tr -dc 'ABCDEFGHJKMNPQRSTUVWXYZ23456789' </dev/urandom | head -c 4 || true); echo "$a-$b"; }
fernet() { head -c 32 /dev/urandom | base64 | tr '+/' '-_'; }
add() { grep -q "^$1=" .env || echo "$1=$2" >> .env; }

tz=$(timedatectl show -p Timezone --value 2>/dev/null || cat /etc/timezone 2>/dev/null || echo UTC)
add TZ "${tz:-UTC}"
add HOMEAI_LANG "${HOMEAI_LANG:-en}"   # en | zh: default UI language (changeable on the site)
add HOMEAI_MAINTAINER ""   # 1 = maintenance AI on (homeai maintainer on)
add HOMEAI_HOSTNAME "$(hostname -s | tr 'A-Z' 'a-z')"
add OPENCLAW_VERSION "$(cat VERSIONS/openclaw)"
add OPENCLAW_GATEWAY_TOKEN "$(rand 48)"
add POSTGRES_PASSWORD "$(rand 32)"
add SESSION_SECRET "$(rand 48)"
add SECRETS_KEY "$(fernet)"
add PLATFORM_API_TOKEN "$(rand 40)"
add SETUP_CODE "$(code)"
add BACKUP_KEY "$(rand 8)-$(rand 8)-$(rand 8)"
add BACKUP_DIR "$PWD/backups"
add BACKUP_KEEP_DAYS 14
add COMPOSE_PROFILES ""   # local = local models (Ollama) on

if [ -e /dev/nvidiactl ] || command -v nvidia-smi >/dev/null 2>&1; then
  add COMPOSE_FILE compose.yaml:compose.gpu.yaml
else
  add COMPOSE_FILE compose.yaml
fi

mkdir -p data/openclaw data/ollama data/postgres data/caddy data/status data/ipad-backup backups
chmod 700 data data/openclaw backups
echo ".env ready"
