"""Connector framework.

Each data source is a Connector subclass:
  - kind / label / description: id and text shown on the settings page (wrap text in N_() for translation)
  - fields: settings (the form is built from them; secret=True goes to secrets and is masked)
  - test(): check the settings work, return one sentence; raise on failure
  - run(): fetch new data once and store it, return a stats dict; keep the position in self.state
To add a source: add a file here with a subclass decorated with @register.
"""
from ..db import Jsonb, q, seal, unseal_all

REGISTRY: dict[str, type["Connector"]] = {}


def register(cls):
    REGISTRY[cls.kind] = cls
    return cls


class ConnectorError(Exception):
    pass


class Connector:
    kind = ""
    label = ""
    description = ""
    default_interval_min = 15
    fields: list[dict] = []
    # extra explanation shown on the settings page
    guide = ""

    def __init__(self, row: dict):
        self.row = row
        self.id = row["id"]
        self.config = dict(row.get("config") or {})
        self.secrets = unseal_all(row.get("secrets"))
        self.state = dict(row.get("state") or {})

    def cfg(self, key):
        """Read a setting: config/secrets first, then the field default."""
        for f in self.fields:
            if f["key"] == key:
                store = self.secrets if f.get("secret") else self.config
                v = store.get(key)
                return f.get("default") if v in (None, "") else v
        return self.config.get(key)

    def save_state(self):
        q("UPDATE connectors SET state=%s WHERE id=%s", (Jsonb(self.state), self.id))

    def save_secret(self, key, value):
        self.secrets[key] = value
        q("UPDATE connectors SET secrets = secrets || %s WHERE id=%s", (Jsonb({key: seal(value)}), self.id))

    def test(self) -> str:
        return "no connection test for this type"

    def run(self) -> dict:
        raise NotImplementedError


# import the implementations so they register
from . import imap_mail, ingest_api, ipad_wechat, simplefin  # noqa: E402,F401
