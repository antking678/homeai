"""System health: one list of problems, notifications when something breaks or recovers, and hand-off to the
maintenance AI on the host.

Sources
- the host check (scripts/health.py → /status/health-host.json): Docker, containers, disk, memory, GPU, and the
  automatic fixes it already made;
- checks made here: OpenClaw, chat apps, data sources failing for hours, backups, the host check itself.

Each problem is a row in health_issues (key = what it is, e.g. "service:openclaw"). A problem opens when a check fails,
closes when it passes again. The maintenance AI (scripts/maintain.py, optional) asks /api/health/fixable for problems
to work on and writes its results to /status/fixes.jsonl through `homeai fix-report`; they are read in here.

Hand-off rules (same as a careful human on call):
- a problem must be open 10 minutes first (the host check fixes simple things itself);
- one attempt at a time; an attempt with no report after 2 hours counts as failed;
- failed → try again after 6 hours; escalated (needs the owner) → quiet for 24 hours;
- fixed 3 times in 24 hours → escalate to the owner instead of fixing again.
"""
import datetime as dt
import json
import logging
import time
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from .db import Jsonb, q, q1
from .i18n import N_, tr
from .tasks import set_setting, setting

log = logging.getLogger("health")
router = APIRouter()
STATUS = Path("/status")
HOST = STATUS / "health-host.json"
FIXES = STATUS / "fixes.jsonl"
CHECK_EVERY = 300
_last = {"check": 0.0}

SCHEMA = """
CREATE TABLE IF NOT EXISTS health_issues (
  key text PRIMARY KEY,
  level text NOT NULL DEFAULT 'warn',          -- info | warn | crit
  data jsonb NOT NULL DEFAULT '{}',
  first_seen timestamptz NOT NULL DEFAULT now(),
  last_seen timestamptz NOT NULL DEFAULT now(),
  resolved_at timestamptz,
  notified boolean NOT NULL DEFAULT false,
  fix_status text NOT NULL DEFAULT '',          -- '' | fixing | fixed | failed | escalated
  fix_at timestamptz,
  fix_report text NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS health_events (
  id bigserial PRIMARY KEY,
  at timestamptz NOT NULL DEFAULT now(),
  key text NOT NULL,
  kind text NOT NULL,                            -- opened | resolved | autofix | fixing | fixed | failed | escalated
  text text NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS health_events_at ON health_events (at DESC);
"""

LEVEL_NAMES = {"crit": N_("Serious"), "warn": N_("Problem"), "info": N_("For information")}
FIX_NAMES = {"fixing": N_("The maintenance AI is working on it"), "fixed": N_("Fixed by the maintenance AI"),
             "failed": N_("The maintenance AI could not fix it"), "escalated": N_("Needs you")}
EVENT_NAMES = {"resolved": N_("OK again"), "autofix": N_("Fixed automatically"), "fixing": N_("Maintenance AI started"),
               "fixed": N_("Fixed by the maintenance AI"), "failed": N_("Not fixed"), "escalated": N_("Needs you")}
SERVICE_NAMES = {"caddy": N_("Web entry (Caddy)"), "platform": N_("Settings site"), "openclaw": N_("Assistant (OpenClaw)"),
                 "postgres": N_("Database"), "ollama": N_("Local models (Ollama)")}


def title(key: str, data: dict) -> str:
    kind, _, arg = key.partition(":")
    if kind == "service":
        return tr("{s} is not running", s=tr(SERVICE_NAMES.get(arg, arg)))
    if kind == "disk":
        return tr("Disk almost full ({p}% used, {g} GB free)", p=data.get("used_pct"), g=data.get("free_gb"))
    if kind == "source":
        return tr("Data source failing for hours: {n}", n=data.get("name", arg))
    if key == "gpu:ollama":
        return tr("Local models lost the graphics card and run slowly on the processor")
    if kind == "channel":
        return tr("Chat app not working: {n}", n=data.get("name", arg))
    return tr({
        "docker": N_("Docker is not running"),
        "memory": N_("Memory almost full"),
        "reboot": N_("A restart is needed to finish security updates"),
        "gpu": N_("The graphics card is not working"),
        "openclaw": N_("The assistant (OpenClaw) is not responding"),
        "backup": N_("Backups are not working"),
        "host_check": N_("The health check on this machine has stopped"),
        "model": N_("The assistant has no model yet"),
    }.get(kind, key))


def describe(key: str, data: dict) -> str:
    if key.startswith("service:"):
        return f"state={data.get('state')} health={data.get('health') or '-'} exit={data.get('exit_code')}"
    if key == "memory":
        return tr("{p}% of {t} GB available", p=data.get("available_pct"), t=data.get("total_gb"))
    return str(data.get("detail") or data.get("error") or "")


# ---------------- checks made in the platform ----------------
def _platform_checks(host: dict | None) -> list[dict]:
    out = []

    def check(key, ok, level="warn", **data):
        out.append({"key": key, "ok": bool(ok), "level": level, "data": data})

    # the host check must keep running (it is installed as a timer)
    if host is None:
        check("host_check", False, "warn", detail=tr("No result from scripts/health.py yet (homeai-health.timer)"))
    else:
        try:
            age = time.time() - dt.datetime.fromisoformat(host["at"]).timestamp()
        except (KeyError, ValueError):
            age = 1e9
        check("host_check", age < 1800, "warn", detail=tr("Last result {m} minutes ago", m=round(age / 60)))

    # OpenClaw
    from . import channels, models
    try:
        channels.rpc("health", {}, timeout=20)
        oc_ok, err = True, ""
    except RuntimeError as e:
        oc_ok, err = False, str(e)
    check("openclaw", oc_ok, "crit", detail=err)

    # model chosen (setup, not a fault: shown, never notified)
    check("model", bool(models.primary_model()), "info")

    # chat apps that are on but failing
    if oc_ok:
        st = channels.channel_status()
        conf = models.load_conf().get("channels") or {}
        for ch, meta in channels.CHANNELS.items():
            c = conf.get(ch) or {}
            if not (c.get("enabled") and c.get("allowFrom")):
                continue
            s = st.get(ch) or {}
            bad = bool(s.get("lastError")) or (ch == "whatsapp" and s.get("linked") is False and s.get("lastConnectedAt"))
            check(f"channel:{ch}", not bad, "warn", name=meta["label"],
                  detail=s.get("lastError") or ("not linked any more: scan the QR code again" if bad else ""))

    # data sources failing for more than 6 hours
    for r in q("""SELECT id, name, last_error, last_ok_at, created_at FROM connectors WHERE enabled"""):
        since = r["last_ok_at"] or r["created_at"]
        bad = bool(r["last_error"]) and since < dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=6)
        check(f"source:{r['id']}", not bad, "warn", name=r["name"], detail=(r["last_error"] or "")[:500])

    # backups: a successful one within 36 hours (from the second day on)
    first = q1("SELECT min(at) AS t FROM audit_log")
    young = not first or not first["t"] or first["t"] > dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=36)
    try:
        b = json.loads((STATUS / "backup.json").read_text())
        age = time.time() - dt.datetime.fromisoformat(b["at"]).timestamp()
        ok = b.get("ok") and age < 36 * 3600
        check("backup", ok or young, "warn", detail=b.get("error") or tr("Last backup {h} hours ago", h=round(age / 3600)))
    except (OSError, ValueError, KeyError):
        check("backup", young, "warn", detail=tr("No backup has been made yet"))
    return out


def read_host() -> dict | None:
    try:
        return json.loads(HOST.read_text())
    except (OSError, ValueError):
        return None


# ---------------- issue bookkeeping ----------------
def _event(key, kind, text=""):
    q("INSERT INTO health_events(key, kind, text) VALUES (%s,%s,%s)", (key, kind, text[:4000]))


def _notify(title_, body, level="important"):
    try:
        from . import notify
        notify.send(title_, body[:900], level, tr("Platform status"), source="health")
    except Exception:  # noqa: BLE001
        log.exception("health notify failed")


def run_checks() -> list[dict]:
    host = read_host()
    checks = (host or {}).get("checks", []) + _platform_checks(host)
    seen_ok = set()
    for c in checks:
        key, data = c["key"], c.get("data") or {}
        row = q1("SELECT * FROM health_issues WHERE key=%s", (key,))
        if c["ok"]:
            seen_ok.add(key)
            if row and row["resolved_at"] is None:
                q("UPDATE health_issues SET resolved_at=now() WHERE key=%s", (key,))
                _event(key, "resolved")
                if row["notified"]:
                    _notify(tr("OK again: {t}", t=title(key, row["data"])), "", "info")
            continue
        if row is None or row["resolved_at"] is not None:
            q("""INSERT INTO health_issues(key, level, data) VALUES (%s,%s,%s)
                 ON CONFLICT (key) DO UPDATE SET level=EXCLUDED.level, data=EXCLUDED.data, first_seen=now(),
                   last_seen=now(), resolved_at=NULL, notified=false,
                   fix_status=CASE WHEN health_issues.fix_status='escalated' THEN 'escalated' ELSE '' END""",
              (key, c["level"], Jsonb(data)))
            _event(key, "opened", describe(key, data))
        else:
            q("UPDATE health_issues SET level=%s, data=%s, last_seen=now() WHERE key=%s", (c["level"], Jsonb(data), key))
    # problems whose check didn't run this time (e.g. a deleted data source) are closed quietly
    keys = {c["key"] for c in checks}
    for r in q("SELECT key FROM health_issues WHERE resolved_at IS NULL"):
        if r["key"] not in keys:
            q("UPDATE health_issues SET resolved_at=now() WHERE key=%s", (r["key"],))
    # notify new problems once (info level never)
    maint = maintainer_state(host)
    for r in q("SELECT * FROM health_issues WHERE resolved_at IS NULL AND NOT notified AND level <> 'info'"):
        body = describe(r["key"], r["data"])
        if maint["ready"]:
            body += "\n" + tr("The maintenance AI will look at it if it doesn't clear up by itself.")
        _notify(tr("Problem: {t}", t=title(r["key"], r["data"])), body, "urgent" if r["level"] == "crit" else "important")
        q("UPDATE health_issues SET notified=true WHERE key=%s", (r["key"],))
    # host automatic fixes → events
    for a in (host or {}).get("actions", []):
        if not q1("SELECT 1 FROM health_events WHERE kind='autofix' AND key=%s AND text LIKE %s", (a["key"], f"{a.get('at')}%")):
            _event(a["key"], "autofix", f"{a.get('at')} {a.get('action')} → {'ok' if a.get('ok') else 'failed'}")
    q("DELETE FROM health_events WHERE at < now() - interval '90 days'")
    return checks


def import_fixes():
    """Read results the maintenance AI wrote with `homeai fix-report` (data/status/fixes.jsonl)."""
    try:
        size = FIXES.stat().st_size
    except OSError:
        return
    off = int(setting("fixes_offset") or 0)
    if size < off:
        off = 0
    if size == off:
        return
    with FIXES.open("rb") as f:
        f.seek(off)
        chunk = f.read()
    end = chunk.rfind(b"\n") + 1
    for line in chunk[:end].decode("utf-8", "replace").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        key, status, text = r.get("key", ""), r.get("status", ""), str(r.get("text") or "")
        if status not in ("fixing", "fixed", "failed", "escalated") or not key:
            continue
        q("""UPDATE health_issues SET fix_status=%s, fix_at=now(), fix_report=CASE WHEN %s='fixing' THEN fix_report ELSE %s END
             WHERE key=%s""", (status, status, text[:4000], key))
        _event(key, status, text)
        row = q1("SELECT data FROM health_issues WHERE key=%s", (key,))
        t = title(key, (row or {}).get("data") or {})
        if status in ("failed", "escalated"):
            _notify(tr("Needs you: {t}", t=t) if status == "escalated" else tr("Not fixed: {t}", t=t), text, "important")
    set_setting("fixes_offset", off + end)


def fixable(limit: int = 6) -> list[dict]:
    """Problems the maintenance AI should work on now (see the rules at the top)."""
    q("""UPDATE health_issues SET fix_status='failed', fix_report='No report within 2 hours'
         WHERE fix_status='fixing' AND fix_at < now() - interval '2 hours'""")
    out = []
    for r in q("""SELECT * FROM health_issues WHERE resolved_at IS NULL AND level IN ('warn','crit')
                  AND first_seen < now() - interval '10 minutes' ORDER BY level='crit' DESC, first_seen"""):
        fs, at = r["fix_status"], r["fix_at"]
        now = dt.datetime.now(dt.timezone.utc)
        if fs == "fixing" or (fs == "failed" and at and at > now - dt.timedelta(hours=6)) \
                or (fs == "escalated" and at and at > now - dt.timedelta(hours=24)):
            continue
        n = q1("SELECT count(*) AS n FROM health_events WHERE key=%s AND kind='fixed' AND at > now() - interval '24 hours'",
               (r["key"],))["n"]
        if n >= 3:
            text = tr("Fixed {n} times in 24 hours and back again: needs a real fix.", n=n)
            q("UPDATE health_issues SET fix_status='escalated', fix_at=now(), fix_report=%s WHERE key=%s", (text, r["key"]))
            _event(r["key"], "escalated", text)
            _notify(tr("Needs you: {t}", t=title(r["key"], r["data"])), text)
            continue
        out.append({"key": r["key"], "level": r["level"], "title": tr_en(r["key"], r["data"]),
                    "detail": describe(r["key"], r["data"]), "since": r["first_seen"].isoformat(),
                    "previous_attempt": {"status": fs, "report": r["fix_report"]} if fs else None})
        if len(out) >= limit:
            break
    return out


def tr_en(key, data):
    """Title in English for the maintenance AI, whatever the site language is."""
    from . import i18n
    cur = i18n._current
    i18n._current = "en"
    try:
        return title(key, data)
    finally:
        i18n._current = cur


def maintainer_state(host=None) -> dict:
    m = (host or read_host() or {}).get("maintainer") or {}
    return {"enabled": bool(m.get("enabled")), "installed": bool(m.get("installed")),
            "ready": bool(m.get("enabled") and m.get("installed")), "last": m.get("last") or {}}


def tick():
    """Called by the scheduler every 30 s."""
    import_fixes()
    if time.time() - _last["check"] >= CHECK_EVERY:
        _last["check"] = time.time()
        run_checks()


def open_issues() -> list[dict]:
    rows = q("SELECT * FROM health_issues WHERE resolved_at IS NULL ORDER BY level='crit' DESC, level='info', first_seen")
    for r in rows:
        r["title"], r["detail"] = title(r["key"], r["data"]), describe(r["key"], r["data"])
    return rows


def brief_part() -> dict:
    """For the morning brief: open problems and what happened in the last 24 hours."""
    ev = q("""SELECT e.key, e.kind, e.text, i.data FROM health_events e LEFT JOIN health_issues i ON i.key=e.key
              WHERE e.at > now() - interval '24 hours' AND e.kind IN ('fixed','failed','escalated','autofix') ORDER BY e.id""")
    return {"open_problems": [r["title"] for r in open_issues() if r["level"] != "info"],
            "fixes_24h": [{"problem": title(e["key"], e["data"] or {}), "result": e["kind"], "note": e["text"][:200]} for e in ev]}


# ---------------- page and API ----------------
def _auth(request):
    from .main import page_auth
    page_auth(request)


@router.get("/health", response_class=HTMLResponse)
def page(request: Request, msg: str = ""):
    from .main import tpl
    _auth(request)
    host = read_host()
    events = q("SELECT * FROM health_events WHERE at > now() - interval '7 days' AND kind <> 'opened' ORDER BY id DESC LIMIT 100")
    for e in events:
        row = q1("SELECT data FROM health_issues WHERE key=%s", (e["key"],))
        e["title"] = title(e["key"], (row or {}).get("data") or {})
        e["kind_name"] = tr(EVENT_NAMES.get(e["kind"], e["kind"]))
    week = q1("""SELECT count(*) FILTER (WHERE kind='opened' AND key NOT IN ('reboot','model')) AS opened, count(*) FILTER (WHERE kind='autofix') AS autofix,
                        count(*) FILTER (WHERE kind='fixed') AS fixed, count(*) FILTER (WHERE kind IN ('failed','escalated')) AS failed
                 FROM health_events WHERE at > now() - interval '7 days'""")
    return tpl.TemplateResponse(request, "health.html", {
        "issues": open_issues(), "host": host, "events": events, "week": week, "maint": maintainer_state(host),
        "LEVEL_NAMES": LEVEL_NAMES, "FIX_NAMES": FIX_NAMES, "msg": msg, "help": "health"})


@router.post("/health/check")
def check_now(request: Request):
    from fastapi.responses import RedirectResponse
    _auth(request)
    import_fixes()
    run_checks()
    _last["check"] = time.time()
    return RedirectResponse("/health?msg=" + tr("Checked just now"), status_code=303)


@router.get("/api/health/fixable")
def api_fixable(request: Request):
    from .main import api_auth
    api_auth(request)
    import_fixes()
    from .i18n import lang
    return {"issues": fixable(), "lang": lang()}


@router.get("/api/health")
def api_health(request: Request):
    from .main import api_auth
    api_auth(request)
    return {"open": [{k: r[k] for k in ("key", "level", "title", "detail", "fix_status")} for r in open_issues()]}
