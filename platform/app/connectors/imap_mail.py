"""Personal e-mail over IMAP. Read-only: never deletes or marks as read (uses BODY.PEEK)."""
import datetime as dt
import email
import email.policy
import email.utils
import html
import imaplib
import logging
import re

from ..db import remember_person, upsert_record
from ..i18n import N_, tr
from . import Connector, ConnectorError, register

log = logging.getLogger("imap_mail")

PRESETS = {
    "gmail": ("imap.gmail.com", 993),
    "qq": ("imap.qq.com", 993),
    "163": ("imap.163.com", 993),
    "126": ("imap.126.com", 993),
    "icloud": ("imap.mail.me.com", 993),
    "outlook": ("outlook.office365.com", 993),
    "yahoo": ("imap.mail.yahoo.com", 993),
}
BATCH = 25
MAX_PER_RUN = 500


def _strip_html(s: str) -> str:
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"[ \t\r\f\v]+", " ", re.sub(r"\n\s*\n+", "\n\n", s)).strip()


def _body(msg) -> tuple[str, list[str]]:
    plain, htm, files = None, None, []
    for part in msg.walk():
        if part.is_multipart():
            continue
        fn = part.get_filename()
        disp = (part.get("Content-Disposition") or "").lower()
        if fn or "attachment" in disp:
            files.append(fn or "unnamed attachment")
            continue
        ctype = part.get_content_type()
        try:
            text = part.get_content()
        except Exception:
            payload = part.get_payload(decode=True) or b""
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if ctype == "text/plain" and plain is None:
            plain = text
        elif ctype == "text/html" and htm is None:
            htm = text
    if plain and plain.strip():
        return plain.strip(), files
    return (_strip_html(htm) if htm else ""), files


def utf7_decode(s: str) -> str:
    """IMAP modified UTF-7 folder name → text (non-ASCII folder names)."""
    import base64
    out, i = [], 0
    while i < len(s):
        if s[i] == "&":
            j = s.index("-", i)
            if j == i + 1:
                out.append("&")
            else:
                b = s[i + 1 : j].replace(",", "/")
                out.append(base64.b64decode(b + "=" * (-len(b) % 4)).decode("utf-16-be"))
            i = j + 1
        else:
            out.append(s[i]); i += 1
    return "".join(out)


def utf7_encode(s: str) -> str:
    """Text → IMAP modified UTF-7."""
    import base64
    out, buf = [], ""
    def flush():
        nonlocal buf
        if buf:
            out.append("&" + base64.b64encode(buf.encode("utf-16-be")).decode().rstrip("=").replace("/", ",") + "-")
            buf = ""
    for ch in s:
        if 0x20 <= ord(ch) <= 0x7E:
            flush(); out.append("&-" if ch == "&" else ch)
        else:
            buf += ch
    flush()
    return "".join(out)


def _addr_list(v):
    return [a for _, a in email.utils.getaddresses([v or ""]) if a]


@register
class ImapMail(Connector):
    kind = "imap_mail"
    label = N_("Personal e-mail (IMAP)")
    description = N_("Fetches new mail from a personal mailbox. Read-only: nothing in the mailbox changes.")
    default_interval_min = 10
    fields = [
        {"key": "preset", "label": N_("Provider"), "type": "select", "default": "custom",
         "options": [("gmail", "Gmail"), ("qq", "QQ Mail"), ("163", "163.com"), ("126", "126.com"),
                     ("icloud", "iCloud"), ("outlook", "Outlook / Hotmail"), ("yahoo", "Yahoo"), ("custom", N_("Other (enter the server)"))]},
        {"key": "username", "label": N_("E-mail address"), "type": "text"},
        {"key": "password", "label": N_("App password"), "type": "password", "secret": True,
         "help": N_("Not your normal password: an app password created in the mailbox security settings (QQ/163 call it 授权码).")},
        {"key": "host", "label": N_("IMAP server (only for Other)"), "type": "text", "default": ""},
        {"key": "port", "label": N_("Port"), "type": "number", "default": 993},
        {"key": "folders", "label": N_("Folders to fetch (comma separated)"), "type": "text", "default": "INBOX"},
        {"key": "initial_days", "label": N_("First run: how many recent days"), "type": "number", "default": 30},
    ]
    guide = N_("Outlook.com / Hotmail no longer accept app passwords (Microsoft requires OAuth), so they cannot "
               "connect yet. Set up forwarding in Outlook to a Gmail or iCloud address and connect that instead.")

    def _connect(self):
        preset = self.cfg("preset")
        host, port = PRESETS.get(preset, (self.cfg("host"), int(self.cfg("port") or 993)))
        if not host:
            raise ConnectorError(tr("No IMAP server entered"))
        user, pw = (self.cfg("username") or "").strip(), (self.cfg("password") or "").strip()
        if preset == "gmail":
            pw = pw.replace(" ", "")  # Google shows app passwords with spaces that are not part of it
        if not user or not pw:
            raise ConnectorError(tr("E-mail address or app password missing"))
        try:
            m = imaplib.IMAP4_SSL(host, int(port), timeout=60)
        except OSError as e:
            raise ConnectorError(tr("Cannot reach {host}:{port} ({e})", host=host, port=port, e=e))
        try:
            m.login(user, pw)
        except imaplib.IMAP4.error as e:
            raise ConnectorError(tr("Sign-in failed: {e}. Check the app password and that IMAP is enabled.", e=e))
        if preset == "163" or preset == "126":
            # NetEase (163/126) rejects SELECT until the client sends an ID
            imaplib.Commands["ID"] = ("AUTH", "SELECTED")
            try:
                m._simple_command("ID", '("name" "homeai" "version" "1.0")')
            except Exception:
                pass
        return m

    def test(self):
        m = self._connect()
        try:
            out = []
            typ, boxes = m.list()
            names = []
            for b in boxes or []:
                mm = re.search(rb'"([^"]*)"\s*$|\s(\S+)$', b or b"")
                if mm:
                    names.append(utf7_decode((mm.group(1) or mm.group(2)).decode("ascii", "replace")))
            for folder in [f.strip() for f in str(self.cfg("folders")).split(",") if f.strip()]:
                typ, data = m.select(f'"{utf7_encode(folder)}"', readonly=True)
                if typ != "OK":
                    raise ConnectorError(tr("Cannot open folder {f}. The name must match exactly; test with just INBOX to see the list.", f=folder))
                out.append(tr("{f}: {n} messages", f=folder, n=int(data[0])))
            return tr("Connected. {counts}. Folders in this mailbox: {names}", counts=", ".join(out), names=", ".join(names[:40]))
        finally:
            m.logout()

    def run(self):
        user = self.cfg("username")
        source = f"mail:{user}"
        stats = {"new": 0, "updated": 0, "folders": {}}
        m = self._connect()
        try:
            for folder in [f.strip() for f in str(self.cfg("folders")).split(",") if f.strip()]:
                typ, _ = m.select(f'"{utf7_encode(folder)}"', readonly=True)
                if typ != "OK":
                    raise ConnectorError(tr("Cannot open folder {f}", f=folder))
                uidv = m.response("UIDVALIDITY")[1][0].decode()
                st = self.state.setdefault("folders", {}).get(folder) or {}
                if st.get("uidvalidity") != uidv:
                    st = {"uidvalidity": uidv, "last_uid": 0}
                if st["last_uid"]:
                    typ, data = m.uid("SEARCH", None, f"UID {st['last_uid'] + 1}:*")
                else:
                    since = (dt.date.today() - dt.timedelta(days=int(self.cfg("initial_days") or 30))).strftime("%d-%b-%Y")
                    typ, data = m.uid("SEARCH", None, f"SINCE {since}")
                uids = sorted(int(u) for u in (data[0] or b"").split() if int(u) > st["last_uid"])[:MAX_PER_RUN]
                count = 0
                for i in range(0, len(uids), BATCH):
                    chunk = uids[i : i + BATCH]
                    typ, data = m.uid("FETCH", ",".join(map(str, chunk)), "(UID BODY.PEEK[])")
                    for item in data:
                        if not isinstance(item, tuple):
                            continue
                        um = re.search(rb"UID (\d+)", item[0])
                        if not um:
                            continue
                        uid = int(um.group(1))
                        self._store(item[1], source, folder, uidv, uid, stats)
                        st["last_uid"] = max(st["last_uid"], uid)
                        count += 1
                    self.state["folders"][folder] = st
                    self.save_state()
                self.state["folders"][folder] = st
                stats["folders"][folder] = count
            self.save_state()
        finally:
            try:
                m.logout()
            except Exception:
                pass
        return stats

    def _store(self, raw: bytes, source, folder, uidv, uid, stats):
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        name, addr = email.utils.parseaddr(str(msg.get("From", "")))
        try:
            when = email.utils.parsedate_to_datetime(str(msg.get("Date"))) if msg.get("Date") else None
        except Exception:
            when = None
        body, files = _body(msg)
        mid = (msg.get("Message-ID") or "").strip() or f"{folder}:{uidv}:{uid}"
        refs = (msg.get("References") or msg.get("In-Reply-To") or "").split()
        new = upsert_record({
            "record_type": "mail",
            "source": source,
            "connector_id": self.id,
            "source_object_id": mid,
            "thread_id": refs[0] if refs else mid,
            "thread_name": str(msg.get("Subject", "")),
            "sender": addr.lower() if addr else None,
            "sender_name": name or None,
            "direction": "out" if addr and addr.lower() == str(self.cfg("username")).lower() else "in",
            "title": str(msg.get("Subject", "")) or "(no subject)",
            "content": body,
            "meta": {"folder": folder, "uid": uid, "to": _addr_list(str(msg.get("To", ""))),
                     "cc": _addr_list(str(msg.get("Cc", ""))), "attachments": files},
            "source_created_at": when,
        })
        stats["new" if new else "updated"] += 1
        try:  # statement attachments → statement import (Money → Import statements)
            from ..bills import from_mail
            if (n := from_mail(msg, addr, None)):
                stats["bills"] = stats.get("bills", 0) + n
        except Exception as e:  # noqa: BLE001  a statement problem must not stop mail fetching
            log.warning("bill attachment check failed: %s", e)
        if addr:
            remember_person("email", addr.lower(), name)
