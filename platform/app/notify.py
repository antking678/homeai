"""Notifications: everything sent to a phone goes through send().

Channels (ntfy, Bark …) are added on the Notifications page, as many as you like; each has a minimum level and quiet
hours. Levels: info < important < urgent. During quiet hours only urgent messages go out.
New channel type: subclass Channel and @register it.
"""
import base64
import datetime as dt
import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .db import Jsonb, q, q1, unseal_all
from .i18n import N_, tr

log = logging.getLogger("notify")
LEVELS = {"info": 0, "important": 1, "urgent": 2}
LEVEL_NAMES = {"info": N_("Normal"), "important": N_("Important"), "urgent": N_("Urgent")}
CHANNELS: dict[str, type["Channel"]] = {}

SCHEMA = """
CREATE TABLE IF NOT EXISTS notify_channels (
  id serial PRIMARY KEY,
  kind text NOT NULL,
  name text NOT NULL,
  enabled boolean NOT NULL DEFAULT true,
  min_level text NOT NULL DEFAULT 'info',
  quiet_start int,                 -- quiet hours start (0-23), NULL = none
  quiet_end int,
  config jsonb NOT NULL DEFAULT '{}',
  secrets jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS notifications (
  id bigserial PRIMARY KEY,
  created_at timestamptz NOT NULL DEFAULT now(),
  source text NOT NULL DEFAULT '',
  level text NOT NULL DEFAULT 'info',
  group_name text NOT NULL DEFAULT '',
  title text NOT NULL,
  body text NOT NULL DEFAULT '',
  url text,
  results jsonb NOT NULL DEFAULT '[]'
);
"""


def register(cls):
    CHANNELS[cls.kind] = cls
    return cls


class Channel:
    kind = ""
    label = ""
    description = ""
    fields: list[dict] = []

    def __init__(self, row):
        self.row, self.id = row, row["id"]
        self.config = dict(row.get("config") or {})
        self.secrets = unseal_all(row.get("secrets"))

    def cfg(self, key):
        for f in self.fields:
            if f["key"] == key:
                v = (self.secrets if f.get("secret") else self.config).get(key)
                return f.get("default") if v in (None, "") else v
        return self.config.get(key)

    def deliver(self, title, body, level, group, url):
        raise NotImplementedError


def _post_json(url, payload, headers=None, timeout=15):
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode(), method="POST",
                                 headers={"Content-Type": "application/json; charset=utf-8",
                                          "User-Agent": "homeai-notify/1.0", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


@register
class Bark(Channel):
    kind = "bark"
    label = N_("Bark (iPhone / iPad)")
    description = N_("Free iOS push app. Install it and paste the address it shows.")
    fields = [
        {"key": "url", "label": N_("Bark push URL"), "type": "password", "secret": True,
         "help": N_("In the Bark app, copy the whole https://api.day.app/xxxxxx/ line on the home screen (it includes the device key).")},
        {"key": "group", "label": N_("Group name (notifications are grouped by it)"), "type": "text", "default": "HomeAI"},
        {"key": "critical", "label": N_("Urgent messages ring through silent mode and Focus"), "type": "bool", "default": False},
        {"key": "encrypt", "label": N_("Encrypt notification content (recommended)"), "type": "bool", "default": False,
         "help": N_("Bark's server then only sees ciphertext. In the Bark app set Encryption to AES128 / CBC with the same Key and IV as below.")},
        {"key": "aes_key", "label": N_("Encryption key (16 characters)"), "type": "password", "secret": True},
        {"key": "aes_iv", "label": N_("Encryption IV (16 characters)"), "type": "password", "secret": True},
    ]

    def _base(self):
        url = (self.cfg("url") or "").strip().rstrip("/")
        if not url.startswith("http"):
            raise ValueError(tr("The Bark URL should start with https://"))
        p = urllib.parse.urlsplit(url)
        parts = [x for x in p.path.split("/") if x]
        if not parts:
            raise ValueError(tr("The Bark URL is missing the device key"))
        return f"{p.scheme}://{p.netloc}", parts[0]

    def deliver(self, title, body, level, group, url):
        server, key = self._base()
        msg = {"device_key": key, "title": title[:100], "body": (body or title)[:3000],
               "group": group or self.cfg("group") or "HomeAI", "isArchive": "1",
               "level": "active" if level == "info" else "timeSensitive"}
        if level == "urgent" and self.cfg("critical"):
            msg["level"] = "critical"
            msg["volume"] = "5"
        if url:
            msg["url"] = url
        if self.cfg("encrypt"):
            k, iv = (self.cfg("aes_key") or "").encode(), (self.cfg("aes_iv") or "").encode()
            if len(k) != 16 or len(iv) != 16:
                raise ValueError(tr("Key and IV must both be 16 characters"))
            plain = json.dumps({"title": msg.pop("title"), "body": msg.pop("body")}, ensure_ascii=False).encode()
            pad = padding.PKCS7(128).padder()
            data = pad.update(plain) + pad.finalize()
            enc = Cipher(algorithms.AES(k), modes.CBC(iv)).encryptor()
            msg["ciphertext"] = base64.b64encode(enc.update(data) + enc.finalize()).decode()
            msg["iv"] = iv.decode()
        status, text = _post_json(f"{server}/push", msg)
        try:
            code = json.loads(text).get("code")
        except Exception:
            code = None
        if status != 200 or code != 200:
            raise RuntimeError(f"Bark returned {status}: {text[:200]}")


@register
class Ntfy(Channel):
    kind = "ntfy"
    label = N_("ntfy (Android, iPhone, desktop)")
    description = N_("Open-source push service: Android, iOS and desktop browsers.")
    fields = [
        {"key": "server", "label": N_("Server"), "type": "text", "default": "https://ntfy.sh"},
        {"key": "topic", "label": N_("Topic (like a channel name)"), "type": "password", "secret": True,
         "help": N_("Make up a long name nobody can guess, e.g. homeai-k3x9q7mz, and subscribe to the same name in the app.")},
        {"key": "token", "label": N_("Access token (only for self-hosted or paid servers)"), "type": "password", "secret": True},
    ]

    def deliver(self, title, body, level, group, url):
        server = (self.cfg("server") or "https://ntfy.sh").rstrip("/")
        topic = self.cfg("topic")
        if not topic:
            raise ValueError(tr("No topic entered"))
        payload = {"topic": topic, "title": title[:100], "message": (body or title)[:3000],
                   "priority": {"info": 3, "important": 4, "urgent": 5}[level], "tags": [group] if group else []}
        if url:
            payload["click"] = url
        headers = {"Authorization": f"Bearer {self.cfg('token')}"} if self.cfg("token") else {}
        status, text = _post_json(server, payload, headers)
        if status != 200:
            raise RuntimeError(f"ntfy returned {status}: {text[:200]}")


CHANNELS = {k: CHANNELS[k] for k in ("ntfy", "bark")}  # ntfy first: works on every phone


def _quiet(row, now):
    s, e = row["quiet_start"], row["quiet_end"]
    if s is None or e is None or s == e:
        return False
    h = now.hour
    return (s <= h < e) if s < e else (h >= s or h < e)


def send(title: str, body: str = "", level: str = "info", group: str = "", url: str | None = None,
         source: str = "", only_channel: int | None = None) -> dict:
    """Send to every matching channel. Returns per-channel results."""
    level = level if level in LEVELS else "info"
    now = dt.datetime.now()
    if only_channel:
        rows = q("SELECT * FROM notify_channels WHERE id=%s", (only_channel,))
    else:
        rows = q("SELECT * FROM notify_channels WHERE enabled ORDER BY id")
    results = []
    for row in rows:
        if not only_channel:
            if LEVELS[level] < LEVELS.get(row["min_level"], 0):
                results.append({"channel": row["name"], "skipped": N_("below this channel's minimum level")}); continue
            if level != "urgent" and _quiet(row, now):
                results.append({"channel": row["name"], "skipped": N_("quiet hours")}); continue
        cls = CHANNELS.get(row["kind"])
        try:
            cls(row).deliver(title, body, level, group, url)
            results.append({"channel": row["name"], "ok": True})
        except Exception as e:
            log.warning("notify via %s failed: %s", row["name"], e)
            results.append({"channel": row["name"], "ok": False, "error": str(e)[:300]})
    q("""INSERT INTO notifications(source, level, group_name, title, body, url, results)
         VALUES (%s,%s,%s,%s,%s,%s,%s)""", (source, level, group or "", title, body or "", url, Jsonb(results)))
    q("DELETE FROM notifications WHERE id < (SELECT max(id) - 2000 FROM notifications)")
    return {"sent": sum(1 for r in results if r.get("ok")), "results": results}


def public_url() -> str:
    return os.environ.get("PLATFORM_PUBLIC_URL", "")
