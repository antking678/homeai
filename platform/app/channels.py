"""Chat channels: talk to the assistant from Telegram, WhatsApp or iMessage.

OpenClaw runs the channels; this page only writes their settings into openclaw.json (hot-reloaded) and uses the
gateway's internal admin RPC (admin-http-rpc plugin, reachable only on the Docker network) for channel status and
WhatsApp logout. Every channel is set to "owner only": direct messages from the owner's own account, no groups,
no config changes from chat.

- Telegram: the owner makes a bot with @BotFather and pastes its token. Before OpenClaw starts polling, the platform
  reads the bot's updates itself to learn the owner's numeric user id (the owner sends the bot one message).
- WhatsApp: WhatsApp Web linking by QR. Either the owner's own number ("message yourself" chat) or a separate number
  for the assistant, with the owner's number allowed. The QR is shown by OpenClaw's own console (Settings → Channels):
  its login call needs a WebSocket operator session; through admin-http-rpc it fails a registry check.
- iMessage: needs a Mac that stays on and is signed in to Messages. OpenClaw runs `imsg` on it over SSH with a key
  that the Mac only accepts for running imsg.
"""
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .db import seal, unseal
from .i18n import N_, tr
from .models import _ensure, _path, load_conf, save_conf
from .tasks import set_setting, setting

log = logging.getLogger("channels")
router = APIRouter()

OC_URL = os.environ.get("OPENCLAW_URL", "http://openclaw:18789")
OC_TOKEN = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "")
OC_DIR = Path(os.environ.get("OPENCLAW_DIR", "/openclaw"))          # = /home/node/.openclaw inside OpenClaw
OC_HOME = "/home/node/.openclaw"
IM_DIR = OC_DIR / "homeai" / "imessage"
TG_API = "https://api.telegram.org"

CHANNELS = {
    "telegram": {"label": "Telegram", "icon": "send",
                 "desc": N_("Free and easiest: you make your own bot in two minutes and chat with it on any phone or computer.")},
    "whatsapp": {"label": "WhatsApp", "icon": "chat",
                 "desc": N_("Link a WhatsApp account by scanning a QR code: your own number (you message yourself) or a separate one.")},
    "imessage": {"label": "iMessage", "icon": "chat",
                 "desc": N_("Text the assistant from your iPhone's Messages app. Needs a Mac that stays on, signed in to Messages with its own Apple ID.")},
}
OWNER_ONLY = {"dmPolicy": "allowlist", "groupPolicy": "disabled", "configWrites": False}


def _auth(request):
    from .main import page_auth
    page_auth(request)


# ---------------- OpenClaw admin RPC ----------------
def rpc(method: str, params: dict | None = None, timeout: int = 30) -> dict:
    req = urllib.request.Request(f"{OC_URL}/api/v1/admin/rpc", method="POST",
                                 data=json.dumps({"method": method, "params": params or {}}).encode(),
                                 headers={"Authorization": f"Bearer {OC_TOKEN}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise RuntimeError(tr("OpenClaw's admin interface is off. Run homeai update on this machine.")) from None
        try:
            d = json.loads(e.read())
        except Exception:  # noqa: BLE001
            raise RuntimeError(f"OpenClaw HTTP {e.code}") from None
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(tr("Cannot reach OpenClaw: {e}", e=e)) from None
    if not d.get("ok"):
        raise RuntimeError((d.get("error") or {}).get("message") or "OpenClaw error")
    return d.get("payload") or {}


def channel_status() -> dict:
    try:
        return (rpc("channels.status", {}, timeout=15).get("channels") or {})
    except RuntimeError as e:
        return {"_error": str(e)}


def _conf_channel(c, ch):
    return _path(c, "channels", ch, default={}) or {}


def _write_channel(ch: str, values: dict | None):
    """values=None turns the channel off; otherwise merges values + owner-only policy and turns it on."""
    c = load_conf()
    cur = _ensure(c, "channels", ch)
    if values is None:
        cur["enabled"] = False
    else:
        cur.update(values)
        cur.update(OWNER_ONLY)
        cur["enabled"] = True
        _ensure(c, "plugins", "entries", ch)["enabled"] = True
        allow = _ensure(c, "plugins").setdefault("allow", [])
        if isinstance(allow, list) and ch not in allow:
            allow.append(ch)
    save_conf(c)


def _summary(ch: str, conf: dict, st: dict) -> dict:
    s = st.get(ch) or {}
    on = bool(conf.get("enabled")) and bool(conf.get("allowFrom"))
    state = "off"
    if on:
        if ch == "whatsapp" and s.get("linked") is False:
            state = "link"
        elif s.get("lastError"):
            state = "error"
        elif (s.get("running") or s.get("connected")) and not s.get("restartPending"):
            state = "on"
        else:
            state = "starting"
    return {"id": ch, **CHANNELS[ch], "on": on, "state": state, "error": s.get("lastError") or "",
            "owner": ", ".join(str(x) for x in conf.get("allowFrom") or []),
            "last_in": s.get("lastInboundAt"), "linked": s.get("linked")}


# ---------------- page ----------------
@router.get("/channels", response_class=HTMLResponse)
def page(request: Request, msg: str = "", ch: str = ""):
    from .main import tpl
    _auth(request)
    c = load_conf()
    st = channel_status()
    items = [_summary(k, _conf_channel(c, k), st) for k in CHANNELS]
    tg = setting("tg_pending") or {}
    im = _conf_channel(c, "imessage")
    return tpl.TemplateResponse(request, "channels.html", {
        "items": items, "msg": msg, "open": ch, "rpc_error": st.get("_error", ""),
        "tg_bot": tg.get("username", ""), "tg_name": tg.get("name", ""),
        "wa": _conf_channel(c, "whatsapp"), "im": im, "im_pub": _im_pub(), "im_script": _im_script(),
        "im_host": setting("im_host") or {}, "help": "channels"})


def _back(msg="", ch=""):
    q = urllib.parse.urlencode({k: v for k, v in (("msg", msg), ("ch", ch)) if v})
    return RedirectResponse("/channels" + ("?" + q if q else "") + (f"#{ch}" if ch else ""), status_code=303)


@router.post("/channels/{ch}/off")
def turn_off(request: Request, ch: str):
    _auth(request)
    if ch not in CHANNELS:
        return _back()
    if ch == "whatsapp":
        try:
            rpc("channels.logout", {"channel": "whatsapp"}, timeout=30)
        except RuntimeError as e:
            log.warning("whatsapp logout: %s", e)
    c = load_conf()
    cur = _ensure(c, "channels", ch)
    cur["enabled"] = False
    if ch == "telegram":
        cur.pop("botToken", None)
        set_setting("tg_pending", None)
    save_conf(c)
    return _back(tr("{x} disconnected", x=CHANNELS[ch]["label"]), ch)


# ---------------- Telegram ----------------
def _tg(token: str, method: str, **params):
    url = f"{TG_API}/bot{token}/{method}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read())
        except Exception:  # noqa: BLE001
            d = {"ok": False, "description": f"HTTP {e.code}"}
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(tr("Cannot reach Telegram: {e}", e=e)) from None
    if not d.get("ok"):
        if d.get("error_code") == 401 or "Unauthorized" in str(d.get("description")):
            raise RuntimeError(tr("Telegram does not accept this token. Copy it again from @BotFather."))
        raise RuntimeError(str(d.get("description") or "Telegram error"))
    return d.get("result")


def _tg_token() -> str:
    t = (setting("tg_pending") or {}).get("token")
    return unseal(t) if t else ""


@router.post("/channels/telegram/token")
def tg_token(request: Request, token: str = Form("")):
    _auth(request)
    token = token.strip()
    if not re.fullmatch(r"\d{5,}:[A-Za-z0-9_-]{30,}", token):
        return _back(tr("That doesn't look like a bot token (it looks like 123456789:AAH…)."), "telegram")
    try:
        me = _tg(token, "getMe")
        # OpenClaw must not poll this bot while we look for the owner's message
        c = load_conf()
        if _path(c, "channels", "telegram", "enabled"):
            _ensure(c, "channels", "telegram")["enabled"] = False
            save_conf(c)
            time.sleep(2)
        _tg(token, "deleteWebhook")
    except RuntimeError as e:
        return _back(str(e), "telegram")
    set_setting("tg_pending", {"token": seal(token), "username": me.get("username", ""), "name": me.get("first_name", "")})
    return _back(tr("Bot @{u} found. Now send it any message from your own Telegram.", u=me.get("username", "")), "telegram")


@router.get("/api/channels/telegram/who")
def tg_who(request: Request):
    """Senders of recent private messages to the bot (to pick the owner)."""
    _auth(request)
    token = _tg_token()
    if not token:
        return JSONResponse({"ok": False, "error": tr("Paste the bot token first")})
    try:
        ups = _tg(token, "getUpdates", timeout=0, allowed_updates='["message"]')
    except RuntimeError as e:
        return JSONResponse({"ok": False, "error": str(e)})
    seen = {}
    for u in ups or []:
        m = u.get("message") or {}
        f = m.get("from") or {}
        if (m.get("chat") or {}).get("type") == "private" and f.get("id") and not f.get("is_bot"):
            seen[f["id"]] = {"id": f["id"], "name": " ".join(x for x in (f.get("first_name"), f.get("last_name")) if x),
                             "username": f.get("username", ""), "text": (m.get("text") or "")[:40]}
    return {"ok": True, "people": list(seen.values())}


@router.post("/channels/telegram/owner")
def tg_owner(request: Request, user_id: int = Form(...)):
    _auth(request)
    token = _tg_token()
    if not token:
        return _back(tr("Paste the bot token first"), "telegram")
    try:
        ups = _tg(token, "getUpdates", timeout=0)
        if ups:   # mark them read so the assistant doesn't answer the setup message
            _tg(token, "getUpdates", offset=ups[-1]["update_id"] + 1, timeout=0)
        _tg(token, "sendMessage", chat_id=user_id,
            text=tr("✅ Connected. From now on you can talk to your assistant here. Only you can use this bot."))
    except RuntimeError as e:
        return _back(str(e), "telegram")
    _write_channel("telegram", {"botToken": token, "allowFrom": [str(user_id)], "dmHistoryLimit": 20})
    c = load_conf()
    owners = _ensure(c, "commands").setdefault("ownerAllowFrom", [])
    if isinstance(owners, list) and f"telegram:{user_id}" not in owners:
        owners.append(f"telegram:{user_id}")
        save_conf(c)
    tg = setting("tg_pending") or {}
    set_setting("tg_pending", {"username": tg.get("username", ""), "name": tg.get("name", ""), "owner": user_id})
    return _back(tr("Telegram connected. Say hello to your bot!"), "telegram")


# ---------------- WhatsApp ----------------
def _phone(v: str) -> str:
    d = re.sub(r"[^\d+]", "", v or "")
    if d.startswith("00"):
        d = "+" + d[2:]
    if not d.startswith("+"):
        digits = d
        if len(digits) == 10:            # US/Canada number without country code
            digits = "1" + digits
        d = "+" + digits
    return d if re.fullmatch(r"\+\d{8,15}", d) else ""


@router.post("/channels/whatsapp/setup")
def wa_setup(request: Request, mode: str = Form("own"), number: str = Form("")):
    _auth(request)
    num = _phone(number)
    if not num:
        return _back(tr("Enter the phone number with country code, e.g. +1 415 555 0123"), "whatsapp")
    _write_channel("whatsapp", {"allowFrom": [num], "selfChatMode": mode == "own"})
    return _back(tr("Saved. Now link WhatsApp with the QR code (step 2)."), "whatsapp")


# ---------------- iMessage ----------------
def _im_pub() -> str:
    p = IM_DIR / "id_ed25519.pub"
    return p.read_text().strip() if p.exists() else ""


def _im_key():
    """Create the SSH key OpenClaw uses to reach the Mac (once)."""
    if _im_pub():
        return
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    IM_DIR.mkdir(parents=True, exist_ok=True)
    k = Ed25519PrivateKey.generate()
    priv = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption())
    pub = k.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH) + b" homeai-imessage\n"
    st = OC_DIR.stat()
    (IM_DIR / "id_ed25519").write_bytes(priv)
    (IM_DIR / "id_ed25519.pub").write_bytes(pub)
    for p, mode in ((IM_DIR.parent, 0o700), (IM_DIR, 0o700), (IM_DIR / "id_ed25519", 0o600), (IM_DIR / "id_ed25519.pub", 0o644)):
        os.chmod(p, mode)
        os.chown(p, st.st_uid, st.st_gid)


def _im_script() -> str:
    pub = _im_pub()
    if not pub:
        return ""
    return f"""bash <<'HOMEAI'
set -e
IMSG=$(command -v imsg || true)
if [ -z "$IMSG" ]; then
  command -v brew >/dev/null || {{ echo "Install Homebrew first: https://brew.sh"; exit 1; }}
  brew install steipete/tap/imsg; IMSG=$(command -v imsg)
fi
mkdir -p ~/.homeai ~/.ssh && chmod 700 ~/.ssh
cat > ~/.homeai/imsg-only <<EOF
#!/bin/bash
# HomeAI may run only "imsg ..." on this Mac with its key.
set -f
case "\\$SSH_ORIGINAL_COMMAND" in imsg|"imsg "*) exec $IMSG \\${{SSH_ORIGINAL_COMMAND#imsg}} ;; esac
echo "HomeAI key: only imsg is allowed" >&2; exit 1
EOF
chmod 755 ~/.homeai/imsg-only
grep -v 'homeai-imessage' ~/.ssh/authorized_keys 2>/dev/null > ~/.ssh/ak.tmp || true
echo "restrict,command=\\"$HOME/.homeai/imsg-only\\" {pub}" >> ~/.ssh/ak.tmp
mv ~/.ssh/ak.tmp ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys
"$IMSG" chats --limit 1 >/dev/null 2>&1 || echo "(If macOS asked for permissions, allow them.)"
IP=$(ipconfig getifaddr en0 || ipconfig getifaddr en1 || echo "see System Settings → Network")
echo; echo "Done. Mac user: $(whoami)   Mac IP address: $IP" 
HOMEAI"""


@router.post("/channels/imessage/key")
def im_key(request: Request):
    _auth(request)
    try:
        _im_key()
    except Exception as e:  # noqa: BLE001
        log.exception("imessage key")
        return _back(tr("Could not create the key: {e}", e=e), "imessage")
    return _back("", "imessage")


@router.post("/channels/imessage/setup")
def im_setup(request: Request, host: str = Form(""), user: str = Form(""), handles: str = Form("")):
    _auth(request)
    host, user = host.strip(), user.strip()
    if host.lower().endswith(".local"):   # mDNS names don't resolve inside Docker containers
        return _back(tr("Use the Mac's IP address (the setup command printed it), not a .local name."), "imessage")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.\-]{0,252}", host):
        return _back(tr("Enter the Mac's IP address, e.g. 192.168.1.20"), "imessage")
    if not re.fullmatch(r"[a-z_][a-z0-9_.\-]{0,31}", user):
        return _back(tr("Enter the Mac user name (lowercase, as the setup command printed it)"), "imessage")
    allow = []
    for h in re.split(r"[,;\n]+", handles):
        h = h.strip()
        if not h:
            continue
        if "@" in h and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", h):
            allow.append(h.lower())
        elif _phone(h):
            allow.append(_phone(h))
        else:
            return _back(tr("Not a phone number or e-mail: {h}", h=h), "imessage")
    if not allow:
        return _back(tr("Enter the phone number or e-mail you will text from"), "imessage")
    if not _im_pub():
        return _back(tr("Create the key first (step 1)"), "imessage")
    k = f"{OC_HOME}/homeai/imessage"
    wrapper = IM_DIR / "imsg-ssh"
    wrapper.write_text("#!/bin/sh\n# Written by the HomeAI settings site: runs imsg on the Messages Mac over SSH.\n"
                       f"exec ssh -T -i {k}/id_ed25519 -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=15 "
                       f"-o ServerAliveInterval=30 -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile={k}/known_hosts "
                       f"{user}@{host} imsg \"$@\"\n")
    st = OC_DIR.stat()
    os.chmod(wrapper, 0o755)
    os.chown(wrapper, st.st_uid, st.st_gid)
    _write_channel("imessage", {"cliPath": f"{k}/imsg-ssh", "dbPath": f"/Users/{user}/Library/Messages/chat.db",
                                "remoteHost": f"{user}@{host}", "allowFrom": allow, "includeAttachments": False})
    set_setting("im_host", {"host": host, "user": user})
    return _back(tr("Saved. Text your assistant's Apple ID from your iPhone to try it."), "imessage")


@router.get("/api/channels/status")
def api_status(request: Request):
    _auth(request)
    c = load_conf()
    st = channel_status()
    return {"error": st.get("_error", ""), "items": [_summary(k, _conf_channel(c, k), st) for k in CHANNELS]}
