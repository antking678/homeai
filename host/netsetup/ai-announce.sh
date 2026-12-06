#!/usr/bin/env bash
# Once online, push the current address to the phone (through the platform's notifications; only logs if no channel is set up).
set -u
ENV=@APP_DIR@/.env
H=$(hostname)
for i in $(seq 1 60); do ip route show default | grep -q . && break; sleep 5; done
IPS=$(ip -4 -o addr show scope global | awk '$2 !~ /^(docker|br-|veth|tailscale)/ {split($4,a,"/"); print a[1]}' | paste -sd' ')
TS=$(tailscale ip -4 2>/dev/null | head -1)
BODY="LAN: https://${H}.local (or https://${IPS%% *})"
[ -n "$TS" ] && BODY="$BODY; Tailscale connected"
echo "ANNOUNCE|ips=$IPS ts=${TS:-none}"
TOKEN=$(grep -E '^PLATFORM_API_TOKEN=' "$ENV" 2>/dev/null | cut -d= -f2-)
[ -n "$TOKEN" ] || exit 0
for i in $(seq 1 30); do
  curl -fsS -m 10 -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
    -d "{\"title\":\"HomeAI is online\",\"body\":\"$BODY\",\"level\":\"info\",\"group\":\"Platform status\",\"source\":\"boot\"}" \
    -k https://localhost/api/notify >/dev/null && exit 0
  sleep 10
done
