#!/usr/bin/env bash
# Optional: read WeChat history from a local backup of an iPad/iPhone.
#   sudo bash host/ipad/install.sh     (install.sh --with-ipad runs it)
# For your own device and your own WeChat account only. Never use it on someone else's device.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }
U="${SUDO_USER:?run with sudo from a normal user}"
HERE="$(cd "$(dirname "$0")" && pwd)"; APP_DIR="$(cd "$HERE/../.." && pwd)"
UH="$(getent passwd "$U" | cut -d: -f6)"
LANG_UI=$(grep -E '^HOMEAI_LANG=' "$APP_DIR/.env" 2>/dev/null | cut -d= -f2- | cut -c1-2 || true)
L() { if [ "${LANG_UI:-en}" = zh ]; then printf '%s\n' "$2"; else printf '%s\n' "$1"; fi; }
L "==> 1/3 Tools to read an iPad/iPhone (usbmuxd + libimobiledevice)" "==> 1/3 读取 iPad/iPhone 的工具（usbmuxd + libimobiledevice）"
apt-get update -qq && DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get install -y -qq usbmuxd libimobiledevice-utils >/dev/null
L "==> 2/3 Let $U's background timers run while signed out" "==> 2/3 让 $U 退出登录后定时任务也能运行"
loginctl enable-linger "$U"
L "==> 3/3 Incremental backup timer, every 15 minutes" "==> 3/3 增量备份定时任务，每 15 分钟一次"
d="$UH/.config/systemd/user"; mkdir -p "$d"
sed "s#@APP_DIR@#$APP_DIR#" "$HERE/ipad-backup.service" > "$d/ipad-backup.service"
cp "$HERE/ipad-backup.timer" "$d/"
chmod 755 "$HERE/ipad-backup.sh"
chown -R "$U:$U" "$UH/.config/systemd"
echo
L "Done. Next:" "装好了。接下来："
L "  1. Connect the iPad/iPhone to this machine by cable and tap \"Trust This Computer\"" "  1. 用数据线把 iPad/iPhone 接到这台机器，在设备上点「信任此电脑」"
L "  2. Turn off \"Encrypt local backup\" for the device (encrypted backups can't be read)" "  2. 关闭该设备的「加密本地备份」（加密的备份读不了）"
L "  3. As $U (no sudo): systemctl --user enable --now ipad-backup.timer" "  3. 以 $U 身份运行（不用 sudo）：systemctl --user enable --now ipad-backup.timer"
L "  4. On the site, add the data source \"WeChat history (iPad/iPhone backup)\"" "  4. 在网站上添加数据源「微信聊天记录（iPad/iPhone 备份）」"
