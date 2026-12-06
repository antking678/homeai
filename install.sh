#!/usr/bin/env bash
# HomeAI · one-command install
#   curl -fsSL https://raw.githubusercontent.com/antking678/homeai/main/install.sh | bash
# Options (after bash -s --):
#   --dir <folder>       install location, default ~/homeai
#   --repo <git url>     where to download from
#   --lang en|zh         language of this installer, the site and the assistant
#                        (default: zh on a Chinese system, i.e. LANG=zh_*, otherwise en)
#   --with-tailscale     install Tailscale (access away from home)
#   --with-netsetup      "moves between networks": hotspot setup page when offline, <hostname>.local name
#   --with-ipad          iPad/iPhone backup tools (for the WeChat history source)
#   --with-maintainer    install Claude Code as the maintenance AI (fixes problems on its own; needs a Claude sign-in)
#   --models <how>       online (cloud models only, default) | local (local only) | both
#   --local-model <name> which local model to download, e.g. qwen3:8b; asked during install if omitted
#   --yes                take every default, ask nothing
# Supports Ubuntu 22.04+ / Debian 12+, x86_64 or arm64. Run as a normal user; it uses sudo when needed.
set -euo pipefail
# Everything is inside main(), so bash has read the whole script before running any of it: with `curl … | bash`
# the script arrives on stdin, and a command that reads stdin (docker compose run) would otherwise swallow the rest.
main() {

REPO="${HOMEAI_REPO:-https://github.com/antking678/homeai.git}"
case "${LC_ALL:-${LANG:-}}" in zh*) sys_lang=zh ;; *) sys_lang=en ;; esac
DIR="$HOME/homeai"; LANG_UI="${HOMEAI_LANG:-$sys_lang}"; WITH_TS=""; WITH_NET=""; WITH_IPAD=""; WITH_MAINT=""; YES=""; MODELS=""; LOCAL_MODEL=""
while [ $# -gt 0 ]; do case "$1" in
  --dir) DIR="$2"; shift ;; --repo) REPO="$2"; shift ;; --lang) LANG_UI="$2"; shift ;;
  --models) MODELS="$2"; shift ;; --local-model) LOCAL_MODEL="$2"; shift ;;
  --with-tailscale) WITH_TS=1 ;; --with-netsetup) WITH_NET=1 ;; --with-ipad) WITH_IPAD=1 ;; --with-maintainer) WITH_MAINT=1 ;; --yes|-y) YES=1 ;;
  *) echo "Unknown option / 未知选项: $1"; exit 1 ;; esac; shift; done
case "$LANG_UI" in en|zh) ;; *) echo "--lang must be en or zh / --lang 只能是 en 或 zh"; exit 1 ;; esac

# L "English" "中文": the text in the installer's language
L() { if [ "$LANG_UI" = zh ]; then printf '%s' "$2"; else printf '%s' "$1"; fi; }
b() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
ok() { printf '   \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '   \033[33m!\033[0m %s\n' "$*"; }
die() { printf '\n\033[31m✗ %s\033[0m\n' "$*"; exit 1; }
ask() { [ -n "$YES" ] && return 1; [ -r /dev/tty ] || return 1; local a; read -rp "   $1 [y/N] " a </dev/tty; [ "${a,,}" = y ]; }

[ "$(id -u)" -ne 0 ] || die "$(L "Run as a normal user (not with sudo); the script asks for sudo when it needs it." "请用普通用户运行（不要加 sudo），需要时脚本会自己请求 sudo。")"
command -v sudo >/dev/null || die "$(L "sudo is required" "需要 sudo")"

b "$(L "1/7 Checking this machine" "1/7 检查这台机器")"
. /etc/os-release 2>/dev/null || die "$(L "Cannot tell which system this is" "无法识别这是什么系统")"
case "${ID:-}:${ID_LIKE:-}" in ubuntu:*|debian:*|*:*debian*|*:*ubuntu*) ok "$PRETTY_NAME" ;;
  *) die "$(L "Only Ubuntu / Debian are supported for now (this is ${PRETTY_NAME:-unknown})" "目前只支持 Ubuntu / Debian（这台是 ${PRETTY_NAME:-未知系统}）")" ;; esac
arch=$(uname -m); case "$arch" in x86_64|aarch64) ok "CPU $arch" ;; *) die "$(L "Unsupported CPU: $arch" "不支持的 CPU：$arch")" ;; esac
mem=$(awk '/MemTotal/{print int($2/1048576+0.5)}' /proc/meminfo)
[ "$mem" -ge 8 ] && ok "$(L "Memory ${mem} GB" "内存 ${mem} GB")" || warn "$(L "Only ${mem} GB of memory; 8 GB+ recommended, more for local models" "内存只有 ${mem} GB；建议 8 GB 以上，用本地模型需要更多")"
free_g=$(df -BG --output=avail "$HOME" | tail -1 | tr -dc 0-9)
[ "$free_g" -ge 40 ] && ok "$(L "Free disk ${free_g} GB" "磁盘剩余 ${free_g} GB")" || warn "$(L "Only ${free_g} GB free; 40 GB+ recommended (local models are 5-20 GB each)" "磁盘只剩 ${free_g} GB；建议 40 GB 以上（每个本地模型 5-20 GB）")"
sudo true || die "$(L "sudo did not work for $USER" "$USER 无法使用 sudo")"

b "$(L "2/7 Basic tools" "2/7 基础工具")"
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get install -y -qq git curl ca-certificates openssl avahi-daemon unattended-upgrades pciutils >/dev/null
sudo systemctl enable --now avahi-daemon >/dev/null 2>&1 || true
ok "$(L "git / curl / openssl / avahi (finds this machine as $(hostname -s).local on the LAN)" "git / curl / openssl / avahi（内网里可以用 $(hostname -s).local 找到这台机器）")"
echo 'APT::Periodic::Update-Package-Lists "1"; APT::Periodic::Unattended-Upgrade "1";' | sudo tee /etc/apt/apt.conf.d/20auto-upgrades >/dev/null
ok "$(L "Automatic security updates on" "已开启自动安全更新")"

b "3/7 Docker"
if ! command -v docker >/dev/null; then
  curl -fsSL https://get.docker.com | sudo sh >/dev/null
  ok "$(L "Docker installed" "Docker 已安装")"
else ok "Docker $(docker --version | awk '{print $3}' | tr -d ,)"; fi
sudo systemctl enable --now docker >/dev/null
if ! id -nG "$USER" | grep -qw docker; then sudo usermod -aG docker "$USER"; NEWGRP=1; ok "$(L "Added $USER to the docker group" "已把 $USER 加入 docker 组")"; fi
D() { if [ -n "${NEWGRP:-}" ]; then sudo -u "$USER" sg docker -c "$(printf '%q ' "$@")"; else "$@"; fi; }

b "$(L "4/7 Graphics card" "4/7 显卡")"
GPU=""
if lspci 2>/dev/null | grep -qi 'vga.*nvidia\|3d.*nvidia'; then
  if ! command -v nvidia-smi >/dev/null || ! nvidia-smi >/dev/null 2>&1; then
    warn "$(L "Found an NVIDIA card, but no driver yet." "发现 NVIDIA 显卡，但还没装驱动。")"
    if ask "$(L "Install the recommended driver now? A reboot follows; run this installer again afterwards" "现在安装推荐的驱动吗？装完要重启，然后再运行一次安装脚本")"; then
      sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get install -y -qq ubuntu-drivers-common >/dev/null 2>&1 && sudo ubuntu-drivers install >/dev/null
      echo; L "Driver installed. Reboot (sudo reboot), then run the installer again." "驱动已安装。请重启（sudo reboot），然后再运行一次安装脚本。"; echo; exit 0
    fi
    warn "$(L "Skipped: CPU / cloud models for now; install the driver later and run the installer again to use the card" "已跳过：暂时用 CPU / 云端模型；以后装好驱动再运行一次安装脚本就能用显卡")"
  else
    if ! dpkg -s nvidia-container-toolkit >/dev/null 2>&1; then
      curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | sudo gpg --dearmor --yes -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
      curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
        | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
        | sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list >/dev/null
      sudo apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get install -y -qq nvidia-container-toolkit >/dev/null
      sudo nvidia-ctk runtime configure --runtime=docker >/dev/null && sudo systemctl restart docker
    fi
    GPU=1; ok "$(L "Card: " "显卡：")$(nvidia-smi --query-gpu=name,memory.total --format=csv,noheader | head -1)"
  fi
else ok "$(L "No NVIDIA card" "没有 NVIDIA 显卡")"; fi

# ---- models: nothing is downloaded by default; the user chooses ----
VRAM=0; [ -n "$GPU" ] && VRAM=$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits | head -1 | awk '{print int($1/1024)}')
if [ -z "$MODELS" ]; then
  echo
  if [ "$LANG_UI" = zh ]; then
    echo "   助理需要一个模型（它的“大脑”）。三种方式："
    echo "     1) 只用云端  - 不用下载，最聪明，按用量付费（OpenRouter、DeepSeek、通义千问、OpenAI …；一般每月几美元）"
    echo "     2) 只用本地  - 在这台机器的显卡上运行，免费，对话不出家门；每个模型 3-20 GB"
    echo "     3) 两者都用  - 平时用云端，断网或云端出错时自动切到本地"
    [ -n "$GPU" ] && echo "   （这台机器的显卡有 ${VRAM} GB 显存，可以跑本地模型）" || echo "   （这里没有可用的 NVIDIA 显卡，推荐选 1）"
  else
    echo "   The assistant needs a model (its \"brain\"). Three ways:"
    echo "     1) Cloud only  - nothing to download, smartest, pay per use (OpenRouter, OpenAI, Anthropic …; usually a few dollars a month)"
    echo "     2) Local only  - runs on this machine's graphics card, free, conversations stay home; 3-20 GB per model"
    echo "     3) Both        - cloud normally, local automatically when offline or the cloud fails"
    [ -n "$GPU" ] && echo "   (this machine has a card with ${VRAM} GB VRAM; local models will work)" || echo "   (no usable NVIDIA card here; 1 is recommended)"
  fi
  a=""; if [ -z "$YES" ] && [ -r /dev/tty ]; then read -rp "   $(L "Which one? [1/2/3, default 1] " "选哪个？[1/2/3，默认 1] ")" a </dev/tty; fi
  case "${a:-1}" in 2) MODELS=local ;; 3) MODELS=both ;; *) MODELS=online ;; esac
fi
if [ "$MODELS" != online ] && [ -z "$LOCAL_MODEL" ] && [ -z "$YES" ] && [ -r /dev/tty ]; then
  # name, download GB, min VRAM GB, notes; matches the suggestions on the Models page
  if [ "$LANG_UI" = zh ]; then list="qwen3:4b 2.6 4 最小，适合当后备或小显卡
qwen3:8b 5.2 8 日常聊天和记笔记够用，快
qwen3.5:9b 6.6 10 比 qwen3:8b 新，更聪明
qwen3:14b 9.3 12 更稳，稍慢
gpt-oss:20b 13.8 16 推理能力好
qwen3:30b 18.6 24 大但快"
  else list="qwen3:4b 2.6 4 smallest, a fallback or for small cards
qwen3:8b 5.2 8 fine for everyday chat and notes, fast
qwen3.5:9b 6.6 10 newer than qwen3:8b, smarter
qwen3:14b 9.3 12 steadier, a bit slower
gpt-oss:20b 13.8 16 good reasoning
qwen3:30b 18.6 24 big but fast"; fi
  echo; echo "   $(L "Which local model to download now? (you can download or switch later on the Models page)" "现在下载哪个本地模型？（以后可以在“模型”页下载或更换）")"
  i=0; names=()
  while read -r n sz need desc; do
    [ "$VRAM" -ge "$need" ] || [ "$need" -le 4 ] || continue
    i=$((i+1)); names+=("$n"); printf "     %d) %-12s %5s GB  %s\n" "$i" "$n" "$sz" "$desc"
  done <<< "$list"
  echo "     0) $(L "none for now" "暂时不下载")"
  read -rp "   $(L "Number: [0] " "编号：[0] ")" a </dev/tty
  [[ "${a:-0}" =~ ^[0-9]+$ ]] && [ "${a:-0}" -ge 1 ] && [ "$a" -le "$i" ] && LOCAL_MODEL="${names[$((a-1))]}"
fi
later="$(L "(download later on the site)" "（以后在网站上下载）")"
case "$MODELS" in
  online) ok "$(L "Models: cloud (paste a key on the site after install)" "模型：云端（装好后在网站上填入 Key）")" ;;
  local) ok "$(L "Models: local" "模型：本地") ${LOCAL_MODEL:-$later}" ;;
  both) ok "$(L "Models: cloud + local" "模型：云端 + 本地") ${LOCAL_MODEL:-$later}" ;;
  *) die "$(L "--models must be online / local / both" "--models 只能是 online / local / both")" ;; esac

b "$(L "5/7 Downloading HomeAI" "5/7 下载 HomeAI")"
if [ -d "$DIR/.git" ]; then git -C "$DIR" pull --ff-only -q; ok "$(L "Updated $DIR" "已更新 $DIR")"
else git clone -q "$REPO" "$DIR"; ok "$(L "Downloaded to $DIR" "已下载到 $DIR")"; fi
cd "$DIR"
HOMEAI_LANG="$LANG_UI" ./scripts/init-env.sh >/dev/null
if [ -n "$GPU" ]; then sed -i 's/^COMPOSE_FILE=.*/COMPOSE_FILE=compose.yaml:compose.gpu.yaml/' .env; fi
if [ "$MODELS" = online ]; then sed -i 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=/' .env; else sed -i 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=local/' .env; fi
sudo chown -R 1000:1000 data/openclaw   # the user inside the OpenClaw container
sudo ln -sf "$DIR/scripts/homeai" /usr/local/bin/homeai
ok "$(L "Management command: homeai" "管理命令：homeai")"

b "$(L "6/7 Starting (the first time downloads about 5 GB: a few minutes to half an hour)" "6/7 启动（第一次要下载约 5 GB：几分钟到半小时）")"
D docker compose pull --ignore-buildable -q
D docker compose build -q platform
D ./scripts/openclaw-configure.sh
D docker compose up -d
for i in $(seq 1 60); do D docker compose exec -T platform python -c "import urllib.request;urllib.request.urlopen('http://localhost:8000/healthz')" >/dev/null 2>&1 && break; sleep 3; done
ok "$(L "All services running" "所有服务都已启动")"
if [ -n "$LOCAL_MODEL" ]; then
  echo "   $(L "Downloading local model $LOCAL_MODEL (a few GB, please wait)" "正在下载本地模型 $LOCAL_MODEL（几个 GB，请稍等）")"
  D ./scripts/homeai pull "$LOCAL_MODEL" && ok "$(L "Local model $LOCAL_MODEL ready" "本地模型 $LOCAL_MODEL 已就绪")" \
    || warn "$(L "Model download failed; retry later on the Models page" "模型下载失败；以后可以在“模型”页重试")"
fi

sudo "$DIR/scripts/install-timers.sh" "$USER" "$DIR" "$HOME"
ok "$(L "Encrypted backup every day at 03:30 to" "每天 03:30 加密备份到") $(grep ^BACKUP_DIR= .env | cut -d= -f2-)"
ok "$(L "Health check every 5 minutes (homeai health)" "每 5 分钟自动体检（homeai health）")"

b "$(L "7/7 Optional features" "7/7 可选功能")"
if [ -n "$WITH_TS" ] || ask "$(L "Install Tailscale? (reach your assistant safely from your phone away from home; recommended)" "安装 Tailscale 吗？（在外面也能用手机安全地连回助理；推荐）")"; then
  command -v tailscale >/dev/null || curl -fsSL https://tailscale.com/install.sh | sudo sh >/dev/null
  ok "$(L "Tailscale installed. Sign in with: sudo tailscale up, then follow the remote-access step in Help" "Tailscale 已安装。运行 sudo tailscale up 登录，然后按“帮助”里远程访问那一步操作")"
fi
if [ -n "$WITH_NET" ] || ask "$(L "Will this machine move between places (another home, an office)? Install the network setup helper" "这台机器会在不同地方之间搬动吗（另一个家、办公室）？安装联网设置助手")"; then
  if sudo bash host/netsetup/install.sh; then ok "$(L "Network setup helper installed" "联网设置助手已安装")"; else warn "$(L "Network setup helper failed; retry: sudo bash host/netsetup/install.sh" "联网设置助手安装失败；重试：sudo bash host/netsetup/install.sh")"; fi
fi
if [ -n "$WITH_IPAD" ] || ask "$(L "Read WeChat history from an iPad/iPhone backup? (optional, your own device only)" "要从 iPad/iPhone 备份里读取微信聊天记录吗？（可选，只限你自己的设备）")"; then
  if sudo bash host/ipad/install.sh; then ok "$(L "iPad backup tools installed; add the source on the site" "iPad 备份工具已安装；到网站上添加这个数据源")"; else warn "$(L "iPad tools failed; retry: sudo bash host/ipad/install.sh" "iPad 工具安装失败；重试：sudo bash host/ipad/install.sh")"; fi
fi

if [ -n "$WITH_MAINT" ] || ask "$(L "Install Claude Code as the maintenance AI? (it fixes problems on this machine by itself; needs a Claude subscription or API key)" "安装 Claude Code 作为维护 AI 吗？（它会自己修这台机器上的问题；需要 Claude 订阅或 API Key）")"; then
  if ! command -v claude >/dev/null && [ ! -x "$HOME/.local/bin/claude" ]; then curl -fsSL https://claude.ai/install.sh | bash >/dev/null; fi
  ./scripts/homeai maintainer on >/dev/null && ok "$(L "Maintenance AI installed. Sign in once: run claude, then /exit" "维护 AI 已安装。登录一次：运行 claude，登录后输入 /exit")"
fi

code=$(grep '^SETUP_CODE=' .env | cut -d= -f2-)
key=$(grep '^BACKUP_KEY=' .env | cut -d= -f2-)
urls=$(./scripts/homeai url)
if [ "$LANG_UI" = zh ]; then cat <<EOF

────────────────────────────────────────────
  装好了！在同一个网络里的电脑或手机上打开：
$urls

  设置码：$code   （第一次打开时会问；然后设置你自己的管理员密码）
$( [ "$MODELS" != local ] && printf '%s\n' "  然后到“模型”页填入一个云端模型的 Key（OpenRouter 最省事）。")

  浏览器会提示“连接不是私密连接”：证书是这台机器自己签发的，
  选“继续访问”即可。在“安全”页安装一次根证书，以后就不会再提示。

  备份密钥：$key
  请把它记在这台机器以外的地方（纸上或密码管理器）。
  机器坏了的话，只有这个密钥能恢复你的数据。

  常用命令：homeai status | homeai update | homeai backup | homeai help
────────────────────────────────────────────
EOF
else cat <<EOF

────────────────────────────────────────────
  Done! On a computer or phone on the same network, open:
$urls

  Setup code: $code   (asked on the first visit; then choose your own admin password)
$( [ "$MODELS" != local ] && printf '%s\n' "  Then paste a key for a cloud model on the Models page (OpenRouter is the easiest).")

  The browser will say the connection is not private: the certificate is made by this
  machine itself. Choose "continue"; installing the root certificate once (Security page)
  removes the warning for good.

  Backup key: $key
  Write it down somewhere other than this machine (paper or a password manager).
  If the machine dies, only this key restores your data.

  Handy commands: homeai status | homeai update | homeai backup | homeai help
────────────────────────────────────────────
EOF
fi
if [ -n "${NEWGRP:-}" ]; then L "(Tip: after signing in to a new terminal, homeai works without sudo)" "（提示：重新登录终端后，homeai 就不需要 sudo 了）"; echo; fi
}
main "$@"
