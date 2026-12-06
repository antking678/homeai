#!/usr/bin/env bash
# First-time OpenClaw setup + the settings that connect it to the platform. Picks no model and downloads nothing:
# the user chooses models on the settings site. Safe to run again (settings are rewritten with the same values).
#   - first time: non-interactive onboard (local mode, token auth)
#   - every time: load the platform tool plugin and the chat-app plugins, the internal admin RPC (settings site only),
#                 show its tools to the assistant directly, enable /v1/chat/completions,
#                 serve the console under /openclaw (Caddy checks the settings-site sign-in first)
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
dc() { docker compose "$@"; }

if [ ! -s data/openclaw/openclaw.json ]; then
  echo "· first-time OpenClaw setup"
  dc run --rm --no-deps -T --entrypoint openclaw openclaw onboard --non-interactive --accept-risk \
    --mode local --flow quickstart --auth-choice skip \
    --gateway-auth token --gateway-token-ref-env OPENCLAW_GATEWAY_TOKEN --gateway-bind lan --gateway-port 18789 \
    --tailscale off --skip-daemon --skip-channels --skip-skills --skip-search --skip-health --skip-ui \
    --suppress-gateway-token-output --json >/dev/null
fi

# Caddy checks the browser origin (same-origin only) and rewrites it to https://homeai.internal, so only that one is allowed here
proxy_ip="${PROXY_IP:-172.30.77.10}"

# Model provider plugins: these are official plugins installed online (same version as OpenClaw); OpenRouter/Anthropic/OpenAI/Ollama are built in.
# Only the plugins are installed: no keys, no model choice. A provider is used once the user pastes a key on the Models page.
PROVIDER_PLUGINS="deepseek qwen moonshot zai"
BUILTIN_PROVIDERS="openrouter anthropic openai ollama"
# Chat apps (turned on from the Chat apps page). Telegram is built in; WhatsApp and iMessage are official plugins.
CHANNEL_PLUGINS="whatsapp imessage"
BUILTIN_CHANNELS="telegram"
oc_ver="${OPENCLAW_VERSION%%-*}"

running() { [ -n "$(dc ps -q --status running openclaw 2>/dev/null)" ]; }
oc() { if running; then dc exec -T openclaw openclaw "$@"; else dc run --rm --no-deps -T --entrypoint openclaw openclaw "$@"; fi; }

install_plugin() {  # <plugin id> <npm package>
  [ -d "data/openclaw/extensions/$1" ] && return 0
  echo "· installing plugin $1"
  oc plugins install "$2@$oc_ver" >/dev/null 2>&1 || echo "  ! installing plugin $1 failed (network?); homeai update will retry"
}
for p in $PROVIDER_PLUGINS; do install_plugin "$p" "@openclaw/$p-provider"; done
for p in $CHANNEL_PLUGINS; do install_plugin "$p" "@openclaw/$p"; done

allow='"platform-tools","admin-http-rpc"'; entries=""
for p in $PROVIDER_PLUGINS $BUILTIN_PROVIDERS $CHANNEL_PLUGINS $BUILTIN_CHANNELS; do
  allow="$allow,\"$p\""; entries="$entries {\"path\":\"plugins.entries.$p.enabled\",\"value\":true},"
done

batch=$(cat <<JSON
[
 {"path":"plugins.load.paths","value":["/home/node/.openclaw/plugins/platform-tools"]},
 {"path":"plugins.entries.platform-tools.enabled","value":true},
 $entries
 {"path":"plugins.allow","value":[$allow]},
 {"path":"plugins.entries.admin-http-rpc.enabled","value":true},
 {"path":"tools.alsoAllow","value":["platform-tools"]},
 {"path":"gateway.http.endpoints.chatCompletions.enabled","value":true},
 {"path":"gateway.controlUi.basePath","value":"/openclaw"},
 {"path":"gateway.controlUi.allowedOrigins","value":["https://homeai.internal"]},
 {"path":"gateway.trustedProxies","value":["$proxy_ip"]},
 {"path":"browser.noSandbox","value":true}
]
JSON
)
echo "· writing platform settings"
# while the gateway runs, change config inside its container (it holds the config lock)
oc config set --batch-json "$batch" >/dev/null
if running; then echo "· restarting OpenClaw to apply plugin and gateway settings"; dc restart openclaw >/dev/null 2>&1; fi
echo "OpenClaw configured"
