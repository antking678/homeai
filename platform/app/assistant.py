"""Assistant settings: name, style, how to address you, about you → OpenClaw workspace prompt files; morning brief;
a test chat.

The prompt files (AGENTS.md / SOUL.md / IDENTITY.md / USER.md) are generated from the templates in prompts/ and written
to OpenClaw's workspace; OpenClaw uses them from the next message. Hand edits to those files are overwritten on the
next save: put additions in "Extra instructions", or change the templates in prompts/.
"""
import datetime as dt
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader

from .db import q, q1
from .i18n import N_, lang, tr
from .tasks import brief_data, set_setting, setting

log = logging.getLogger("assistant")
router = APIRouter()
OC_DIR = Path(os.environ.get("OPENCLAW_DIR", "/openclaw"))
OC_URL = os.environ.get("OPENCLAW_URL", "http://openclaw:18789")
OC_TOKEN = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "")
PROMPTS = Environment(loader=FileSystemLoader(Path(__file__).parent / "prompts"), keep_trailing_newline=True)

SCHEMA = """
CREATE TABLE IF NOT EXISTS briefs (
  id serial PRIMARY KEY,
  created_at timestamptz NOT NULL DEFAULT now(),
  trigger text NOT NULL DEFAULT 'schedule',
  ok boolean,
  seconds int,
  text text NOT NULL DEFAULT '',
  error text NOT NULL DEFAULT ''
);
"""

STYLES = {
    "concise": (N_("Concise"), N_("Concise: conclusion first, few adjectives; one sentence when one is enough.")),
    "warm": (N_("Warm"), N_("Warm: friendly, like a thoughtful old friend; a brief kind word with a reminder is fine, but no rambling.")),
    "lively": (N_("Lively"), N_("Lively: light and upbeat, an occasional emoji, but the facts stay exact.")),
    "formal": (N_("Formal"), N_("Formal: polished written language, like a professional personal secretary.")),
    "custom": (N_("Write my own"), ""),
}
NAME_IDEAS = ["Jarvis", "Alfred", "Friday", "Penny", "Sage", "Max", "Nova", "Ollie"]
EMOJI_IDEAS = ["🤖", "🦊", "🐱", "🌿", "⭐", "🧭", "📒", "🍵"]
DEFAULT_BRIEF = {
    "en": """Start with one sentence on the most important thing today.
Then these blocks, each with an emoji heading:
📅 Schedule: only items from events_today_tomorrow (time + what)
✅ To-dos: due or overdue
⏳ Waiting on others: ones worth a nudge
📬 New messages: what needs attention in new mail and chats. Only the important ones; skip ads, promotions and codes. Say who, what, and whether a reply is needed. Plans mentioned in chats that are not on the schedule yet go here, marked "not on the schedule"
💰 Money: large or unusual transactions
⚠️ Problems: failing data sources and system_health (open problems; what was fixed overnight, one line each)
Leave out blocks with nothing in them; never write "none". Mention each thing once. At most 250 words. No greeting, no closing summary.""",
    "zh": """第一行用一句话总结今天最要紧的事。
然后按下面顺序分块，每块用一个 emoji 小标题：
📅 日程：只列数据里 events_today_tomorrow 的（时间 + 事情）
✅ 待办：到期或逾期的
⏳ 等别人：该问问进展的
📬 新消息：新邮件和聊天里需要注意的。只挑重要的，广告、促销、验证码不写；说清是谁、什么事、要不要回复。聊天里提到但还没记进日程的约定，写在这里并注明"未记入日程"
💰 收支：大额或异常的
⚠️ 故障：出错的数据源和 system_health（还没解决的问题；夜里自动修好了什么，各一行）
没有内容的块整块省略，不要写"无"。同一件事只出现一次。全文不超过 400 字。不要寒暄，不要结尾总结。""",
}
LANG_NAME = {"en": "English", "zh": "Simplified Chinese"}

DEFAULTS = {
    "name": "", "emoji": "", "style": "concise", "style_custom": "", "user_call": "", "about": "",
    "extra": "", "remind_before": 60,
    "brief_enabled": False, "brief_time": "07:30", "brief_format": "",  # "" = the default for the current language
}


def get() -> dict:
    s = dict(DEFAULTS)
    s.update(setting("assistant", {}) or {})
    if s["user_call"] == "你":  # old default
        s["user_call"] = ""
    return s


def brief_format(a: dict) -> str:
    f = (a.get("brief_format") or "").strip()
    return DEFAULT_BRIEF[lang()] if not f or f in (x.strip() for x in DEFAULT_BRIEF.values()) else f


# ---------------- prompt files ----------------
def render_files(a: dict) -> dict[str, str]:
    a = dict(a)
    a["name"] = a["name"] or tr("Assistant")
    a["user_call"] = a["user_call"] or tr("the user")
    style_text = a["style_custom"] if a["style"] == "custom" and a["style_custom"].strip() else STYLES.get(a["style"], STYLES["concise"])[1]
    rules = q("SELECT id, text FROM user_rules WHERE active ORDER BY id")
    ctx = {"a": a, "style_text": style_text, "rules": rules, "tz": os.environ.get("TZ", ""), "language": LANG_NAME[lang()]}
    return {f: PROMPTS.get_template(f).render(**ctx).strip() + "\n" for f in ("AGENTS.md", "SOUL.md", "IDENTITY.md", "USER.md")}


def write_workspace() -> str:
    """Write the prompts into the OpenClaw workspace. Returns a short result message."""
    ws = OC_DIR / "workspace"
    if not ws.is_dir():
        return tr("OpenClaw workspace not found: {ws}", ws=ws)
    st = ws.stat()
    orig = ws / ".original"
    if not orig.exists():  # first time: keep OpenClaw's own default files for reference
        orig.mkdir()
        for f in ("AGENTS.md", "SOUL.md", "IDENTITY.md", "USER.md", "BOOTSTRAP.md", "TOOLS.md", "HEARTBEAT.md"):
            if (ws / f).exists():
                (orig / f).write_bytes((ws / f).read_bytes())
        os.chown(orig, st.st_uid, st.st_gid)
    for name, text in render_files(get()).items():
        p = ws / name
        tmp = ws / f".{name}.tmp"
        tmp.write_text(text, encoding="utf-8")
        os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, p)
    # BOOTSTRAP.md is OpenClaw's "pick a name" first-chat ritual; the name is set on the settings page
    (ws / "BOOTSTRAP.md").unlink(missing_ok=True)
    set_setting("workspace_written_at", dt.datetime.now().isoformat(timespec="seconds"))
    return tr("Assistant prompts written")


# ---------------- calling OpenClaw ----------------
def ask_agent(message: str, session: str, model: str = "", timeout: int = 600) -> dict:
    """Run one assistant turn through OpenClaw's /v1/chat/completions (full prompts and tools)."""
    headers = {"Authorization": f"Bearer {OC_TOKEN}", "Content-Type": "application/json",
               "x-openclaw-session-key": session}
    if model:
        headers["x-openclaw-model"] = model
    body = json.dumps({"model": "openclaw/default", "stream": False,
                       "messages": [{"role": "user", "content": message}]}).encode()
    req = urllib.request.Request(f"{OC_URL}/v1/chat/completions", data=body, headers=headers, method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
        text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
        return {"ok": bool(text), "text": text, "error": "" if text else tr("The assistant returned nothing"), "seconds": round(time.time() - t0)}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:500]
        if e.code == 404:
            detail = "OpenClaw chat endpoint is off (gateway.http.endpoints.chatCompletions.enabled)"
        return {"ok": False, "text": "", "error": f"OpenClaw returned {e.code}: {detail}", "seconds": round(time.time() - t0)}
    except Exception as e:
        return {"ok": False, "text": "", "error": tr("Cannot reach OpenClaw: {e}", e=e), "seconds": round(time.time() - t0)}


def brief_prompt(a: dict) -> str:
    data = brief_data()
    who = a["user_call"] or "the user"
    return (f"[Scheduled task: morning brief] It is now {data['now']}. Below is the data the platform collected (JSON); "
            f"no need to call tools.\nWrite today's morning brief for {who} in {LANG_NAME[lang()]}. Output only the brief.\n\n"
            f"Format:\n{brief_format(a)}\n\nData:\n{json.dumps(data, ensure_ascii=False, default=str)}")


def tidy_brief(text: str) -> str:
    """Drop empty blocks the model wrote ("📅 Schedule: none", a lone "none"), squeeze blank lines."""
    lines = [ln for ln in text.splitlines()
             if not re.fullmatch(r"(?i)\s*(\S+\s*)?[^：:\n]{0,24}[：:]\s*(无|暂无|没有|-|none|nothing|n/a|none today)[。.]?\s*", ln)
             and not re.fullmatch(r"(?i)\s*[-•·]?\s*(无|暂无|none|nothing|n/a)[。.]?\s*", ln)]
    # a heading line (ending in a colon) with nothing after it goes too
    out = []
    for i, ln in enumerate(lines):
        if re.search(r"[：:]\s*$", ln):
            rest = [x for x in lines[i + 1:] if x.strip()]
            if not rest or re.search(r"[：:]\s*$", rest[0]):
                continue
        out.append(ln)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


_brief_lock = threading.Lock()


def run_brief(trigger="schedule", push=True) -> dict:
    from . import notify
    if not _brief_lock.acquire(blocking=False):
        return {"ok": False, "error": tr("A brief is already being written")}
    try:
        a = get()
        res = ask_agent(brief_prompt(a), f"platform-brief-{dt.date.today():%Y%m%d}-{int(time.time())}")
        if res["ok"]:
            res["text"] = tidy_brief(res["text"])
        q("INSERT INTO briefs(trigger, ok, seconds, text, error) VALUES (%s,%s,%s,%s,%s)",
          (trigger, res["ok"], res["seconds"], res["text"], res["error"]))
        if res["ok"] and push:
            day = f"{dt.date.today():%m月%d日}" if lang() == "zh" else f"{dt.date.today():%a %b} {dt.date.today().day}"
            notify.send(tr("{name} · morning brief, {day}", name=a["name"] or tr("Assistant"), day=day), res["text"], "info",
                        tr("Morning brief"), source="brief")
        elif not res["ok"] and trigger == "schedule":
            notify.send(tr("The morning brief failed"), res["error"][:300], "important", tr("Platform status"), source="brief")
        q("DELETE FROM briefs WHERE id < (SELECT max(id) - 100 FROM briefs)")
        return res
    finally:
        _brief_lock.release()


def tick():
    """Called every 30 s: write the brief in the background at brief time (once a day; skipped if 3 h late)."""
    a = get()
    if not a["brief_enabled"]:
        return
    now = dt.datetime.now()
    try:
        h, m = map(int, a["brief_time"].split(":"))
    except ValueError:
        return
    at = now.replace(hour=h, minute=m, second=0, microsecond=0)
    today = now.strftime("%Y-%m-%d")
    if at <= now < at + dt.timedelta(hours=3) and setting("brief_last_date") != today:
        set_setting("brief_last_date", today)
        threading.Thread(target=run_brief, args=("schedule",), daemon=True).start()


# ---------------- pages ----------------
def _ctx(request, **kw):
    a = get()
    return {"a": a, "styles": STYLES, "names": NAME_IDEAS, "emojis": EMOJI_IDEAS, "brief_text": brief_format(a),
            "rules": q("SELECT * FROM user_rules WHERE active ORDER BY id"),
            "briefs": q("SELECT * FROM briefs ORDER BY id DESC LIMIT 5"),
            "files": render_files(a), "written_at": setting("workspace_written_at"), "help": "assistant", **kw}


@router.get("/assistant", response_class=HTMLResponse)
def page(request: Request, msg: str = ""):
    from .main import page_auth, tpl
    page_auth(request)
    return tpl.TemplateResponse(request, "assistant.html", _ctx(request, msg=msg))


def _back(msg, anchor=""):
    from urllib.parse import quote
    return RedirectResponse(f"/assistant?msg={quote(msg)}{anchor}", status_code=303)


@router.post("/assistant/save")
def save(request: Request, name: str = Form(""), emoji: str = Form(""), style: str = Form("concise"),
         style_custom: str = Form(""), user_call: str = Form(""), about: str = Form(""), extra: str = Form(""),
         remind_before: int = Form(60)):
    from .main import page_auth
    page_auth(request)
    a = get()
    a.update(name=name.strip()[:20], emoji=emoji.strip()[:4], style=style if style in STYLES else "concise",
             style_custom=style_custom.strip()[:500], user_call=user_call.strip()[:20],
             about=about.strip()[:3000], extra=extra.strip()[:3000], remind_before=max(0, min(remind_before, 1440)))
    set_setting("assistant", a)
    return _back(write_workspace() + tr(". Effective from the next message."))


@router.post("/assistant/brief")
def save_brief(request: Request, brief_enabled: str = Form(""), brief_time: str = Form("08:00"),
               brief_format: str = Form("")):
    from .main import page_auth
    page_auth(request)
    a = get()
    if not re.fullmatch(r"\d{1,2}:\d{2}", brief_time.strip()):
        return _back(tr("Not saved: the time should look like 07:30"), "#brief")
    a.update(brief_enabled=bool(brief_enabled), brief_time=brief_time.strip(),
             brief_format=brief_format.strip()[:3000])
    set_setting("assistant", a)
    return _back(tr("Morning brief settings saved"), "#brief")


@router.post("/assistant/brief/run")
def brief_now(request: Request):
    from .main import page_auth
    page_auth(request)
    res = run_brief("manual", push=True)
    return _back(tr("Brief written and sent ({s} s)", s=res.get("seconds")) if res["ok"] else tr("The brief failed: {e}", e=res["error"]), "#brief")
