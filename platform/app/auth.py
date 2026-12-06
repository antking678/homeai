"""Sign-in and account security.

- First visit: until a password exists every page goes to /setup, which needs the setup code shown by the installer
  (SETUP_CODE in .env, or `homeai setup-code`), so nobody else on the network can claim the box first.
- Only a scrypt hash is stored (settings.admin_auth). Changing the password bumps a version: every device signs out.
- 5 wrong tries from one IP within 10 minutes locks it for 10 minutes; at most 20 failures per minute overall.
- Forgotten password: run `homeai reset-password` on the machine; it clears the password and issues a new setup code.
- Old installs (.env has ADMIN_PASSWORD but no SETUP_CODE): the old password works once as the setup code.
"""
import datetime as dt
import hashlib
import hmac
import os
import secrets
import threading
import time

from fastapi import Request

from .db import q, q1
from .i18n import tr

SECRET = os.environ["SESSION_SECRET"].encode()
COOKIE = "platform_session"
SESSION_DAYS = 14
MIN_LEN = 10
AUDIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
  id bigserial PRIMARY KEY,
  at timestamptz NOT NULL DEFAULT now(),
  ip text,
  action text NOT NULL,
  detail text
);
CREATE INDEX IF NOT EXISTS audit_log_at ON audit_log (at DESC);
"""

_fails: dict[str, list[float]] = {}
_lock = threading.Lock()


# ---------------- storage ----------------
def _get():
    row = q1("SELECT value FROM settings WHERE key='admin_auth'")
    return row["value"] if row else None


def _put(v):
    from .db import Jsonb
    q("""INSERT INTO settings(key, value, updated_at) VALUES ('admin_auth', %s, now())
         ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""", (Jsonb(v),))


def is_setup() -> bool:
    return _get() is not None


def setup_code() -> str:
    """The current setup code. reset-password writes a new one to settings (wins over .env)."""
    row = q1("SELECT value FROM settings WHERE key='setup_code'")
    if row and row["value"]:
        return str(row["value"])
    return os.environ.get("SETUP_CODE") or os.environ.get("ADMIN_PASSWORD") or ""


def _hash(pw: str, salt: str) -> str:
    return hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1, dklen=32).hex()


def set_password(pw: str):
    cur = _get() or {}
    salt = secrets.token_hex(16)
    _put({"salt": salt, "hash": _hash(pw, salt), "ver": int(cur.get("ver", 0)) + 1,
          "set_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")})
    q("DELETE FROM settings WHERE key='setup_code'")


def check_password(pw: str) -> bool:
    a = _get()
    return bool(a) and hmac.compare_digest(_hash(pw, a["salt"]), a["hash"])


def password_problem(pw: str, pw2: str) -> str:
    if pw != pw2:
        return tr("The two passwords are different")
    if len(pw) < MIN_LEN:
        return tr("The password needs at least {n} characters", n=MIN_LEN)
    if pw.isdigit() or pw.isalpha() and pw.lower() == pw:
        return tr("Do not use only digits or only lowercase letters; mix in other letters, digits or symbols")
    if len(set(pw)) < 5:
        return tr("The password is too simple (too many repeated characters)")
    return ""


# ---------------- session ----------------
def _sign(exp: str, ver: str) -> str:
    return hmac.new(SECRET, f"admin:{exp}:{ver}".encode(), hashlib.sha256).hexdigest()


def session_ok(request: Request) -> bool:
    tok = request.cookies.get(COOKIE, "")
    parts = tok.split(".")
    if len(parts) != 3:
        return False
    exp, ver, sig = parts
    a = _get()
    if not a or not exp.isdigit() or int(exp) < time.time() or ver != str(a.get("ver")):
        return False
    return hmac.compare_digest(sig, _sign(exp, ver))


def login_cookie(response, request: Request):
    a = _get()
    exp, ver = str(int(time.time()) + SESSION_DAYS * 86400), str(a["ver"])
    response.set_cookie(COOKIE, f"{exp}.{ver}.{_sign(exp, ver)}", max_age=SESSION_DAYS * 86400, httponly=True,
                        samesite="lax", secure=request.url.scheme == "https")


# ---------------- brute-force protection ----------------
def client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def locked(ip: str) -> int:
    """Seconds left to wait; 0 means you may try."""
    now = time.time()
    with _lock:
        mine = [t for t in _fails.get(ip, []) if t > now - 600]
        _fails[ip] = mine
        everyone = sum(1 for v in _fails.values() for t in v if t > now - 60)
    if len(mine) >= 5:
        return int(mine[0] + 600 - now) + 1
    if everyone >= 20:
        return 60
    return 0


def failed(ip: str):
    with _lock:
        _fails.setdefault(ip, []).append(time.time())
    time.sleep(1)


def succeeded(ip: str):
    with _lock:
        _fails.pop(ip, None)


# ---------------- audit ----------------
def audit(request: Request | None, action: str, detail: str = ""):
    try:
        q("INSERT INTO audit_log(ip, action, detail) VALUES (%s, %s, %s)",
          (client_ip(request) if request else None, action, detail[:500]))
    except Exception:  # noqa: BLE001  audit failures must not block sign-in
        pass
