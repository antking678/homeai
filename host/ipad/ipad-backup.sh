#!/usr/bin/env bash
# Incremental iPad/iPhone backup (runs on the host; the installing user's timer calls it every 15 minutes).
# Writes to <install dir>/data/ipad-backup/<UDID>/, which the platform reads read-only. Prints no message content.
set -uo pipefail
DIR="$(cd "$(dirname "$(readlink -f "$0")")/../.." && pwd)/data/ipad-backup"
mkdir -p "$DIR"
exec 9>"$DIR/.lock"; flock -n 9 || exit 0
status(){ printf '{"ok": %s, "at": "%s", "message": "%s"}\n' "$1" "$(date '+%F %T')" "$2" > "$DIR/_status.json.tmp" && mv "$DIR/_status.json.tmp" "$DIR/_status.json"; echo "IPAD_BACKUP|$2"; }
command -v idevice_id >/dev/null || { status false "libimobiledevice not installed (run sudo bash host/ipad/install.sh)"; exit 1; }
UDID="${IPAD_UDID:-$(idevice_id -l 2>/dev/null | head -1)}"
[ -n "$UDID" ] || { status false "No device connected (check the cable and that you tapped Trust on the device)"; exit 0; }
s=$(date +%s)
idevicebackup2 -u "$UDID" backup "$DIR" > "$DIR/last-run.log" 2>&1; rc=$?
if [ $rc -eq 0 ] && grep -q "Backup Successful" "$DIR/last-run.log"; then
  python3 - "$DIR/$UDID/Manifest.db" <<'PY' || { status false "Backup done but tidying Manifest.db failed"; exit 1; }
import sqlite3, sys
c = sqlite3.connect(sys.argv[1]); c.execute("PRAGMA wal_checkpoint(TRUNCATE)"); c.execute("PRAGMA journal_mode=DELETE"); c.close()
PY
  rm -f "$DIR/$UDID/Manifest.db-shm" "$DIR/$UDID/Manifest.db-wal"
  status true "Backup OK ($(( $(date +%s) - s )) s)"
elif grep -qiE "encrypt|password" "$DIR/last-run.log"; then
  status false "The device backup is encrypted and cannot be read: turn off backup encryption"
elif grep -qi "pair" "$DIR/last-run.log"; then
  status false "Device not paired: tap Trust This Computer on the device and try again"
else
  status false "Backup failed (exit code $rc), see data/ipad-backup/last-run.log"
fi
