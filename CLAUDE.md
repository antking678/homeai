# CLAUDE.md — notes for an AI maintaining this machine

## Parts (compose.yaml, project name homeai)
- caddy: the only entry point, 80/443 (local 8081 for Tailscale Serve). `/openclaw*` is checked by platform `/auth/check` first.
- platform: FastAPI settings site (platform/app), port 8000 internal only. Sign-in in auth.py; secret fields use db.seal/unseal (SECRETS_KEY). UI strings are English; translations in platform/app/i18n/<lang>.json (check with `python3 scripts/i18n_check.py`).
- openclaw: the assistant runtime, data in data/openclaw (config openclaw.json, hot-reloaded; gateway.* and plugin changes need a restart). Platform tool plugin: openclaw-plugin/platform.
- ollama: local models, data/ollama (profile `local`).
- postgres: database platform, data/postgres.

## Rules
- Run `homeai backup` before changing anything; verify afterwards (`homeai status`, open the site).
- Never print values from .env; never put secrets in logs or chat.
- Change OpenClaw config with `docker compose exec openclaw openclaw config set ...`, with `--dry-run` first.
- Never mount docker.sock into platform; never publish service ports to the LAN or internet.
- Personal accounts of the owner only.

## Handy
- Logs: `homeai logs platform` / `homeai logs openclaw`
- Status files: data/status/*.json (backup.json, health-host.json from scripts/health.py, maintainer.json)
- Health: `homeai health` (host check, every 5 min by homeai-health.timer); the site's Health page adds its own checks.
  Maintenance AI: scripts/maintain.py (homeai-maintain.timer, only with HOMEAI_MAINTAINER=1) runs `claude -p` on open problems;
  results go through `homeai fix-report <key> fixed|failed|escalated "text"` into data/status/fixes.jsonl.
- `homeai stop` leaves data/status/paused so the health check doesn't start things again; `homeai start` clears it.
- Audit: database table audit_log
