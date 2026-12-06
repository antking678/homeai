#!/usr/bin/env bash
# Optional: read WeChat history from a local backup of an iPad/iPhone.
#   sudo bash host/ipad/install.sh     (install.sh --with-ipad runs it)
# For your own device and your own WeChat account only. Never use it on someone else's device.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }
U="${SUDO_USER:?run with sudo from a normal user}"
HERE="$(cd "$(dirname "$0")" && pwd)"; APP_DIR="$(cd "$HERE/../.." && pwd)"
UH="$(getent passwd "$U" | cut -d: -f6)"
echo "==> 1/3 Tools to read an iPad/iPhone (usbmuxd + libimobiledevice)"
apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq usbmuxd libimobiledevice-utils >/dev/null
echo "==> 2/3 Let $U's background timers run while signed out"
loginctl enable-linger "$U"
echo "==> 3/3 Incremental backup timer, every 15 minutes"
d="$UH/.config/systemd/user"; mkdir -p "$d"
sed "s#@APP_DIR@#$APP_DIR#" "$HERE/ipad-backup.service" > "$d/ipad-backup.service"
cp "$HERE/ipad-backup.timer" "$d/"
chmod 755 "$HERE/ipad-backup.sh"
chown -R "$U:$U" "$UH/.config/systemd"
echo
echo "Done. Next:"
echo "  1. Connect the iPad/iPhone to this machine by cable and tap \"Trust This Computer\""
echo "  2. Turn off \"Encrypt local backup\" for the device (encrypted backups can't be read)"
echo "  3. As $U (no sudo): systemctl --user enable --now ipad-backup.timer"
echo "  4. On the site, add the data source \"WeChat history (iPad/iPhone backup)\""
