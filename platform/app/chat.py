"""Chat page: talk to the assistant from any browser (phone or computer) on the settings site.

Each conversation is one OpenClaw session (key platform-chat-<id>), so the assistant keeps the context of the
conversation. Messages are also stored here so the page can show history. Same model, prompts and tools as every
other channel.
"""
import asyncio
import logging

from fastapi import APIRouter, Body, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .db import q, q1
from .i18n import tr

log = logging.getLogger("chat")
router = APIRouter()

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_threads (
  id serial PRIMARY KEY,
  title text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS chat_messages (
  id bigserial PRIMARY KEY,
  thread_id int NOT NULL REFERENCES chat_threads(id) ON DELETE CASCADE,
  role text NOT NULL,                 -- user | assistant | error
  text text NOT NULL,
  seconds int,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS chat_messages_thread ON chat_messages (thread_id, id);
"""
MAX_LEN = 8000
_busy: set[int] = set()


def _auth(request):
    from .main import page_auth
    page_auth(request)


def _threads():
    return q("""SELECT t.id, t.title, t.updated_at, count(m.id) AS n FROM chat_threads t
                LEFT JOIN chat_messages m ON m.thread_id = t.id GROUP BY t.id ORDER BY t.updated_at DESC LIMIT 50""")


@router.get("/chat", response_class=HTMLResponse)
def page(request: Request, t: int = 0):
    from .main import tpl
    from .models import primary_model
    from .assistant import get
    _auth(request)
    threads = _threads()
    if not t and threads:
        t = threads[0]["id"]
    cur = q1("SELECT * FROM chat_threads WHERE id=%s", (t,)) if t else None
    msgs = q("SELECT role, text, seconds, created_at FROM chat_messages WHERE thread_id=%s ORDER BY id", (t,)) if cur else []
    a = get()
    return tpl.TemplateResponse(request, "chat.html", {"threads": threads, "cur": cur, "msgs": msgs, "a": a,
                                                       "no_model": not primary_model(), "help": "assistant"})


@router.post("/chat/new")
def new(request: Request):
    _auth(request)
    return RedirectResponse("/chat?t=0#new", status_code=303)


@router.post("/chat/{tid}/delete")
def delete(request: Request, tid: int):
    _auth(request)
    q("DELETE FROM chat_threads WHERE id=%s", (tid,))
    return RedirectResponse("/chat", status_code=303)


@router.post("/api/chat/send")
async def send(request: Request, body: dict = Body(...)):
    """{"thread": id or 0, "text": "..."} → {"thread": id, "reply": "...", "ok": bool, "seconds": n}"""
    _auth(request)
    from .assistant import ask_agent
    text = str(body.get("text") or "").strip()[:MAX_LEN]
    if not text:
        return JSONResponse({"ok": False, "error": tr("Empty message")}, status_code=400)
    tid = int(body.get("thread") or 0)
    if not tid or not q1("SELECT 1 FROM chat_threads WHERE id=%s", (tid,)):
        tid = q1("INSERT INTO chat_threads(title) VALUES (%s) RETURNING id", (text[:60],))["id"]
    if tid in _busy:
        return JSONResponse({"ok": False, "thread": tid, "error": tr("Still answering the previous message")}, status_code=409)
    _busy.add(tid)
    try:
        q("INSERT INTO chat_messages(thread_id, role, text) VALUES (%s,'user',%s)", (tid, text))
        res = await asyncio.to_thread(ask_agent, text, f"platform-chat-{tid}", "", 600)
        role, out = ("assistant", res["text"]) if res["ok"] else ("error", res["error"])
        q("INSERT INTO chat_messages(thread_id, role, text, seconds) VALUES (%s,%s,%s,%s)", (tid, role, out, res["seconds"]))
        q("UPDATE chat_threads SET updated_at=now() WHERE id=%s", (tid,))
        return {"ok": res["ok"], "thread": tid, "reply": out, "seconds": res["seconds"]}
    finally:
        _busy.discard(tid)
