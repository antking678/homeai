"""Scheduler: every 30 s, due connectors run in a background thread (one run per connector at a time)."""
import asyncio
import logging
import threading
import traceback

from .connectors import REGISTRY
from .db import Jsonb, q, q1
from .i18n import tr

log = logging.getLogger("scheduler")
_running: set[int] = set()
_lock = threading.Lock()


def make(row):
    cls = REGISTRY.get(row["kind"])
    if not cls:
        raise ValueError(f"unknown connector type {row['kind']}")
    return cls(row)


def run_now(connector_id: int, trigger="manual") -> dict:
    """Run once, synchronously (call from a thread). Returns the run result."""
    with _lock:
        if connector_id in _running:
            return {"ok": False, "error": tr("Already running")}
        _running.add(connector_id)
    run = q1("INSERT INTO connector_runs(connector_id, trigger) VALUES (%s,%s) RETURNING id", (connector_id, trigger))
    try:
        row = q1("SELECT * FROM connectors WHERE id=%s", (connector_id,))
        stats = make(row).run() or {}
        q("UPDATE connector_runs SET finished_at=now(), ok=true, stats=%s WHERE id=%s", (Jsonb(stats), run["id"]))
        q("UPDATE connectors SET last_run_at=now(), last_ok_at=now(), last_error='' WHERE id=%s", (connector_id,))
        return {"ok": True, "stats": stats}
    except Exception as e:
        msg = str(e) or e.__class__.__name__
        prev = q1("SELECT name, last_error FROM connectors WHERE id=%s", (connector_id,))
        log.warning("connector %s failed: %s\n%s", connector_id, msg, traceback.format_exc())
        q("UPDATE connector_runs SET finished_at=now(), ok=false, error=%s WHERE id=%s", (msg[:2000], run["id"]))
        q("UPDATE connectors SET last_run_at=now(), last_error=%s WHERE id=%s", (msg[:2000], connector_id))
        if prev and not prev["last_error"] and trigger == "schedule":
            # notify once when a source goes from OK to failing (not again while it keeps failing)
            try:
                from . import notify
                notify.send(tr("Data source failing: {name}", name=prev["name"]), msg[:500], "important", tr("Platform status"), source="scheduler")
            except Exception:
                log.exception("notify failed")
        return {"ok": False, "error": msg}
    finally:
        with _lock:
            _running.discard(connector_id)


def is_running(connector_id: int) -> bool:
    return connector_id in _running


async def loop():
    # runs left unfinished by a restart are marked as interrupted
    q("UPDATE connector_runs SET finished_at=now(), ok=false, error='interrupted by a restart' WHERE finished_at IS NULL")
    while True:
        try:
            due = q("""SELECT id FROM connectors
                       WHERE enabled AND interval_min > 0
                         AND (last_run_at IS NULL OR last_run_at < now() - make_interval(mins => interval_min))""")
            for r in due:
                if r["id"] not in _running:
                    asyncio.get_running_loop().run_in_executor(None, run_now, r["id"], "schedule")
            # due reminders, morning brief
            from . import assistant, health, tasks
            for fn in (tasks.tick, assistant.tick, health.tick):
                try:
                    await asyncio.get_running_loop().run_in_executor(None, fn)
                except Exception:
                    log.exception("%s failed", fn.__module__)
            # keep the last 200 runs per connector
            q("""DELETE FROM connector_runs WHERE id IN (
                   SELECT id FROM (SELECT id, row_number() OVER (PARTITION BY connector_id ORDER BY id DESC) rn
                                   FROM connector_runs) x WHERE rn > 200)""")
        except Exception:
            log.exception("scheduler tick failed")
        await asyncio.sleep(30)
