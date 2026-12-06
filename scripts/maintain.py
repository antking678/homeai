#!/usr/bin/env python3
"""Maintenance AI (optional): hands problems that didn't clear up by themselves to Claude Code on this machine.

Runs every 15 minutes from homeai-maintain.timer; does nothing unless HOMEAI_MAINTAINER=1 in .env (homeai maintainer on)
and the `claude` command is installed and signed in.

1. Ask the settings site which problems to work on (/api/health/fixable: it applies the hand-off rules: wait 10 min,
   one attempt at a time, retry failed after 6 h, quiet 24 h after escalating, escalate after 3 fixes in 24 h).
   If the site itself is down, use the failing checks of the host check instead (with the same 6-hour retry).
2. Run one `claude -p` session for them in the HomeAI folder (it reads CLAUDE.md for the house rules).
3. Claude reports each problem with `homeai fix-report <key> fixed|failed|escalated "<what>"` → data/status/fixes.jsonl,
   which the site reads, shows on the Health page, puts in the morning brief and pushes to the phone when it needs you.
"""
import fcntl
import json
import shutil
import ssl
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATUS = ROOT / "data" / "status"
FIXES = STATUS / "fixes.jsonl"
LOGS = STATUS / "maintainer-logs"
TIMEOUT = 3600


def env() -> dict:
    out = {}
    for line in (ROOT / ".env").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.split(" #")[0].strip()
    return out


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def report(key, status, text):
    with FIXES.open("a") as f:
        f.write(json.dumps({"at": now(), "key": key, "status": status, "text": text}) + "\n")


def fixable_from_site(E) -> list | None:
    port = E.get("HTTPS_PORT") or "443"
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE        # the machine's own CA; it's localhost
    req = urllib.request.Request(f"https://localhost:{port}/api/health/fixable",
                                 headers={"Authorization": "Bearer " + E.get("PLATFORM_API_TOKEN", "")})
    try:
        with urllib.request.urlopen(req, timeout=30, context=ctx) as r:
            d = json.loads(r.read())
            E["_site_lang"] = d.get("lang", "")
            return d["issues"]
    except Exception as e:  # noqa: BLE001
        print("settings site unreachable:", e)
        return None


def fixable_from_host() -> list:
    """The site is down: use the host check's failing items, at most one attempt per 6 hours each."""
    state_f = STATUS / "maintain-state.json"
    try:
        state = json.loads(state_f.read_text())
    except (OSError, ValueError):
        state = {}
    try:
        host = json.loads((STATUS / "health-host.json").read_text())
    except (OSError, ValueError):
        host = {"checks": []}
    out = [{"key": "service:platform", "level": "crit", "title": "The settings site does not answer on https://localhost",
            "detail": "", "previous_attempt": None}]
    out += [{"key": c["key"], "level": c["level"], "title": c["key"], "detail": json.dumps(c.get("data")),
             "previous_attempt": None} for c in host.get("checks", []) if not c["ok"] and c["level"] != "info"]
    seen, picked = set(), []
    for i in out:
        if i["key"] in seen or time.time() - state.get(i["key"], 0) < 6 * 3600:
            continue
        seen.add(i["key"])
        state[i["key"]] = time.time()
        picked.append(i)
    state_f.write_text(json.dumps(state))
    return picked


PROMPT = """You are the on-call maintenance engineer for HomeAI, a self-hosted home AI assistant, on this machine.
Working folder: {root} (read CLAUDE.md there first: it describes the parts and the house rules).
The owner is not watching. These problems were found by the health check and did not clear up by themselves:

{issues}

For each problem:
1. Investigate: `{H} status`, `docker compose ps`, `docker compose logs --tail 200 <service>`, data/status/*.json,
   `python3 scripts/health.py -v`, disk usage, etc.
2. If you can fix it safely, do it. Run `{H} backup` before changing any configuration or data. Prefer the smallest
   change (restart, free space, fix a config value) over rebuilding. Verify afterwards (`python3 scripts/health.py -v`,
   the service's logs, `{H} status`).
3. Record the result, exactly once per problem, with one of:
     {H} fix-report <key> fixed "<one or two sentences: cause and what you did>"
     {H} fix-report <key> escalated "<what the owner must do, in plain words>"
     {H} fix-report <key> failed "<what you tried and what you found>"
   Escalate when it needs the owner: a password or sign-in (mail, bank, WhatsApp QR, Apple ID), hardware, buying
   something, or a decision about their data. A data source failing because of a wrong or expired password is "escalated".

Never: delete the owner's data or backups, print or copy secrets from .env, publish ports to the LAN or internet,
mount docker.sock into a container, disable the health check, or change things unrelated to these problems.
Write the reports in {language}. Be brief. When all problems are reported, stop.
"""


def main(force=False) -> int:
    E = env()
    if E.get("HOMEAI_MAINTAINER") != "1" and not force:
        return 0
    claude = shutil.which("claude") or (str(Path.home() / ".local/bin/claude") if (Path.home() / ".local/bin/claude").exists() else "")
    if not claude:
        print("Claude Code is not installed: curl -fsSL https://claude.ai/install.sh | bash")
        return 1
    STATUS.mkdir(parents=True, exist_ok=True)
    lock = open(STATUS / ".maintain.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("already running")
        return 0
    issues = fixable_from_site(E)
    if issues is None:
        issues = fixable_from_host()
    state_f = STATUS / "maintainer.json"
    try:
        last = json.loads(state_f.read_text())
    except (OSError, ValueError):
        last = {}
    last["checked_at"] = now()
    if not issues:
        state_f.write_text(json.dumps(last))
        if force:
            print("Nothing to fix.")
        return 0

    for i in issues:
        report(i["key"], "fixing", "")
    LOGS.mkdir(exist_ok=True)
    log = LOGS / (datetime.now().strftime("%Y%m%d-%H%M%S") + ".log")
    lang = "Chinese" if (E.get("_site_lang") or E.get("HOMEAI_LANG")) == "zh" else "English"
    prompt = PROMPT.format(root=ROOT, H=ROOT / "scripts" / "homeai", issues=json.dumps(issues, indent=1, ensure_ascii=False), language=lang)
    start = FIXES.stat().st_size if FIXES.exists() else 0
    t0 = time.time()
    with log.open("w") as out:
        try:
            rc = subprocess.run([claude, "-p", prompt, "--permission-mode", "auto"], cwd=ROOT, stdout=out,
                                stderr=subprocess.STDOUT, timeout=TIMEOUT).returncode
        except subprocess.TimeoutExpired:
            rc = "timeout"
    # which problems got a final report?
    done = {}
    with FIXES.open() as f:
        f.seek(start)
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("status") in ("fixed", "failed", "escalated"):
                done[r["key"]] = r["status"]
    for i in issues:
        if i["key"] not in done:
            report(i["key"], "failed", f"The maintenance AI ended without a report (exit {rc}); log: {log.relative_to(ROOT)}")
            done[i["key"]] = "failed"
    counts = {s: list(done.values()).count(s) for s in ("fixed", "escalated", "failed")}
    last.update({"at": now(), "minutes": round((time.time() - t0) / 60), "problems": len(issues),
                 "result": ", ".join(f"{n} {s}" for s, n in counts.items() if n), "log": str(log.relative_to(ROOT))})
    state_f.write_text(json.dumps(last))
    for old in sorted(LOGS.glob("*.log"))[:-30]:
        old.unlink()
    print(last["result"])
    return 0


if __name__ == "__main__":
    sys.exit(main("--now" in sys.argv))
