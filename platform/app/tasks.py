"""To-dos, events, reminders, follow-ups, and the settings / rules tables.

One tasks table holds everything to remember:
  kind   todo (no fixed time) | event (has a time) | reminder (just a ping) | follow_up (track progress)
  role   act (you do it) | observe (waiting on someone: a reply, a delivery, a payment) | reminder
  status open | waiting | done | cancelled
Reminders are pushed by the platform at remind_at (no model involved); past one-off events close themselves.
"""
import datetime as dt
import logging
import re

from fastapi import APIRouter, Body, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import when
from .db import Jsonb, q, q1
from .i18n import N_, lang, tr

log = logging.getLogger("tasks")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id serial PRIMARY KEY,
  kind text NOT NULL DEFAULT 'todo',
  role text NOT NULL DEFAULT 'act',
  title text NOT NULL,
  notes text NOT NULL DEFAULT '',
  status text NOT NULL DEFAULT 'open',
  priority text NOT NULL DEFAULT 'normal',
  start_at timestamptz,
  due_at timestamptz,
  remind_at timestamptz,
  reminded_at timestamptz,
  repeat text NOT NULL DEFAULT '',
  next_review_at timestamptz,
  source text NOT NULL DEFAULT '',
  created_by text NOT NULL DEFAULT 'page',
  progress jsonb NOT NULL DEFAULT '[]',
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  done_at timestamptz
);
CREATE INDEX IF NOT EXISTS tasks_open_idx ON tasks (status, start_at, due_at);
CREATE INDEX IF NOT EXISTS tasks_title_trgm ON tasks USING gin (title gin_trgm_ops);
CREATE TABLE IF NOT EXISTS user_rules (
  id serial PRIMARY KEY,
  text text NOT NULL,
  active boolean NOT NULL DEFAULT true,
  created_by text NOT NULL DEFAULT 'page',
  created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE user_rules ADD COLUMN IF NOT EXISTS updated_at timestamptz;
ALTER TABLE user_rules ADD COLUMN IF NOT EXISTS ended_at timestamptz;
ALTER TABLE user_rules ADD COLUMN IF NOT EXISTS end_reason text;
ALTER TABLE user_rules ADD COLUMN IF NOT EXISTS ended_by text;
ALTER TABLE user_rules ADD COLUMN IF NOT EXISTS replaced_by int;
CREATE TABLE IF NOT EXISTS settings (
  key text PRIMARY KEY,
  value jsonb NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now()
);
"""

KINDS = {"todo": N_("To-do"), "event": N_("Event"), "reminder": N_("Reminder"), "follow_up": N_("Follow-up")}
ROLES = {"act": N_("I do it"), "observe": N_("Waiting on others"), "reminder": N_("Just remind me")}
STATUS = {"open": N_("Open"), "waiting": N_("Waiting"), "done": N_("Done"), "cancelled": N_("Cancelled")}
PRIORITY = {"low": N_("Low"), "normal": N_("Normal"), "high": N_("High"), "urgent": N_("Urgent")}
REPEAT = {"": N_("No repeat"), "daily": N_("Daily"), "weekly": N_("Weekly"), "monthly": N_("Monthly"), "yearly": N_("Yearly")}
AUTO_CLOSED = N_("Time passed, closed automatically")  # stored in progress; translated when shown
TIME_FIELDS = ("start_at", "due_at", "remind_at", "next_review_at")

router = APIRouter()


def _auth():
    from .main import api_auth, page_auth, tpl
    return api_auth, page_auth, tpl


# ---------------- settings (key/value) ----------------
def setting(key, default=None):
    r = q1("SELECT value FROM settings WHERE key=%s", (key,))
    return r["value"] if r else default


def set_setting(key, value):
    q("""INSERT INTO settings(key, value) VALUES (%s,%s)
         ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now()""", (key, Jsonb(value)))


# ---------------- core operations (shared by pages and API) ----------------
WEEK = "一二三四五六日"


def summary(t: dict) -> str:
    """One line for the assistant to quote back: #id title · time · reminder."""
    def f(x):
        x = x.astimezone()
        return f"{x:%m-%d} 周{WEEK[x.weekday()]} {x:%H:%M}" if lang() == "zh" else f"{x:%a %b} {x.day}, {x:%I:%M %p}".replace(" 0", " ")
    parts = [f"#{t['id']} {t['title']}"]
    if t.get("start_at"):
        parts.append(f(t["start_at"]))
    elif t.get("due_at"):
        parts.append(tr("due {t}", t=f(t["due_at"])))
    if t.get("remind_at") and t.get("status") in ("open", "waiting"):
        parts.append(tr("reminder {t}", t=f(t["remind_at"])) + (f" ({tr(REPEAT[t['repeat']])})" if t.get("repeat") else ""))
    if t.get("status") in ("done", "cancelled", "waiting"):
        parts.append(tr(STATUS[t["status"]]))
    return " · ".join(parts)


def _clean(d: dict) -> dict:
    out = {}
    if not d.get("repeat"):  # "every Monday 8am" / "每周一 8 点" carries the repeat inside the time
        for k in TIME_FIELDS:
            v = d.get(k)
            if isinstance(v, str):
                rep = when.repeat_of(v)
                if rep:
                    d["repeat"] = rep
    for k in ("kind", "role", "title", "notes", "status", "priority", "repeat", "source", *TIME_FIELDS):
        if k in d and d[k] is not None:
            v = d[k].strip() if isinstance(d[k], str) else d[k]
            if k in TIME_FIELDS:
                if v == "":
                    v = None
                elif isinstance(v, str):
                    parsed = when.parse(v)
                    if parsed is None:
                        raise HTTPException(400, f"cannot read the time '{v}'; write it like 'tomorrow 3pm', 'Monday 8:00' or '2026-12-07 15:00'")
                    v = parsed
            out[k] = v
    for k, allowed in (("kind", KINDS), ("role", ROLES), ("status", STATUS), ("priority", PRIORITY), ("repeat", REPEAT)):
        if k in out and out[k] not in allowed:
            raise HTTPException(400, f"{k} must be one of {'/'.join(x for x in allowed if x)}")
    return out


def find_similar(title: str, limit=3):
    return q("""SELECT id, kind, title, status, start_at, due_at, similarity(title, %s) AS sim FROM tasks
                WHERE status IN ('open','waiting') AND (similarity(title, %s) > 0.45 OR title = %s)
                ORDER BY sim DESC LIMIT %s""", (title, title, title, limit))


def create_task(d: dict, created_by="page", force=False) -> dict:
    d = _clean(d)
    if not d.get("title"):
        raise HTTPException(400, "title is required")
    if not force:
        dup = find_similar(d["title"])
        if dup:
            return {"created": False, "duplicate_of": dup,
                    "hint": "a similar open item exists. If it is the same thing, update it with task_update; if it really is different, add again with force=true."}
    kind = d.get("kind") or ("event" if d.get("start_at") else "todo")
    role = d.get("role") or ("reminder" if kind == "reminder" else "act")
    if kind == "event" and not d.get("start_at"):
        raise HTTPException(400, "an event needs start_at")
    if kind == "event" and not d.get("remind_at") and created_by == "assistant":
        # events get a default reminder (minutes set on the Assistant page), not left to the model
        mins = int((setting("assistant", {}) or {}).get("remind_before", 60) or 0)
        if mins:
            d["remind_at"] = q1("SELECT %s::timestamptz - make_interval(mins => %s) AS t", (d["start_at"], mins))["t"]
    if kind == "reminder" and not d.get("remind_at"):
        d["remind_at"] = d.get("start_at") or d.get("due_at")
        if not d["remind_at"]:
            raise HTTPException(400, "a reminder needs remind_at (when to remind)")
    row = q1("""INSERT INTO tasks(kind, role, title, notes, status, priority, start_at, due_at, remind_at, repeat,
                                  next_review_at, source, created_by)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
             (kind, role, d["title"][:300], d.get("notes", ""), d.get("status") or ("waiting" if role == "observe" else "open"),
              d.get("priority") or "normal", d.get("start_at"), d.get("due_at"), d.get("remind_at"), d.get("repeat", ""),
              d.get("next_review_at"), d.get("source", ""), created_by))
    return {"created": True, "summary": summary(row), "task": row}


def update_task(tid: int, d: dict, by="page") -> dict:
    cur = q1("SELECT * FROM tasks WHERE id=%s", (tid,))
    if not cur:
        raise HTTPException(404, f"no item #{tid}")
    progress = (d.pop("progress", None) or "").strip() if isinstance(d.get("progress"), str) else None
    d = _clean(d)
    sets, params = [], []
    for k, v in d.items():
        sets.append(f"{k}=%s"); params.append(v)
    if "remind_at" in d:
        sets.append("reminded_at=NULL")
    if d.get("status") in ("done", "cancelled"):
        sets.append("done_at=now()")
    elif d.get("status") in ("open", "waiting"):
        sets.append("done_at=NULL")
    if progress:
        sets.append("progress = progress || %s"); params.append(Jsonb([{"at": dt.datetime.now().astimezone().isoformat(timespec="minutes"), "by": by, "text": progress[:1000]}]))
    if not sets:
        return {"updated": False, "task": cur}
    sets.append("updated_at=now()")
    row = q1(f"UPDATE tasks SET {', '.join(sets)} WHERE id=%s RETURNING *", params + [tid])
    return {"updated": True, "summary": summary(row), "task": row}


def list_tasks(status="active", kind="", kw="", days=0, limit=50):
    where, params = ["true"], []
    if status == "active":
        where.append("status IN ('open','waiting')")
    elif status in STATUS:
        where.append("status=%s"); params.append(status)
    if kind in KINDS:
        where.append("kind=%s"); params.append(kind)
    if kw:
        where.append("(title ILIKE %s OR notes ILIKE %s)"); params += [f"%{kw}%"] * 2
    if days:
        where.append("COALESCE(start_at, due_at, remind_at) < now() + make_interval(days => %s)"); params.append(int(days))
    return q(f"""SELECT * FROM tasks WHERE {' AND '.join(where)}
                 ORDER BY (status IN ('open','waiting')) DESC, COALESCE(start_at, due_at, remind_at) NULLS LAST, id DESC
                 LIMIT %s""", params + [min(max(int(limit), 1), 300)])


def _advance(ts: dt.datetime, repeat: str) -> dt.datetime:
    if repeat == "daily":
        return ts + dt.timedelta(days=1)
    if repeat == "weekly":
        return ts + dt.timedelta(weeks=1)
    if repeat == "monthly":
        m = ts.month % 12 + 1
        y = ts.year + (ts.month == 12)
        for d in (ts.day, 30, 29, 28):
            try:
                return ts.replace(year=y, month=m, day=d)
            except ValueError:
                continue
    if repeat == "yearly":
        try:
            return ts.replace(year=ts.year + 1)
        except ValueError:
            return ts.replace(year=ts.year + 1, day=28)
    return ts


def tick():
    """Called every 30 s: send due reminders, move repeating ones on, close past events."""
    from . import notify
    due = q("""SELECT * FROM tasks WHERE status IN ('open','waiting') AND remind_at IS NOT NULL AND remind_at <= now()
               AND (reminded_at IS NULL OR reminded_at < remind_at) ORDER BY remind_at LIMIT 20""")
    for t in due:
        when = t["start_at"] or t["due_at"]
        body = t["notes"] or ""
        if when and t["kind"] != "reminder":
            body = f"{tr('Time')}: {when.astimezone().strftime('%m-%d %H:%M')}\n{body}".strip()
        level = "urgent" if t["priority"] == "urgent" else ("important" if t["priority"] == "high" else "info")
        try:
            notify.send(f"⏰ {t['title']}", body, level, tr("Reminders"), source=f"task:{t['id']}")
        except Exception:
            log.exception("reminder send failed")
        if t["repeat"]:
            nxt = t["remind_at"]
            now = dt.datetime.now(dt.timezone.utc)
            while nxt <= now:
                nxt = _advance(nxt, t["repeat"])
            shift = nxt - t["remind_at"]
            q("""UPDATE tasks SET reminded_at=now(), remind_at=%s,
                   start_at = start_at + %s, due_at = due_at + %s, updated_at=now() WHERE id=%s""",
              (nxt, shift, shift, t["id"]))
        else:
            q("UPDATE tasks SET reminded_at=now() WHERE id=%s", (t["id"],))
    # one-off events / reminders close themselves (events 12 h after start; reminders once sent)
    q("""UPDATE tasks SET status='done', done_at=now(), updated_at=now(),
           progress = progress || '[{"by":"system","text":"Time passed, closed automatically"}]'::jsonb
         WHERE status='open' AND repeat='' AND (
           (kind='event' AND start_at < now() - interval '12 hours') OR
           (kind='reminder' AND reminded_at IS NOT NULL AND remind_at <= reminded_at))""")


def brief_data() -> dict:
    """Raw data for the morning brief: events today/tomorrow, due to-dos, waits to check on, last 24 h of messages and money, failing sources."""
    def rows(sql, p=()):
        return [{k: (v.astimezone().strftime("%m-%d %H:%M") if isinstance(v, dt.datetime) else v) for k, v in r.items()}
                for r in q(sql, p)]
    return {
        "now": dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %A"),
        "events_today_tomorrow": rows("""SELECT id, title, start_at, notes FROM tasks WHERE status='open' AND kind='event'
              AND start_at < date_trunc('day', now()) + interval '2 days' AND start_at >= now() - interval '2 hours'
              ORDER BY start_at"""),
        "todos_due_or_overdue": rows("""SELECT id, title, due_at, priority FROM tasks WHERE status='open' AND role='act'
              AND kind IN ('todo','follow_up') AND (due_at IS NULL OR due_at < date_trunc('day', now()) + interval '2 days')
              ORDER BY due_at NULLS LAST, priority DESC LIMIT 15"""),
        "waiting_to_review": rows("""SELECT id, title, next_review_at, notes FROM tasks WHERE status IN ('open','waiting')
              AND role='observe' AND next_review_at <= now() ORDER BY next_review_at LIMIT 10"""),
        "new_mail_24h": rows("""SELECT id, title, COALESCE(NULLIF(sender_name,''), sender) AS sender, source_created_at AS at
              FROM records WHERE record_type='mail' AND direction IS DISTINCT FROM 'out'
              AND source_created_at > now() - interval '24 hours' ORDER BY source_created_at DESC LIMIT 20"""),
        "chats_24h": rows("""SELECT thread_name, count(*) AS messages, max(source_created_at) AS last_at,
              (array_agg(left(content, 80) ORDER BY source_created_at DESC))[1] AS last_message
              FROM records WHERE record_type='chat' AND source_created_at > now() - interval '24 hours'
              GROUP BY thread_name ORDER BY max(source_created_at) DESC LIMIT 15"""),
        "transactions_24h": rows("""SELECT a.name AS account, t.posted, t.amount, t.description FROM finance_transactions t
              JOIN finance_accounts a ON a.id=t.account_id WHERE t.created_at > now() - interval '24 hours'
              ORDER BY abs(t.amount) DESC LIMIT 15"""),
        "source_errors": rows("SELECT name, last_error FROM connectors WHERE enabled AND last_error <> ''"),
        "user_rules": [r["text"] for r in q("SELECT text FROM user_rules WHERE active ORDER BY id")],
        "system_health": _health(),
    }


def _health():
    try:
        from .health import brief_part
        return brief_part()
    except Exception:  # noqa: BLE001
        return {}


# ---------------- API (for the assistant plugin) ----------------
@router.get("/api/tasks")
def api_list(request: Request, status: str = "active", kind: str = "", kw: str = "", days: int = 0, limit: int = 50):
    _auth()[0](request)
    return list_tasks(status, kind, kw, days, limit)


@router.post("/api/tasks")
def api_create(request: Request, body: dict = Body(...)):
    _auth()[0](request)
    force = bool(body.pop("force", False))
    return create_task(body, created_by=body.pop("created_by", "assistant"), force=force)


@router.patch("/api/tasks/{tid}")
def api_update(request: Request, tid: int, body: dict = Body(...)):
    _auth()[0](request)
    return update_task(tid, body, by="assistant")


@router.get("/api/rules")
def api_rules(request: Request):
    _auth()[0](request)
    return q("SELECT id, text, created_at FROM user_rules WHERE active ORDER BY id")


@router.post("/api/rules")
def api_rule_add(request: Request, body: dict = Body(...)):
    _auth()[0](request)
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "text is required")
    row = q1("INSERT INTO user_rules(text, created_by) VALUES (%s,'assistant') RETURNING id, text", (text[:1000],))
    if body.get("replaces"):
        from .rules import end_rule
        end_rule(int(body["replaces"]), "replaced", by="assistant", replaced_by=row["id"])
    from .assistant import write_workspace
    write_workspace()  # rules live in the prompts: effective from the next message
    return row


@router.get("/api/brief-data")
def api_brief(request: Request):
    _auth()[0](request)
    return brief_data()


# ---------------- pages ----------------
VIEWS = {
    "todo": (N_("To-dos"), "status IN ('open') AND role='act' AND kind IN ('todo','follow_up')"),
    "event": (N_("Events"), "status='open' AND kind='event'"),
    "reminder": (N_("Reminders"), "status='open' AND kind='reminder'"),
    "waiting": (N_("Waiting on others"), "status IN ('open','waiting') AND (role='observe' OR status='waiting')"),
    "done": (N_("Done"), "status IN ('done','cancelled')"),
}


def _local(ts):
    return ts.astimezone().strftime("%Y-%m-%dT%H:%M") if ts else ""


@router.get("/tasks", response_class=HTMLResponse)
def tasks_page(request: Request, view: str = "todo", msg: str = "", edit: int = 0):
    _, page_auth, tpl = _auth()
    page_auth(request)
    view = view if view in VIEWS else "todo"
    order = "done_at DESC" if view == "done" else "COALESCE(start_at, due_at, remind_at) NULLS LAST, id DESC"
    rows = q(f"SELECT * FROM tasks WHERE {VIEWS[view][1]} ORDER BY {order} LIMIT 200")
    counts = {k: q1(f"SELECT count(*) AS n FROM tasks WHERE {w}")["n"] for k, (_label, w) in VIEWS.items()}
    cur = q1("SELECT * FROM tasks WHERE id=%s", (edit,)) if edit else None
    return tpl.TemplateResponse(request, "tasks.html", {
        "rows": rows, "view": view, "views": VIEWS, "counts": counts, "msg": msg, "cur": cur, "local": _local,
        "now": dt.datetime.now(dt.timezone.utc),
        "KINDS": KINDS, "ROLES": ROLES, "STATUS": STATUS, "PRIORITY": PRIORITY, "REPEAT": REPEAT, "help": "tasks"})


@router.post("/tasks/save")
def tasks_save(request: Request, id: int = Form(0), title: str = Form(...), kind: str = Form("todo"),
               role: str = Form("act"), priority: str = Form("normal"), start_at: str = Form(""), due_at: str = Form(""),
               remind_at: str = Form(""), repeat: str = Form(""), notes: str = Form(""), view: str = Form("todo")):
    _auth()[1](request)
    d = {"title": title, "kind": kind, "role": role, "priority": priority, "start_at": start_at, "due_at": due_at,
         "remind_at": remind_at, "repeat": repeat, "notes": notes}
    try:
        if id:
            update_task(id, d, by="page")
            msg = tr("Saved")
        else:
            create_task(d, created_by="page", force=True)
            msg = tr("Added")
    except HTTPException as e:
        msg = tr("Save failed: {e}", e=e.detail)
    from urllib.parse import quote
    return RedirectResponse(f"/tasks?view={view}&msg={quote(msg)}", status_code=303)


@router.post("/tasks/{tid}/status")
def tasks_status(request: Request, tid: int, status: str = Form(...), view: str = Form("todo")):
    _auth()[1](request)
    update_task(tid, {"status": status}, by="page")
    return RedirectResponse(f"/tasks?view={view}", status_code=303)


@router.post("/tasks/{tid}/delete")
def tasks_delete(request: Request, tid: int, view: str = Form("todo")):
    _auth()[1](request)
    q("DELETE FROM tasks WHERE id=%s", (tid,))
    return RedirectResponse(f"/tasks?view={view}", status_code=303)
