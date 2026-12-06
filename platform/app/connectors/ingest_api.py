"""Ingest API: any program (script, n8n, iOS Shortcut, another computer) can push data in.

POST /api/ingest/<ingest key>
  {"records": [ {...} ], "transactions": [ {...} ]}
Record fields: source_object_id (required; same id overwrites), record_type, title, content, sender, sender_name,
               thread_id, thread_name, direction, source_created_at (ISO time), meta
Transaction fields: account (name, required), external_id (required), posted (YYYY-MM-DD), amount (spending negative),
                    description, payee, memo, currency
"""
import secrets

from ..db import Jsonb, q1, upsert_record
from ..i18n import N_, tr
from . import Connector, ConnectorError, register


@register
class IngestApi(Connector):
    kind = "ingest_api"
    label = N_("Ingest API")
    description = N_("A private URL other programs can post data to: texts, notes, other chats, transactions …")
    default_interval_min = 0  # passive, nothing to schedule
    fields = [
        {"key": "source_name", "label": N_("Source name (letters, tells the data apart)"), "type": "text", "default": "custom",
         "help": N_("For example sms, notes, shortcuts. Records are stored with source push:<name>.")},
    ]

    def ensure_token(self) -> str:
        tok = self.secrets.get("token")
        if not tok:
            tok = secrets.token_urlsafe(24)
            self.save_secret("token", tok)
        return tok

    def test(self):
        return tr("Ingest URL: /api/ingest/{t}", t=self.ensure_token())

    def run(self):
        self.ensure_token()
        return {"note": "passive, nothing to run"}

    def accept(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise ConnectorError("expected a JSON object")
        source = f"push:{self.cfg('source_name') or 'custom'}"
        stats = {"new": 0, "updated": 0, "transactions": 0}
        for r in body.get("records") or []:
            if not isinstance(r, dict) or not r.get("source_object_id"):
                raise ConnectorError("every record needs source_object_id")
            r = {**r, "source": source, "connector_id": self.id}
            stats["new" if upsert_record(r) else "updated"] += 1
        for t in body.get("transactions") or []:
            if not isinstance(t, dict) or not t.get("account") or not t.get("external_id"):
                raise ConnectorError("every transaction needs account and external_id")
            acct = q1("""INSERT INTO finance_accounts(source, external_id, name, currency) VALUES (%s,%s,%s,%s)
                         ON CONFLICT (source, external_id) DO UPDATE SET updated_at=now() RETURNING id""",
                      (source, t["account"], t["account"], t.get("currency") or "USD"))
            q1("""INSERT INTO finance_transactions(account_id, external_id, posted, amount, currency, description, payee, memo, raw)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                  ON CONFLICT (account_id, external_id) DO UPDATE SET amount=EXCLUDED.amount,
                    description=EXCLUDED.description, updated_at=now() RETURNING id""",
               (acct["id"], str(t["external_id"]), t.get("posted"), t.get("amount") or 0, t.get("currency") or "USD",
                t.get("description") or "", t.get("payee") or "", t.get("memo") or "", Jsonb(t)))
            stats["transactions"] += 1
        return stats
