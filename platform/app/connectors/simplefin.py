"""Bank sync through SimpleFIN Bridge (read-only).

SimpleFIN is a read-only bank data service (beta-bridge.simplefin.org, about $15/year). Connect your banks on its
site, create a Setup Token and paste it here. The platform can only read; it cannot move money.
Raw responses are kept as-is in finance_raw (append-only); accounts and transactions go to finance_accounts /
finance_transactions.
"""
import base64
import datetime as dt
import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request

from ..db import Jsonb, q, q1
from ..i18n import N_, tr
from . import Connector, ConnectorError, register

UA = {"User-Agent": "homeai-simplefin/1.0"}


def _ts(v):
    return dt.datetime.fromtimestamp(int(v), dt.timezone.utc) if v not in (None, "", 0) else None


def _split_auth(url: str):
    p = urllib.parse.urlsplit(url)
    if not p.username:
        return url, None
    netloc = p.hostname + (f":{p.port}" if p.port else "")
    clean = urllib.parse.urlunsplit((p.scheme, netloc, p.path, p.query, p.fragment))
    cred = base64.b64encode(f"{urllib.parse.unquote(p.username)}:{urllib.parse.unquote(p.password or '')}".encode()).decode()
    return clean, cred


@register
class SimpleFIN(Connector):
    kind = "simplefin_bank"
    label = N_("Bank & card sync (SimpleFIN)")
    description = N_("Pulls balances and transactions of your US/Canadian bank and card accounts twice a day, read-only.")
    default_interval_min = 720
    fields = [
        {"key": "setup_token", "label": "Setup Token", "type": "password", "secret": True,
         "help": N_("Created on the SimpleFIN Bridge site after you connect your banks. It works once: after saving, press Test and it is exchanged for a long-term access URL.")},
        {"key": "first_days", "label": N_("First sync: how many recent days"), "type": "number", "default": 90},
        {"key": "lookback_days", "label": N_("Later syncs look back this many days (catches late postings)"), "type": "number", "default": 7},
    ]
    guide = N_("Steps: 1) open https://beta-bridge.simplefin.org, sign up and subscribe; 2) add your banks there; "
               "3) New App Connection → copy the Setup Token; 4) paste it here, save, press Test.")

    def _access(self) -> str:
        access = self.secrets.get("access_url")
        if access:
            return access
        token = (self.cfg("setup_token") or "").strip()
        if not token:
            raise ConnectorError(tr("No Setup Token yet"))
        try:
            claim = base64.b64decode(token + "=" * (-len(token) % 4)).decode().strip()
        except Exception:
            raise ConnectorError(tr("The Setup Token is not valid"))
        if not claim.startswith("https://"):
            raise ConnectorError(tr("The Setup Token is not valid"))
        req = urllib.request.Request(claim, data=b"", method="POST", headers=UA)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                access = r.read().decode().strip()
        except urllib.error.HTTPError as e:
            raise ConnectorError(tr("Could not exchange the Setup Token (HTTP {code}). A token works only once; create a new one.", code=e.code))
        self.save_secret("access_url", access)
        self.save_secret("setup_token", "")
        return access

    def _get(self, path, params):
        base, cred = _split_auth(self._access())
        url = f"{base.rstrip('/')}{path}?{urllib.parse.urlencode(params)}"
        headers = dict(UA)
        if cred:
            headers["Authorization"] = f"Basic {cred}"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 403:
                raise ConnectorError(tr("Access denied (403): the access URL may have been revoked. Create a new Setup Token in SimpleFIN."))
            raise ConnectorError(tr("SimpleFIN returned HTTP {code}", code=e.code))

    def test(self):
        data = self._get("/accounts", {"balances-only": 1})
        accts = data.get("accounts", [])
        errs = data.get("errors") or []
        names = ", ".join(f"{a.get('org', {}).get('name', '')} {a.get('name', '')}".strip() for a in accts[:8])
        return tr("Connected: {n} accounts ({names})", n=len(accts), names=names) + ("; " + "; ".join(errs) if errs else "")

    def run(self):
        now = dt.datetime.now(dt.timezone.utc)
        last = self.state.get("last_end")
        days = int(self.cfg("lookback_days") or 7) if last else int(self.cfg("first_days") or 90)
        start = now - dt.timedelta(days=days)
        stats = {"accounts": 0, "new": 0, "updated": 0, "errors": []}
        # SimpleFIN asks for at most 45 days per request
        cur = start
        while cur < now:
            end = min(cur + dt.timedelta(days=45), now)
            data = self._get("/accounts", {"start-date": int(cur.timestamp()), "end-date": int(end.timestamp()), "pending": 1})
            self._store(data, stats)
            cur = end
        self.state["last_end"] = int(now.timestamp())
        self.save_state()
        return stats

    def _store(self, data, stats):
        blob = json.dumps(data, sort_keys=True, ensure_ascii=False)
        q("INSERT INTO finance_raw(source, connector_id, sha256, payload) VALUES ('simplefin',%s,%s,%s) ON CONFLICT DO NOTHING",
          (self.id, hashlib.sha256(blob.encode()).hexdigest(), Jsonb(data)))
        stats["errors"] += data.get("errors") or []
        for a in data.get("accounts", []):
            acct = q1(
                """INSERT INTO finance_accounts(source, external_id, org, name, currency, balance, available_balance, balance_date)
                   VALUES ('simplefin',%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (source, external_id) DO UPDATE SET org=EXCLUDED.org, name=EXCLUDED.name,
                     currency=EXCLUDED.currency, balance=EXCLUDED.balance, available_balance=EXCLUDED.available_balance,
                     balance_date=EXCLUDED.balance_date, updated_at=now()
                   RETURNING id""",
                (a["id"], (a.get("org") or {}).get("name", ""), a.get("name", ""), a.get("currency") or "USD",
                 a.get("balance"), a.get("available-balance"), _ts(a.get("balance-date"))),
            )
            stats["accounts"] += 1
            for t in a.get("transactions", []):
                row = q1(
                    """INSERT INTO finance_transactions(account_id, external_id, posted, transacted_at, amount, currency,
                                                       description, payee, memo, pending, raw)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (account_id, external_id) DO UPDATE SET posted=EXCLUDED.posted,
                         amount=EXCLUDED.amount, description=EXCLUDED.description, payee=EXCLUDED.payee,
                         memo=EXCLUDED.memo, pending=EXCLUDED.pending, raw=EXCLUDED.raw, updated_at=now()
                       RETURNING (xmax = 0) AS inserted""",
                    (acct["id"], t["id"], (_ts(t.get("posted")) or now_utc()).date(), _ts(t.get("transacted_at")),
                     t.get("amount") or 0, a.get("currency") or "USD", t.get("description") or "",
                     t.get("payee") or "", t.get("memo") or "", bool(t.get("pending")), Jsonb(t)),
                )
                stats["new" if row["inserted"] else "updated"] += 1


def now_utc():
    return dt.datetime.now(dt.timezone.utc)
