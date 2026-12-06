#!/usr/bin/env bash
# Once online, push the current address to the phone (through the platform's notifications; only logs if no channel is set up).
set -u
ENV=@APP_DIR@/.env
H=$(hostname)
for i in $(seq 1 60); do ip route show default | grep -q . && break; sleep 5; done
IPS=$(ip -4 -o addr show scope global | awk '$2 !~ /^(docker|br-|veth|tailscale)/ {split($4,a,"/"); print a[1]}' | paste -sd' ')
TS=$(tailscale ip -4 2>/dev/null | head -1)
LANG_UI=$(grep -E '^HOMEAI_LANG=' "$ENV" 2>/dev/null | cut -d= -f2- | cut -c1-2)
PORT=$(grep -E '^HTTPS_PORT=' "$ENV" 2>/dev/null | cut -d= -f2-); PORT=${PORT:-443}; P=""; [ "$PORT" = 443 ] || P=":$PORT"
if [ "$LANG_UI" = zh ]; then
  TITLE="HomeAI 已联网"; GROUP="平台状态"; BODY="内网地址：https://${H}.local${P}（或 https://${IPS%% *}${P}）"; [ -n "$TS" ] && BODY="$BODY；Tailscale 已连接"
else
  TITLE="HomeAI is online"; GROUP="Platform status"; BODY="LAN: https://${H}.local${P} (or https://${IPS%% *}${P})"; [ -n "$TS" ] && BODY="$BODY; Tailscale connected"
fi
echo "ANNOUNCE|ips=$IPS ts=${TS:-none}"
TOKEN=$(grep -E '^PLATFORM_API_TOKEN=' "$ENV" 2>/dev/null | cut -d= -f2-)
[ -n "$TOKEN" ] || exit 0
for i in $(seq 1 30); do
  curl -fsS -m 10 -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
    -d "{\"title\":\"$TITLE\",\"body\":\"$BODY\",\"level\":\"info\",\"group\":\"$GROUP\",\"source\":\"boot\"}" \
    -k "https://localhost:$PORT/api/notify" >/dev/null && exit 0
  sleep 10
done
