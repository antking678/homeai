#!/usr/bin/env python3
"""Host health check (runs every 5 minutes from homeai-health.timer as the installing user; `homeai health` runs it now).

Checks what the platform can't see from inside its container: Docker, the containers, disk, memory, a pending reboot,
the graphics card. Safe fixes are done right away and rate-limited (start a stopped service, restart an unhealthy one,
clear Docker caches when the disk is nearly full). The result goes to data/status/health-host.json; the settings site
reads it, adds its own checks, notifies the owner and hands what is left to the maintenance AI (scripts/maintain.py).

Only the Python standard library. Prints nothing secret.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATUS = ROOT / "data" / "status"
OUT = STATUS / "health-host.json"
STATE = STATUS / "health-state.json"
FIX_LIMIT, FIX_WINDOW = 3, 6 * 3600          # at most 3 automatic fixes per problem in 6 hours


def env() -> dict:
    out = {}
    try:
        for line in (ROOT / ".env").read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.split(" #")[0].strip()
    except OSError:
        pass
    return out


def run(*cmd, timeout=60):
    try:
        p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def may_fix(state, key) -> bool:
    now = time.time()
    tries = [t for t in state.setdefault("fixes", {}).get(key, []) if now - t < FIX_WINDOW]
    state["fixes"][key] = tries
    return len(tries) < FIX_LIMIT


def note_fix(state, key):
    state.setdefault("fixes", {}).setdefault(key, []).append(time.time())


def main(verbose=False) -> int:
    E = env()
    state = load_state()
    checks, actions = [], []

    def check(key, ok, level="warn", **data):
        checks.append({"key": key, "ok": bool(ok), "level": level, "data": data})

    def act(key, what, ok, out=""):
        actions.append({"at": datetime.now().astimezone().isoformat(timespec="seconds"), "key": key,
                        "action": what, "ok": ok, "detail": out[-300:]})

    paused = (STATUS / "paused").exists()       # `homeai stop` sets this: don't start what the owner stopped

    # ---- Docker and containers ----
    rc, out = run("docker", "info", "--format", "{{.ServerVersion}}", timeout=30)
    check("docker", rc == 0, "crit", detail="" if rc == 0 else out[-300:])
    if rc == 0:
        want = ["caddy", "platform", "openclaw", "postgres"]
        if "local" in E.get("COMPOSE_PROFILES", "").split(","):
            want.append("ollama")
        rc, out = run("docker", "compose", "ps", "--all", "--format", "json", timeout=60)
        seen = {}
        for line in out.splitlines():
            line = line.strip()
            if not line.startswith(("{", "[")):
                continue
            try:
                items = json.loads(line)
            except ValueError:
                continue
            for c in items if isinstance(items, list) else [items]:
                seen[c.get("Service")] = c
        for svc in want:
            c = seen.get(svc) or {}
            st, health = c.get("State", "missing"), c.get("Health", "")
            ok = st == "running" and health in ("", "healthy", "starting")
            key = f"service:{svc}"
            if paused:
                continue
            if not ok and may_fix(state, key):
                note_fix(state, key)
                cmd = ("restart", svc) if st == "running" else ("up", "-d", svc)
                r, o = run("docker", "compose", *cmd, timeout=300)
                act(key, "docker compose " + " ".join(cmd), r == 0, o)
                if r == 0:
                    time.sleep(10)
                    r2, o2 = run("docker", "compose", "ps", "--format", "{{.State}} {{.Health}}", svc)
                    ok = o2.startswith("running") and "unhealthy" not in o2
                    st, health = (o2.split() + ["", ""])[:2]
            check(key, ok, "crit" if svc in ("platform", "postgres", "caddy") else "warn",
                  service=svc, state=st, health=health, exit_code=c.get("ExitCode"))

    # ---- disk ----
    paths = {"data": ROOT / "data"}
    bdir = E.get("BACKUP_DIR") or str(ROOT / "backups")
    if Path(bdir).exists():
        paths["backups"] = Path(bdir)
    for name, p in paths.items():
        try:
            u = shutil.disk_usage(p)
        except OSError:
            continue
        pct = round(u.used * 100 / u.total)
        key = f"disk:{name}"
        if pct >= 90 and name == "data" and may_fix(state, key):
            note_fix(state, key)
            r1, o1 = run("docker", "image", "prune", "-f", timeout=300)
            r2, o2 = run("docker", "builder", "prune", "-f", "--filter", "until=168h", timeout=300)
            act(key, "docker image prune + builder prune", r1 == 0 and r2 == 0, o1 + "\n" + o2)
            u = shutil.disk_usage(p)
            pct = round(u.used * 100 / u.total)
        check(key, pct < 90, "crit" if pct >= 97 else "warn", path=str(p), used_pct=pct, free_gb=round(u.free / 2**30, 1))

    # ---- memory ----
    try:
        mi = {l.split(":")[0]: int(l.split()[1]) for l in Path("/proc/meminfo").read_text().splitlines()}
        avail = round(mi["MemAvailable"] * 100 / mi["MemTotal"])
        check("memory", avail >= 5, "warn", available_pct=avail, total_gb=round(mi["MemTotal"] / 2**20, 1))
    except (OSError, KeyError, ValueError):
        pass

    # ---- reboot needed after security updates (informational) ----
    check("reboot", not Path("/var/run/reboot-required").exists(), "info")

    # ---- graphics card, when the GPU compose file is in use ----
    if "compose.gpu.yaml" in E.get("COMPOSE_FILE", ""):
        rc, out = run("nvidia-smi", "--query-gpu=name,temperature.gpu", "--format=csv,noheader", timeout=30)
        check("gpu", rc == 0, "warn", detail=out[-200:])
        # The Ollama container can silently lose the card ("Failed to initialize NVML: Unknown Error") while the
        # host still sees it; models then run on the CPU without any error. Restarting the container fixes it.
        ollama = next((c for c in checks if c["key"] == "service:ollama"), None)
        if rc == 0 and ollama and ollama["data"].get("state") == "running" and not paused:
            key = "gpu:ollama"
            r, o = run("docker", "compose", "exec", "-T", "ollama", "nvidia-smi", "-L", timeout=30)
            ok = r == 0 and "GPU" in o
            if not ok and may_fix(state, key):
                note_fix(state, key)
                r2, o2 = run("docker", "compose", "restart", "ollama", timeout=300)
                act(key, "docker compose restart ollama (container lost the graphics card)", r2 == 0, o + "\n" + o2)
                if r2 == 0:
                    time.sleep(10)
                    r, o = run("docker", "compose", "exec", "-T", "ollama", "nvidia-smi", "-L", timeout=30)
                    ok = r == 0 and "GPU" in o
            check(key, ok, "warn", detail=o[-200:])

    # ---- maintenance AI status (scripts/maintain.py) ----
    claude = shutil.which("claude") or next((str(p) for p in (Path.home() / ".local/bin/claude",) if p.exists()), "")
    try:
        last = json.loads((STATUS / "maintainer.json").read_text())
    except (OSError, ValueError):
        last = {}
    maintainer = {"enabled": E.get("HOMEAI_MAINTAINER", "") == "1", "installed": bool(claude), "last": last}

    STATUS.mkdir(parents=True, exist_ok=True)
    report = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), "host": os.uname().nodename,
              "uptime_h": round(float(Path("/proc/uptime").read_text().split()[0]) / 3600, 1),
              "checks": checks, "actions": actions, "maintainer": maintainer}
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=1))
    tmp.replace(OUT)
    # keep a short log of automatic fixes
    if actions:
        with (STATUS / "autofix.log").open("a") as f:
            for a in actions:
                f.write(json.dumps(a) + "\n")
    STATE.write_text(json.dumps(state))

    bad = [c for c in checks if not c["ok"] and c["level"] != "info"]
    if verbose:
        for c in checks:
            print(("  ok   " if c["ok"] else ("  info " if c["level"] == "info" else "  FAIL ")) + c["key"],
                  "" if c["ok"] else json.dumps(c["data"]))
        for a in actions:
            print(f"  fixed? {a['ok']}: {a['action']} ({a['key']})")
        print("All good." if not bad else f"{len(bad)} problem(s).")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main("-v" in sys.argv))
