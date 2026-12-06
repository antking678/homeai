"""Platform service: settings pages, data browsing and the API used by the OpenClaw plugin and outside programs."""
import asyncio
import logging
import hashlib
import hmac
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import Body, Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import assistant, auth, bills, channels, chat, health, i18n, models, notify, rules, scheduler, tasks
from .i18n import LANGS, N_, tr
from .connectors import REGISTRY, ConnectorError
from .db import Jsonb, init_db, q, q1, seal, seal_existing, unseal

API_TOKEN = os.environ.get("PLATFORM_API_TOKEN", "")
HERE = Path(__file__).parent
MASK = "••••••"
log = logging.getLogger("main")


@asynccontextmanager
async def lifespan(app):
    init_db()
    q(notify.SCHEMA)
    q(tasks.SCHEMA)
    q(assistant.SCHEMA)
    q(auth.AUDIT_SCHEMA)
    q(bills.SCHEMA)
    q(chat.SCHEMA)
    q(health.SCHEMA)
    i18n.load()
    if (n := seal_existing()):
        log.info("encrypted %s secrets that were stored in plain text", n)
    try:
        log.info(assistant.write_workspace())  # rewrite the assistant prompts on every start (picks up template changes)
    except Exception:
        log.exception("write workspace failed")
    task = asyncio.create_task(scheduler.loop())
    yield
    task.cancel()


app = FastAPI(title="HomeAI platform", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
tpl = Jinja2Templates(directory=HERE / "templates")
tpl.env.globals.update(_=tr, lang=i18n.lang, LANGS=LANGS)
BAD_WORDS = ("fail", "error", "wrong", "too many", "not ", "must", "at least", "too simple", "失败", "出错", "不对", "太多",
             "不一样", "至少", "简单", "不要", "没")
tpl.env.tests["bad_msg"] = lambda m: any(w in (m or "").lower() for w in BAD_WORDS)


# ---------------- login ----------------
class NeedLogin(Exception):
    pass


class NeedSetup(Exception):
    pass


@app.exception_handler(NeedLogin)
def _need_login(request, exc):
    return RedirectResponse("/login", status_code=303)


@app.exception_handler(NeedSetup)
def _need_setup(request, exc):
    return RedirectResponse("/setup", status_code=303)


def page_auth(request: Request):
    if not auth.is_setup():
        raise NeedSetup()
    if not auth.session_ok(request):
        raise NeedLogin()


def api_auth(request: Request):
    if auth.session_ok(request):
        return
    if API_TOKEN and hmac.compare_digest(request.headers.get("authorization", ""), f"Bearer {API_TOKEN}"):
        return
    raise HTTPException(401, "unauthorized")


@app.get("/auth/check")
def auth_check(request: Request):
    """For the reverse proxy (guards the /openclaw console): 200 when logged in, otherwise a redirect."""
    if auth.is_setup() and auth.session_ok(request):
        return {"ok": True}
    return RedirectResponse("/login" if auth.is_setup() else "/setup", status_code=303)


@app.get("/tls-ok")
def tls_ok(domain: str = ""):
    """Caddy asks before issuing an on-demand local certificate: only sensible host names (LAN, .local, Tailscale)."""
    import re as _re
    if _re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,62}\.)*[a-z0-9-]{1,63}", domain.lower()) and len(domain) < 120:
        return {"ok": True}
    raise HTTPException(403, "no")


def _wait_msg(sec):
    return tr("Too many attempts. Try again in {n} min.", n=max(1, sec // 60))


@app.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    if auth.is_setup():
        return RedirectResponse("/login", status_code=303)
    return tpl.TemplateResponse(request, "setup.html", {"legacy": not os.environ.get("SETUP_CODE") and bool(os.environ.get("ADMIN_PASSWORD"))})


@app.post("/setup")
def setup_save(request: Request, code: str = Form(...), password: str = Form(...), password2: str = Form(...)):
    if auth.is_setup():
        return RedirectResponse("/login", status_code=303)
    ip = auth.client_ip(request)
    ctx = {"legacy": not os.environ.get("SETUP_CODE") and bool(os.environ.get("ADMIN_PASSWORD"))}
    if (w := auth.locked(ip)):
        return tpl.TemplateResponse(request, "setup.html", {**ctx, "error": _wait_msg(w)}, status_code=429)
    real = auth.setup_code()
    if not real or not hmac.compare_digest(code.strip().upper().replace(" ", ""), real.upper().replace(" ", "")):
        auth.failed(ip)
        auth.audit(request, "setup_code_wrong")
        return tpl.TemplateResponse(request, "setup.html", {**ctx, "error": tr("Wrong setup code")}, status_code=401)
    if (p := auth.password_problem(password, password2)):
        return tpl.TemplateResponse(request, "setup.html", {**ctx, "error": p, "code": code}, status_code=400)
    auth.set_password(password)
    auth.succeeded(ip)
    auth.audit(request, "password_set", "first setup")
    r = RedirectResponse("/?msg=" + quote(tr("Password set. Welcome!")), status_code=303)
    auth.login_cookie(r, request)
    return r


@app.post("/setup/lang")
def setup_lang(lang: str = Form(...)):
    """Language choice on the first-run page (only before a password exists)."""
    if not auth.is_setup():
        i18n.set_lang(lang)
    return RedirectResponse("/setup", status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if not auth.is_setup():
        return RedirectResponse("/setup", status_code=303)
    return tpl.TemplateResponse(request, "login.html", {})


@app.post("/login")
def login(request: Request, password: str = Form(...)):
    if not auth.is_setup():
        return RedirectResponse("/setup", status_code=303)
    ip = auth.client_ip(request)
    if (w := auth.locked(ip)):
        return tpl.TemplateResponse(request, "login.html", {"error": _wait_msg(w)}, status_code=429)
    if not auth.check_password(password):
        auth.failed(ip)
        auth.audit(request, "login_failed")
        return tpl.TemplateResponse(request, "login.html", {"error": tr("Wrong password")}, status_code=401)
    auth.succeeded(ip)
    auth.audit(request, "login", request.headers.get("user-agent", "")[:120])
    r = RedirectResponse("/", status_code=303)
    auth.login_cookie(r, request)
    return r


@app.get("/logout")
def logout(request: Request):
    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie(auth.COOKIE)
    return r


@app.get("/security", response_class=HTMLResponse, dependencies=[Depends(page_auth)])
def security_page(request: Request, msg: str = ""):
    a = q1("SELECT value FROM settings WHERE key='admin_auth'")["value"]
    log_rows = q("SELECT * FROM audit_log ORDER BY at DESC LIMIT 100")
    try:
        import json as _json
        backup = _json.loads(Path("/status/backup.json").read_text())
    except Exception:  # noqa: BLE001
        backup = None
    return tpl.TemplateResponse(request, "security.html", {"msg": msg, "set_at": a.get("set_at"), "log": log_rows, "backup": backup,
                                                           "min_len": auth.MIN_LEN, "help": "security"})


@app.post("/security/password", dependencies=[Depends(page_auth)])
def security_password(request: Request, current: str = Form(...), password: str = Form(...), password2: str = Form(...)):
    ip = auth.client_ip(request)
    if (w := auth.locked(ip)):
        return RedirectResponse("/security?msg=" + quote(_wait_msg(w)), status_code=303)
    if not auth.check_password(current):
        auth.failed(ip)
        auth.audit(request, "password_change_failed", "wrong current password")
        return RedirectResponse("/security?msg=" + quote(tr("Current password is wrong")), status_code=303)
    if (p := auth.password_problem(password, password2)):
        return RedirectResponse("/security?msg=" + quote(p), status_code=303)
    auth.set_password(password)
    auth.audit(request, "password_changed", "other devices signed out")
    r = RedirectResponse("/security?msg=" + quote(tr("Password changed. Other devices need to sign in again.")), status_code=303)
    auth.login_cookie(r, request)
    return r


OPENCLAW_PAGES = {"channels": "settings/channels"}


@app.get("/openclaw-open", dependencies=[Depends(page_auth)])
def openclaw_open(to: str = ""):
    """Open the OpenClaw console with the gateway token after # (never sent to a server or logged)."""
    return RedirectResponse(f"/openclaw/{OPENCLAW_PAGES.get(to, '')}#token=" + quote(os.environ.get("OPENCLAW_GATEWAY_TOKEN", "")),
                            status_code=303)


@app.post("/lang", dependencies=[Depends(page_auth)])
def set_lang(request: Request, lang: str = Form(...), back: str = Form("/")):
    i18n.set_lang(lang)
    try:
        assistant.write_workspace()  # prompts mention the reply language
    except Exception:  # noqa: BLE001
        log.exception("write workspace failed")
    return RedirectResponse(back if back.startswith("/") and not back.startswith("//") else "/", status_code=303)


@app.get("/healthz")
def healthz():
    q1("SELECT 1 AS x")
    return {"ok": True}


# ---------------- pages ----------------
def _connectors():
    rows = q("SELECT * FROM connectors ORDER BY id")
    for r in rows:
        cls = REGISTRY.get(r["kind"])
        r["label"] = cls.label if cls else r["kind"]
        r["running"] = scheduler.is_running(r["id"])
    return rows


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(page_auth)])
def home(request: Request, msg: str = ""):
    counts = q1("""SELECT (SELECT count(*) FROM records) AS records,
                          (SELECT count(*) FROM records WHERE record_type='mail') AS mail,
                          (SELECT count(*) FROM records WHERE record_type='chat') AS chat,
                          (SELECT count(*) FROM finance_transactions) AS tx,
                          (SELECT count(*) FROM finance_accounts) AS accounts,
                          (SELECT count(*) FROM people) AS people""")
    problems = [i for i in health.open_issues() if i["level"] != "info"]
    return tpl.TemplateResponse(request, "home.html", {"connectors": _connectors(), "kinds": REGISTRY, "counts": counts, "msg": msg,
                                                     "problems": problems,
                                                     "no_model": not models.primary_model(), "help": "connectors"})


@app.get("/connectors/new", response_class=HTMLResponse, dependencies=[Depends(page_auth)])
def connector_new(request: Request, kind: str):
    cls = REGISTRY.get(kind) or _404()
    row = {"id": None, "kind": kind, "name": cls.label, "enabled": False, "interval_min": cls.default_interval_min,
           "config": {}, "secrets": {}}
    return tpl.TemplateResponse(request, "connector.html", {"c": row, "cls": cls, "values": _values(cls, row), "runs": [], "help": kind})


@app.get("/connectors/{cid}", response_class=HTMLResponse, dependencies=[Depends(page_auth)])
def connector_edit(request: Request, cid: int, msg: str = ""):
    row = q1("SELECT * FROM connectors WHERE id=%s", (cid,)) or _404()
    cls = REGISTRY.get(row["kind"]) or _404()
    runs = q("SELECT * FROM connector_runs WHERE connector_id=%s ORDER BY id DESC LIMIT 20", (cid,))
    extra = {}
    if row["kind"] == "ingest_api":
        extra["ingest_url"] = f"{request.base_url}api/ingest/{scheduler.make(row).ensure_token()}"
    row["running"] = scheduler.is_running(cid)
    return tpl.TemplateResponse(request, "connector.html", {"c": row, "cls": cls, "values": _values(cls, row),
                                                             "runs": runs, "msg": msg, "help": row["kind"], **extra})


def _values(cls, row):
    vals = {}
    for f in cls.fields:
        if f.get("secret"):
            vals[f["key"]] = MASK if row["secrets"].get(f["key"]) else ""
        else:
            v = row["config"].get(f["key"])
            vals[f["key"]] = f.get("default", "") if v is None else v
    if cls.kind == "simplefin_bank" and row["secrets"].get("access_url"):
        vals["setup_token"] = tr("(exchanged for a long-term access URL)")
    return vals


@app.post("/connectors/save", dependencies=[Depends(page_auth)])
async def connector_save(request: Request):
    form = await request.form()
    kind = form.get("kind")
    cls = REGISTRY.get(kind) or _404()
    config, secrets = {}, {}
    for f in cls.fields:
        v = form.get(f["key"])
        if f["type"] == "bool":
            v = v == "on"
        elif f["type"] == "number":
            v = int(v) if v not in (None, "") else f.get("default")
        if f.get("secret"):
            if v and MASK not in v and not str(v).startswith("(") and not str(v).startswith("（"):
                secrets[f["key"]] = seal(v.strip())
        else:
            config[f["key"]] = v
    name = (form.get("name") or "").strip()
    if not name or name == cls.label:
        name = (config.get("username") or config.get("source_name") or cls.label) if kind in ("imap_mail", "ingest_api") else cls.label
        if kind == "imap_mail" and config.get("username"):
            name = config["username"]
    enabled = form.get("enabled") == "on"
    interval = int(form.get("interval_min") or cls.default_interval_min)
    cid = form.get("id")
    if cid:
        q("""UPDATE connectors SET name=%s, enabled=%s, interval_min=%s, config=%s, secrets = secrets || %s
             WHERE id=%s""", (name, enabled, interval, Jsonb(config), Jsonb(secrets), int(cid)))
    else:
        cid = q1("""INSERT INTO connectors(kind, name, enabled, interval_min, config, secrets)
                    VALUES (%s,%s,%s,%s,%s,%s) RETURNING id""",
                 (kind, name, enabled, interval, Jsonb(config), Jsonb(secrets)))["id"]
    return RedirectResponse(f"/connectors/{cid}?msg={_qs(tr('Saved'))}", status_code=303)


@app.post("/connectors/{cid}/test", dependencies=[Depends(page_auth)])
async def connector_test(cid: int):
    row = q1("SELECT * FROM connectors WHERE id=%s", (cid,)) or _404()
    try:
        msg = await asyncio.to_thread(scheduler.make(row).test)
    except Exception as e:
        msg = tr("Failed: {e}", e=e)
    return RedirectResponse(f"/connectors/{cid}?msg={_qs(msg)}", status_code=303)


@app.post("/connectors/{cid}/run", dependencies=[Depends(page_auth)])
async def connector_run(cid: int):
    asyncio.get_running_loop().run_in_executor(None, scheduler.run_now, cid, "manual")
    await asyncio.sleep(1.5)
    return RedirectResponse(f"/connectors/{cid}?msg={_qs(tr('Started. Refresh in a moment to see the result.'))}", status_code=303)


@app.post("/connectors/{cid}/reset", dependencies=[Depends(page_auth)])
def connector_reset(cid: int):
    q("UPDATE connectors SET state='{}' WHERE id=%s", (cid,))
    return RedirectResponse(f"/connectors/{cid}?msg={_qs(tr('Position cleared. The next run reads again from the first-run range (no duplicates).'))}", status_code=303)


@app.post("/connectors/{cid}/delete", dependencies=[Depends(page_auth)])
def connector_delete(cid: int):
    q("DELETE FROM connectors WHERE id=%s", (cid,))
    return RedirectResponse("/?msg=" + _qs(tr("Deleted (imported data is kept)")), status_code=303)


@app.get("/records", response_class=HTMLResponse, dependencies=[Depends(page_auth)])
def records_page(request: Request, source: str = "", type: str = "", kw: str = "", page: int = 1):
    where, params = ["true"], []
    if source:
        where.append("source=%s"); params.append(source)
    if type:
        where.append("record_type=%s"); params.append(type)
    if kw:
        where.append("(title || ' ' || content || ' ' || coalesce(sender_name,'') || ' ' || coalesce(thread_name,'')) ILIKE %s")
        params.append(f"%{kw}%")
    rows = q(f"""SELECT id, record_type, source, thread_name, sender, sender_name, direction, title,
                        left(content, 300) AS preview, category, priority, source_created_at
                 FROM records WHERE {' AND '.join(where)}
                 ORDER BY source_created_at DESC NULLS LAST, id DESC LIMIT 50 OFFSET %s""",
             params + [(max(page, 1) - 1) * 50])
    sources = q("SELECT source, count(*) AS n FROM records GROUP BY source ORDER BY source")
    return tpl.TemplateResponse(request, "records.html", {"rows": rows, "sources": sources, "f": {
        "source": source, "type": type, "kw": kw, "page": max(page, 1)}, "help": "records"})


@app.get("/finance", response_class=HTMLResponse, dependencies=[Depends(page_auth)])
def finance_page(request: Request, account: int = 0):
    accounts = q("SELECT * FROM finance_accounts ORDER BY org, name")
    tx = q("""SELECT t.*, a.name AS account_name, a.org FROM finance_transactions t JOIN finance_accounts a ON a.id=t.account_id
              WHERE (%s = 0 OR t.account_id = %s) ORDER BY t.posted DESC, t.id DESC LIMIT 200""", (account, account))
    return tpl.TemplateResponse(request, "finance.html", {"accounts": accounts, "tx": tx, "account": account, "help": "finance"})


# ---------------- push notifications ----------------
@app.get("/notify", response_class=HTMLResponse, dependencies=[Depends(page_auth)])
def notify_page(request: Request, msg: str = ""):
    chans = q("SELECT * FROM notify_channels ORDER BY id")
    for c in chans:
        cls = notify.CHANNELS.get(c["kind"])
        c["label"] = cls.label if cls else c["kind"]
    log = q("SELECT * FROM notifications ORDER BY id DESC LIMIT 30")
    return tpl.TemplateResponse(request, "notify.html", {"chans": chans, "kinds": notify.CHANNELS, "log": log,
                                                          "levels": notify.LEVEL_NAMES, "msg": msg, "help": "notify"})


def _chan_values(cls, row):
    vals = {}
    for f in cls.fields:
        if f.get("secret"):
            vals[f["key"]] = MASK if row["secrets"].get(f["key"]) else ""
        else:
            v = row["config"].get(f["key"])
            vals[f["key"]] = f.get("default", "") if v is None else v
    return vals


@app.get("/notify/new", response_class=HTMLResponse, dependencies=[Depends(page_auth)])
def notify_new(request: Request, kind: str = ""):
    return notify_edit(request, None, kind)


@app.get("/notify/{nid}", response_class=HTMLResponse, dependencies=[Depends(page_auth)])
def notify_edit(request: Request, nid: int | None = None, kind: str = "", msg: str = ""):
    if nid:
        row = q1("SELECT * FROM notify_channels WHERE id=%s", (nid,)) or _404()
    else:
        cls = notify.CHANNELS.get(kind) or _404()
        row = {"id": None, "kind": kind, "name": tr(cls.label).split(" (")[0].split("（")[0], "enabled": True, "min_level": "info",
               "quiet_start": None, "quiet_end": None, "config": {}, "secrets": {}}
    cls = notify.CHANNELS.get(row["kind"]) or _404()
    return tpl.TemplateResponse(request, "notify_edit.html", {"c": row, "cls": cls, "values": _chan_values(cls, row),
                                                               "levels": notify.LEVEL_NAMES, "msg": msg, "help": "notify"})


@app.post("/notify/save", dependencies=[Depends(page_auth)])
async def notify_save(request: Request):
    form = await request.form()
    cls = notify.CHANNELS.get(form.get("kind")) or _404()
    config, secrets = {}, {}
    for f in cls.fields:
        v = form.get(f["key"])
        if f["type"] == "bool":
            v = v == "on"
        if f.get("secret"):
            if v and MASK not in v:
                secrets[f["key"]] = seal(v.strip())
        else:
            config[f["key"]] = v
    hour = lambda k: int(form[k]) if (form.get(k) or "").strip().isdigit() else None
    vals = ((form.get("name") or cls.label).strip(), form.get("enabled") == "on", form.get("min_level") or "info",
            hour("quiet_start"), hour("quiet_end"), Jsonb(config), Jsonb(secrets))
    nid = form.get("id")
    if nid:
        q("""UPDATE notify_channels SET name=%s, enabled=%s, min_level=%s, quiet_start=%s, quiet_end=%s, config=%s,
             secrets = secrets || %s WHERE id=%s""", vals + (int(nid),))
    else:
        nid = q1("""INSERT INTO notify_channels(name, enabled, min_level, quiet_start, quiet_end, config, secrets, kind)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""", vals + (form.get("kind"),))["id"]
    return RedirectResponse(f"/notify/{nid}?msg={_qs(tr('Saved. Press “Send test” to check your phone gets it.'))}", status_code=303)


@app.post("/notify/{nid}/test", dependencies=[Depends(page_auth)])
async def notify_test(nid: int):
    r = await asyncio.to_thread(notify.send, tr("Test notification ✅"), tr("If this reached your phone, notifications are set up."), "info", "", None, "settings test", nid)
    res = r["results"][0] if r["results"] else {"ok": False, "error": "channel not found"}
    msg = tr("Sent. Check your phone.") if res.get("ok") else tr("Send failed: {e}", e=res.get("error"))
    return RedirectResponse(f"/notify/{nid}?msg={_qs(msg)}", status_code=303)


@app.post("/notify/{nid}/delete", dependencies=[Depends(page_auth)])
def notify_delete(nid: int):
    q("DELETE FROM notify_channels WHERE id=%s", (nid,))
    return RedirectResponse("/notify?msg=" + _qs(tr("Deleted")), status_code=303)


@app.post("/api/notify", dependencies=[Depends(api_auth)])
async def api_notify(body: dict = Body(...)):
    """Send a push (for OpenClaw, scheduled jobs, scripts).
    {"title": "...", "body": "...", "level": "info|important|urgent", "group": "group", "url": "opens on tap", "source": "who sent it"}"""
    if not body.get("title"):
        raise HTTPException(400, "title is required")
    return await asyncio.to_thread(notify.send, str(body["title"]), str(body.get("body") or ""),
                                   body.get("level") or "info", body.get("group") or "", body.get("url"),
                                   body.get("source") or "api")


# ---------------- help ----------------
HELP_TOPICS = {
    "start": N_("Getting started"),
    "connectors": N_("Sources: managing data sources"),
    "imap_mail": N_("E-mail (Gmail, iCloud, Yahoo, Outlook …)"),
    "simplefin_bank": N_("Bank sync (SimpleFIN)"),
    "bills": N_("Importing statements (CSV, OFX/QFX)"),
    "ingest_api": N_("Ingest API (push data from other programs)"),
    "ipad_wechat": N_("WeChat history (iPad backup)"),
    "notify": N_("Phone notifications (ntfy / Bark)"),
    "channels": N_("Chat apps: Telegram, WhatsApp, iMessage"),
    "records": N_("Records page"),
    "finance": N_("Money page"),
    "tasks": N_("Tasks page: to-dos, events, reminders"),
    "assistant": N_("Assistant page: name, style, morning brief"),
    "rules": N_("Rules page"),
    "models": N_("Models page: local and cloud models"),
    "security": N_("Security page: password and sign-ins"),
    "health": N_("Health: checks, automatic fixes, maintenance AI"),
}


@app.get("/help", response_class=HTMLResponse, dependencies=[Depends(page_auth)])
@app.get("/help/{topic}", response_class=HTMLResponse, dependencies=[Depends(page_auth)])
def help_page(request: Request, topic: str = "start"):
    if topic not in HELP_TOPICS:
        _404()
    folder = i18n.lang() if (HERE / "templates" / "help" / i18n.lang() / f"{topic}.html").exists() else "en"
    return tpl.TemplateResponse(request, f"help/{folder}/{topic}.html", {"topics": HELP_TOPICS, "topic": topic,
                                                                 "help": topic, "host": request.url.hostname})


# ---------------- API ----------------
@app.post("/api/ingest/{token}")
def api_ingest(token: str, body: dict = Body(...)):
    """Inbound push (authenticated by the ingest key, no login)."""
    row = next((r for r in q("SELECT * FROM connectors WHERE kind='ingest_api'")
                if hmac.compare_digest(str(unseal((r["secrets"] or {}).get("token")) or ""), token)), None)
    if not row:
        raise HTTPException(404, "invalid ingest key")
    if not row["enabled"]:
        raise HTTPException(403, "this ingest endpoint is disabled")
    try:
        return scheduler.make(row).accept(body)
    except ConnectorError as e:
        raise HTTPException(400, str(e))


@app.get("/api/records", dependencies=[Depends(api_auth)])
def api_records(kw: str = "", source: str = "", type: str = "", since: str = "", sender: str = "",
                thread: str = "", limit: int = 30):
    """Search records (for the OpenClaw plugin / agents)."""
    where, params = ["true"], []
    for col, val in (("source", source), ("record_type", type)):
        if val:
            where.append(f"{col}=%s"); params.append(val)
    if kw:
        where.append("(title || ' ' || content) ILIKE %s"); params.append(f"%{kw}%")
    if sender:
        where.append("(sender ILIKE %s OR sender_name ILIKE %s)"); params += [f"%{sender}%"] * 2
    if thread:
        where.append("(thread_name ILIKE %s OR thread_id=%s)"); params += [f"%{thread}%", thread]
    if since:
        where.append("source_created_at >= %s::timestamptz"); params.append(since)
    return q(f"""SELECT id, record_type, source, thread_name, sender, sender_name, direction, title,
                        left(content, 2000) AS content, category, priority, requires_action, requires_reply,
                        status, source_created_at
                 FROM records WHERE {' AND '.join(where)}
                 ORDER BY source_created_at DESC NULLS LAST LIMIT %s""", params + [min(max(limit, 1), 200)])


@app.get("/api/records/{rid}", dependencies=[Depends(api_auth)])
def api_record(rid: int):
    return q1("SELECT * FROM records WHERE id=%s", (rid,)) or _404()


@app.get("/api/finance/transactions", dependencies=[Depends(api_auth)])
def api_transactions(since: str = "", until: str = "", kw: str = "", account: str = "", limit: int = 100):
    where, params = ["true"], []
    if since:
        where.append("t.posted >= %s::date"); params.append(since)
    if until:
        where.append("t.posted <= %s::date"); params.append(until)
    if kw:
        where.append("(t.description || ' ' || t.payee || ' ' || t.memo) ILIKE %s"); params.append(f"%{kw}%")
    if account:
        where.append("(a.name ILIKE %s OR a.org ILIKE %s OR a.nickname ILIKE %s)"); params += [f"%{account}%"] * 3
    return q(f"""SELECT t.id, a.org, a.name AS account, t.posted, t.amount, t.currency, t.description, t.payee,
                        t.memo, t.pending, t.category, t.dup_of,
                        (t.dup_of IS NULL AND coalesce(t.category, '') <> 'transfer') AS counted
                 FROM finance_transactions t JOIN finance_accounts a ON a.id=t.account_id
                 WHERE {' AND '.join(where)} ORDER BY t.posted DESC LIMIT %s""", params + [min(max(limit, 1), 1000)])


@app.get("/api/finance/accounts", dependencies=[Depends(api_auth)])
def api_accounts():
    return q("SELECT id, source, org, name, nickname, currency, balance, available_balance, balance_date FROM finance_accounts WHERE NOT hidden ORDER BY org, name")


@app.get("/api/status", dependencies=[Depends(api_auth)])
def api_status():
    return [{k: r[k] for k in ("id", "kind", "name", "enabled", "last_run_at", "last_ok_at", "last_error", "running")}
            for r in _connectors()]


def _404():
    raise HTTPException(404, "not found")


def _qs(s: str) -> str:
    from urllib.parse import quote
    return quote(s[:600])


app.include_router(tasks.router)
app.include_router(bills.router)
app.include_router(chat.router)
app.include_router(channels.router)
app.include_router(health.router)
app.include_router(assistant.router)
app.include_router(models.router)
app.include_router(rules.router)
