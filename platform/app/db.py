"""Database: connection pool and schema. Every data source ends up here."""
import os

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

pool = ConnectionPool(
    os.environ["DATABASE_URL"],
    # session time zone follows TZ so "15:00" typed on a page means local time
    kwargs={"row_factory": dict_row, "autocommit": True, "options": f"-c timezone={os.environ.get('TZ') or 'UTC'}"},
    open=False,
    max_size=10,
)


def q(sql, params=None):
    if pool.closed:  # when called from command-line scripts (homeai reset-password …)
        pool.open(wait=True, timeout=30)
    with pool.connection() as c:
        cur = c.execute(sql, params)
        return cur.fetchall() if cur.description else []


def q1(sql, params=None):
    rows = q(sql, params)
    return rows[0] if rows else None


SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- ===== records: mail, chats, texts, pushes … all go here =====
CREATE TABLE IF NOT EXISTS records (
  id bigserial PRIMARY KEY,
  record_type text NOT NULL,                 -- mail | chat | sms | note | other
  source text NOT NULL,                      -- source instance, e.g. mail:me@gmail.com, wechat:ab12cd34
  connector_id int,
  source_object_id text NOT NULL,            -- id inside the source (same source + id = same record)
  thread_id text,                            -- conversation / mail thread
  thread_name text,
  sender text,
  sender_name text,
  direction text,                            -- in | out
  title text NOT NULL DEFAULT '',
  content text NOT NULL DEFAULT '',
  category text,                             -- category (filled by rules / the model)
  priority text NOT NULL DEFAULT 'normal',   -- low | normal | high | urgent
  requires_action boolean NOT NULL DEFAULT false,
  requires_reply boolean NOT NULL DEFAULT false,
  time_sensitive boolean NOT NULL DEFAULT false,
  status text NOT NULL DEFAULT 'new',        -- new | seen | done | archived
  labels text[] NOT NULL DEFAULT '{}',
  meta jsonb NOT NULL DEFAULT '{}',
  source_created_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (source, source_object_id)
);
CREATE INDEX IF NOT EXISTS records_time_idx ON records (source_created_at DESC);
CREATE INDEX IF NOT EXISTS records_thread_idx ON records (source, thread_id);
CREATE INDEX IF NOT EXISTS records_trgm_idx ON records USING gin ((title || ' ' || content) gin_trgm_ops);

-- ===== people: senders, chat contacts … =====
CREATE TABLE IF NOT EXISTS people (
  id serial PRIMARY KEY,
  display_name text NOT NULL DEFAULT '',
  note text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS person_identifiers (
  id serial PRIMARY KEY,
  person_id int NOT NULL REFERENCES people(id) ON DELETE CASCADE,
  kind text NOT NULL,                        -- email | wechat | phone
  value text NOT NULL,
  label text NOT NULL DEFAULT '',
  UNIQUE (kind, value)
);

-- ===== money: raw evidence is append-only; accounts and transactions can be updated =====
CREATE TABLE IF NOT EXISTS finance_raw (
  id bigserial PRIMARY KEY,
  source text NOT NULL,
  connector_id int,
  fetched_at timestamptz NOT NULL DEFAULT now(),
  sha256 text NOT NULL,
  payload jsonb NOT NULL,
  UNIQUE (source, sha256)
);
CREATE TABLE IF NOT EXISTS finance_accounts (
  id serial PRIMARY KEY,
  source text NOT NULL,
  external_id text NOT NULL,
  org text NOT NULL DEFAULT '',
  name text NOT NULL DEFAULT '',
  currency text NOT NULL DEFAULT 'USD',
  balance numeric,
  available_balance numeric,
  balance_date timestamptz,
  nickname text NOT NULL DEFAULT '',
  hidden boolean NOT NULL DEFAULT false,
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (source, external_id)
);
CREATE TABLE IF NOT EXISTS finance_transactions (
  id bigserial PRIMARY KEY,
  account_id int NOT NULL REFERENCES finance_accounts(id) ON DELETE CASCADE,
  external_id text NOT NULL,
  posted date,
  transacted_at timestamptz,
  amount numeric NOT NULL,
  currency text NOT NULL DEFAULT 'USD',
  description text NOT NULL DEFAULT '',
  payee text NOT NULL DEFAULT '',
  memo text NOT NULL DEFAULT '',
  pending boolean NOT NULL DEFAULT false,
  category text,                             -- category (user / rules / model); "transfer" and "refund" are special
  note text NOT NULL DEFAULT '',
  raw jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (account_id, external_id)
);
CREATE INDEX IF NOT EXISTS fin_tx_posted_idx ON finance_transactions (posted DESC);

-- ===== connectors: one row per data source =====
CREATE TABLE IF NOT EXISTS connectors (
  id serial PRIMARY KEY,
  kind text NOT NULL,
  name text NOT NULL,
  enabled boolean NOT NULL DEFAULT false,
  interval_min int NOT NULL DEFAULT 15,
  config jsonb NOT NULL DEFAULT '{}',
  secrets jsonb NOT NULL DEFAULT '{}',
  state jsonb NOT NULL DEFAULT '{}',
  last_run_at timestamptz,
  last_ok_at timestamptz,
  last_error text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS connector_runs (
  id bigserial PRIMARY KEY,
  connector_id int NOT NULL REFERENCES connectors(id) ON DELETE CASCADE,
  started_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz,
  ok boolean,
  trigger text NOT NULL DEFAULT 'schedule',
  stats jsonb NOT NULL DEFAULT '{}',
  error text NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS connector_runs_idx ON connector_runs (connector_id, id DESC);
"""


def init_db():
    if pool.closed:
        pool.open(wait=True, timeout=60)
    with pool.connection() as c:
        c.execute(SCHEMA)


def upsert_record(r: dict) -> bool:
    """Insert a record; same source + id updates it. Returns True when new."""
    row = q1(
        """INSERT INTO records(record_type, source, connector_id, source_object_id, thread_id, thread_name,
                               sender, sender_name, direction, title, content, labels, meta, source_created_at)
           VALUES (%(record_type)s, %(source)s, %(connector_id)s, %(source_object_id)s, %(thread_id)s, %(thread_name)s,
                   %(sender)s, %(sender_name)s, %(direction)s, %(title)s, %(content)s, %(labels)s, %(meta)s,
                   %(source_created_at)s)
           ON CONFLICT (source, source_object_id) DO UPDATE SET
             thread_name = COALESCE(EXCLUDED.thread_name, records.thread_name),
             sender_name = COALESCE(EXCLUDED.sender_name, records.sender_name),
             title = EXCLUDED.title, content = EXCLUDED.content, meta = records.meta || EXCLUDED.meta,
             updated_at = now()
           RETURNING (xmax = 0) AS inserted""",
        {
            "record_type": r.get("record_type") or "other",
            "source": r["source"],
            "connector_id": r.get("connector_id"),
            "source_object_id": str(r["source_object_id"]),
            "thread_id": r.get("thread_id"),
            "thread_name": r.get("thread_name"),
            "sender": r.get("sender"),
            "sender_name": r.get("sender_name"),
            "direction": r.get("direction"),
            "title": (r.get("title") or "")[:500],
            "content": (r.get("content") or "")[:200_000],
            "labels": list(r.get("labels") or []),
            "meta": Jsonb(r.get("meta") or {}),
            "source_created_at": r.get("source_created_at"),
        },
    )
    return bool(row and row["inserted"])


def remember_person(kind: str, value: str, name: str = ""):
    """Remember a contact identifier (e-mail, chat id); if known, only fill in the name."""
    if not value:
        return
    ident = q1("SELECT person_id FROM person_identifiers WHERE kind=%s AND value=%s", (kind, value))
    if ident:
        if name:
            q("UPDATE people SET display_name=%s WHERE id=%s AND display_name=''", (name, ident["person_id"]))
        return
    pid = q1("INSERT INTO people(display_name) VALUES (%s) RETURNING id", (name or "",))["id"]
    q("INSERT INTO person_identifiers(person_id, kind, value, label) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
      (pid, kind, value, name or ""))


__all__ = ["pool", "q", "q1", "Jsonb", "init_db", "upsert_record", "remember_person"]


# ---------------- secret encryption ----------------
# Secret fields (mail passwords, push URLs, bank access URLs) are encrypted with SECRETS_KEY (.env) before storage,
# so a stolen database or backup is useless without .env. Format: enc:v1:<Fernet token>.
import os as _os

_PREFIX = "enc:v1:"


def _fernet():
    key = _os.environ.get("SECRETS_KEY", "")
    if not key:
        return None
    from cryptography.fernet import Fernet
    return Fernet(key.encode())


def seal(value):
    f = _fernet()
    if f is None or value is None or not isinstance(value, str) or value.startswith(_PREFIX):
        return value
    return _PREFIX + f.encrypt(value.encode()).decode()


def unseal(value):
    if not isinstance(value, str) or not value.startswith(_PREFIX):
        return value
    f = _fernet()
    if f is None:
        raise RuntimeError("secrets are encrypted but SECRETS_KEY is missing from .env")
    return f.decrypt(value[len(_PREFIX):].encode()).decode()


def unseal_all(d):
    return {k: unseal(v) for k, v in (d or {}).items()}


def seal_existing():
    """Encrypt secrets saved in plain text by older versions (runs at start, safe to repeat). Returns the count."""
    if _fernet() is None:
        return 0
    n = 0
    for table in ("connectors", "notify_channels"):
        for row in q(f"SELECT id, secrets FROM {table}"):
            sealed = {k: seal(v) for k, v in (row["secrets"] or {}).items()}
            if sealed != (row["secrets"] or {}):
                q(f"UPDATE {table} SET secrets=%s WHERE id=%s", (Jsonb(sealed), row["id"]))
                n += 1
    return n
