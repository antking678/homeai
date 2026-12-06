#!/usr/bin/env bash
# systemd timers for HomeAI: daily encrypted backup, health check every 5 minutes, maintenance AI every 15 minutes.
# Run as root: sudo scripts/install-timers.sh <user> <homeai folder> <user's home>. Safe to run again.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }
USER="${1:?user}"; DIR="${2:?folder}"; HOME="${3:?home}"
# daily backup (03:30)
tee /etc/systemd/system/homeai-backup.service >/dev/null <<EOF
[Unit]
Description=HomeAI encrypted backup
[Service]
Type=oneshot
User=$USER
WorkingDirectory=$DIR
ExecStart=$DIR/scripts/backup.sh
EOF
tee /etc/systemd/system/homeai-backup.timer >/dev/null <<'EOF'
[Unit]
Description=Daily HomeAI backup
[Timer]
OnCalendar=*-*-* 03:30
Persistent=true
RandomizedDelaySec=10m
[Install]
WantedBy=timers.target
EOF
# health check every 5 minutes (fixes simple things itself) and the optional maintenance AI every 15 minutes
for unit in health maintain; do
  tee /etc/systemd/system/homeai-$unit.service >/dev/null <<EOF
[Unit]
Description=HomeAI $unit
[Service]
Type=oneshot
User=$USER
WorkingDirectory=$DIR
Environment=PATH=$HOME/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=$HOME
ExecStart=/usr/bin/python3 $DIR/scripts/$unit.py
TimeoutStartSec=$([ $unit = health ] && echo 15min || echo 70min)
EOF
done
tee /etc/systemd/system/homeai-health.timer >/dev/null <<'EOF'
[Unit]
Description=HomeAI health check every 5 minutes
[Timer]
OnBootSec=3min
OnUnitActiveSec=5min
[Install]
WantedBy=timers.target
EOF
tee /etc/systemd/system/homeai-maintain.timer >/dev/null <<'EOF'
[Unit]
Description=HomeAI maintenance AI every 15 minutes (does nothing unless turned on)
[Timer]
OnBootSec=10min
OnUnitActiveSec=15min
[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload && systemctl enable --now homeai-backup.timer homeai-health.timer homeai-maintain.timer >/dev/null
