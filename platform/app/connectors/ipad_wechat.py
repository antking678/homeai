"""WeChat messages from an iPad/iPhone local backup.

How: the device is plugged into this machine → the host makes incremental unencrypted backups with idevicebackup2
(host/ipad/ipad-backup.sh) → WeChat's message_*.sqlite is read from the backup (one Chat_<md5(peer id)> table per
conversation) → new messages go into records. Read-only: backup files are opened read-only and never changed; a
backup copied from a Mac/PC works too. Message type labels stay in Chinese (WeChat's own language).
"""
import datetime as dt
import hashlib
import json
import plistlib
import re
import sqlite3
from pathlib import Path

from ..db import remember_person, upsert_record
from ..i18n import N_, tr
from . import Connector, ConnectorError, register

WECHAT_DOMAIN = "AppDomain-com.tencent.xin"
MSG_DB = re.compile(r"^Documents/([0-9a-f]{32})/DB/message_\d+\.sqlite$")
CONTACT_DB = re.compile(r"^Documents/([0-9a-f]{32})/DB/WCDB_Contact\.sqlite$")
CHAT_TABLE = re.compile(r"^Chat_([0-9a-f]{32})$")
TYPE_LABEL = {3: "[图片]", 34: "[语音]", 43: "[视频]", 47: "[表情]", 48: "[位置]", 42: "[名片]",
              50: "[通话]", 62: "[小视频]", 10000: "[系统消息]", 10002: "[撤回]"}
MAX_PER_RUN = 20000


def _ro(path: Path) -> sqlite3.Connection:
    # immutable=1: no -wal/-shm files, no locks, never writes to the backup
    return sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)


def _pb_strings(blob: bytes) -> dict[int, str]:
    """Minimal protobuf reader: top-level string fields only (contact nickname / remark)."""
    out, i = {}, 0
    try:
        while i < len(blob):
            key, shift = 0, 0
            while True:
                b = blob[i]; i += 1
                key |= (b & 0x7F) << shift; shift += 7
                if not b & 0x80:
                    break
            field, wire = key >> 3, key & 7
            if wire == 0:
                while blob[i] & 0x80:
                    i += 1
                i += 1
            elif wire == 2:
                ln, shift = 0, 0
                while True:
                    b = blob[i]; i += 1
                    ln |= (b & 0x7F) << shift; shift += 7
                    if not b & 0x80:
                        break
                val = blob[i : i + ln]; i += ln
                try:
                    out.setdefault(field, val.decode("utf-8"))
                except UnicodeDecodeError:
                    pass
            elif wire == 5:
                i += 4
            elif wire == 1:
                i += 8
            else:
                break
    except IndexError:
        pass
    return out


@register
class IpadWechat(Connector):
    kind = "ipad_wechat"
    label = N_("WeChat history (iPad/iPhone backup)")
    description = N_("Reads WeChat messages from a local backup of an iPad/iPhone plugged into this machine.")
    default_interval_min = 15
    fields = [
        {"key": "udid", "label": N_("Device UDID (empty = first device found)"), "type": "text", "default": ""},
        {"key": "backup_dir", "label": N_("Backup folder (path inside the container)"), "type": "text", "default": "/data/ipad-backup"},
        {"key": "initial_days", "label": N_("First import: how many recent days"), "type": "number", "default": 30},
        {"key": "include_groups", "label": N_("Include group chats"), "type": "bool", "default": True},
    ]
    guide = N_("Optional, for your own device and your own WeChat account only. Setup: 1) run "
               "sudo bash ~/homeai/host/ipad/install.sh; 2) connect the iPad by cable and tap Trust; 3) keep WeChat "
               "signed in on it; 4) the backup must not be encrypted. The first full backup can take an hour. You can "
               "also copy an existing unencrypted Finder/iTunes backup folder into the backup folder instead.")

    # ---------- backup status (the host script host/ipad/ipad-backup.sh makes the backups) ----------
    def _host_status(self, root: Path) -> dict:
        f = root / "_status.json"
        if not f.is_file():
            return {"ok": None, "message": tr("The host backup script has not run yet (see the WeChat help page)")}
        try:
            return json.loads(f.read_text())
        except Exception:
            return {"ok": None, "message": tr("Status file is damaged")}

    def _find_backup(self, root: Path) -> Path:
        udid = self.cfg("udid")
        cands = [root / udid] if udid else [d for d in root.iterdir() if d.is_dir()] if root.is_dir() else []
        cands = [d for d in cands if (d / "Manifest.db").is_file()]
        if not cands:
            raise ConnectorError(tr("No backup found in {root} (Manifest.db missing)", root=root))
        best = max(cands, key=lambda d: (d / "Manifest.db").stat().st_mtime)
        info = plistlib.loads((best / "Manifest.plist").read_bytes()) if (best / "Manifest.plist").is_file() else {}
        if info.get("IsEncrypted"):
            raise ConnectorError(tr("This backup is encrypted and cannot be read. Turn off backup encryption and back up again."))
        return best

    def _files(self, bk: Path):
        out = {"msg": [], "contact": {}}
        with _ro(bk / "Manifest.db") as m:
            for fid, rel in m.execute("SELECT fileID, relativePath FROM Files WHERE domain=? AND relativePath LIKE 'Documents/%/DB/%'",
                                      (WECHAT_DOMAIN,)):
                path = bk / fid[:2] / fid
                if not path.is_file():
                    continue
                if mm := MSG_DB.match(rel):
                    out["msg"].append((mm.group(1), path))
                elif mc := CONTACT_DB.match(rel):
                    out["contact"][mc.group(1)] = path
        if not out["msg"]:
            raise ConnectorError(tr("No WeChat message database in the backup (is WeChat signed in on the device?)"))
        return out

    def _contacts(self, path: Path | None):
        """md5(wechat id) -> (wechat id, display name)"""
        names = {}
        if not path:
            return names
        with _ro(path) as c:
            cols = {r[1] for r in c.execute("PRAGMA table_info(Friend)")}
            if "userName" not in cols:
                return names
            sel = "userName, dbContactRemark" if "dbContactRemark" in cols else "userName, NULL"
            for user, remark in c.execute(f"SELECT {sel} FROM Friend"):
                if not user:
                    continue
                pb = _pb_strings(remark) if isinstance(remark, bytes) else {}
                # field 1 = nickname, 3 = remark name (preferred)
                name = pb.get(3) or pb.get(1) or ""
                names[hashlib.md5(user.encode()).hexdigest()] = (user, name)
        return names

    # ---------- main ----------
    def test(self):
        root = Path(self.cfg("backup_dir"))
        parts = []
        st = self._host_status(root)
        parts.append(tr("Host backup: {m} ({at})", m=st.get("message", ""), at=st.get("at", "")))
        try:
            bk = self._find_backup(root)
            files = self._files(bk)
            parts.append(tr("Found backup {name}, {n} WeChat databases", name=bk.name, n=len(files["msg"])))
        except ConnectorError as e:
            parts.append(tr("Backup: {e}", e=e))
        return "; ".join(parts)

    def run(self):
        stats = {"new": 0, "updated": 0, "chats": 0}
        root = Path(self.cfg("backup_dir"))
        st = self._host_status(root)
        stats["host_backup"] = f"{st.get('message', '')} {st.get('at', '')}".strip()
        bk = self._find_backup(root)
        files = self._files(bk)
        floor = int((dt.datetime.now() - dt.timedelta(days=int(self.cfg("initial_days") or 30))).timestamp())
        marks = self.state.setdefault("marks", {})
        budget = MAX_PER_RUN
        for account, dbpath in files["msg"]:
            names = self._contacts(files["contact"].get(account))
            source = f"wechat:{account[:8]}"
            with _ro(dbpath) as db:
                tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'Chat_*'")]
                for table in tables:
                    tm = CHAT_TABLE.match(table)
                    if not tm or budget <= 0:
                        continue
                    user, name = names.get(tm.group(1), ("", ""))
                    group = user.endswith("@chatroom")
                    if group and not self.cfg("include_groups"):
                        continue
                    cols = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
                    if not {"CreateTime", "MesLocalID", "Type"} <= cols:
                        continue
                    body = "Message" if "Message" in cols else ("Content" if "Content" in cols else None)
                    if not body:
                        continue
                    dcol = "Des" if "Des" in cols else None
                    svr = "MesSvrID" if "MesSvrID" in cols else "NULL"
                    key = f"{account}:{table}"
                    last_t, last_id = marks.get(key, [floor, 0])
                    rows = db.execute(
                        f'SELECT CreateTime, MesLocalID, {svr}, Type, "{body}", {dcol or "NULL"} FROM "{table}" '
                        "WHERE CreateTime > ? OR (CreateTime = ? AND MesLocalID > ?) ORDER BY CreateTime, MesLocalID LIMIT ?",
                        (last_t, last_t, last_id, budget),
                    ).fetchall()
                    if not rows:
                        continue
                    stats["chats"] += 1
                    if user and not group:
                        remember_person("wechat", user, name)
                    for ctime, local_id, svr_id, mtype, text, des in rows:
                        self._store(source, account, table, user, name, group, ctime, local_id, svr_id, mtype, text, des, stats)
                        last_t, last_id = ctime, local_id
                    marks[key] = [last_t, last_id]
                    budget -= len(rows)
                    self.save_state()
        self.save_state()
        stats["backup_dir"] = bk.name
        return stats

    def _store(self, source, account, table, user, name, group, ctime, local_id, svr_id, mtype, text, des, stats):
        text = text if isinstance(text, str) else (text.decode("utf-8", "replace") if isinstance(text, bytes) else "")
        outgoing = des == 0
        sender = "me" if outgoing else user
        if group and not outgoing and ":\n" in text[:80]:
            sender, text = text.split(":\n", 1)
        if mtype == 1:
            content = text
        elif mtype == 49:
            t = re.search(r"<title>(.*?)</title>", text or "", re.S)
            content = f"[链接/文件] {t.group(1).strip()}" if t else "[链接/文件]"
        else:
            content = TYPE_LABEL.get(mtype, f"[消息类型 {mtype}]")
        new = upsert_record({
            "record_type": "chat",
            "source": source,
            "connector_id": self.id,
            "source_object_id": f"{table}:{svr_id or ''}:{local_id}",
            "thread_id": table,
            "thread_name": name or user or table,
            "sender": sender,
            "direction": "out" if outgoing else "in",
            "title": "",
            "content": content,
            "meta": {"wechat_type": mtype, "group": group, "chat_user": user},
            "source_created_at": dt.datetime.fromtimestamp(int(ctime), dt.timezone.utc),
        })
        stats["new" if new else "updated"] += 1
