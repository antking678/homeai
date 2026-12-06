"""Statement import: transaction files downloaded from a bank, credit card or wallet.

Recognised formats (detected from the file, nothing to choose):
  - OFX / QFX / QBO ("Quicken", "Microsoft Money", "QuickBooks" downloads): almost every US bank and card offers it.
    Carries the account number and a unique id per transaction, so re-importing is always safe.
  - CSV from US banks and cards (Chase, Amex, Discover, Capital One, Citi, Bank of America, Wells Fargo, credit unions …):
    columns are found by name (date, description, amount or debit/credit). CSV has no account inside, so the
    upload form asks which account it is (or names one from the file name).
  - Alipay CSV and WeChat Pay xlsx ("for personal reconciliation" exports, may come as a password zip).

Sources: page upload, or e-mail attachments picked up by the IMAP connector (kept here until you confirm).

Rules:
  - Duplicates: OFX FITID / reference column / order number; otherwise date + amount + description + the n-th
    occurrence in the file, so overlapping downloads never count twice.
  - Money between your own accounts (card payments, transfers, wallet top-ups/withdrawals) → category "transfer":
    neither income nor spending.
  - Refunds → category "refund" (they reduce spending).
  - Wallet payments funded by a bank card also show up in the bank feed: same amount within 3 days and the bank
    line names the wallet → the bank line is marked dup_of the wallet line (which has the merchant).
"""
import csv
import datetime as dt
import hashlib
import io
import logging
import re
from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath
from urllib.parse import quote

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse

from .db import Jsonb, q, q1
from .i18n import tr

log = logging.getLogger("bills")
router = APIRouter()

SCHEMA = """
CREATE TABLE IF NOT EXISTS bill_files (
  id serial PRIMARY KEY,
  filename text NOT NULL,
  sha256 text NOT NULL UNIQUE,
  data bytea NOT NULL,
  origin text NOT NULL DEFAULT 'upload',      -- upload / mail
  record_id bigint,
  kind text,                                  -- ofx / csv / alipay / wechat
  status text NOT NULL DEFAULT 'pending',     -- pending (needs password or account) / imported / failed
  message text NOT NULL DEFAULT '',
  stats jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now(),
  imported_at timestamptz
);
ALTER TABLE finance_transactions ADD COLUMN IF NOT EXISTS dup_of bigint;
ALTER TABLE finance_accounts ADD COLUMN IF NOT EXISTS import_flip boolean NOT NULL DEFAULT false;
-- older versions stored Chinese category keys
UPDATE finance_transactions SET category='transfer' WHERE category='不计收支';
UPDATE finance_transactions SET category='refund' WHERE category='退款';
"""
TRANSFER = "transfer"
REFUND = "refund"
MAX_FILE = 20 * 1024 * 1024
FILE_EXT = (".zip", ".csv", ".xlsx", ".ofx", ".qfx", ".qbo")
WALLETS = ("alipay", "wechat")
WALLET_LABEL = {"alipay": "Alipay", "wechat": "WeChat Pay"}
BANK_HINTS = ("支付宝", "alipay", "财付通", "tenpay", "微信", "wechat", "weixin")


class BillError(Exception):
    def __init__(self, msg, pending=False):
        super().__init__(msg)
        self.pending = pending  # waiting for the user (password / account), not a failure


# ---------------- reading files ----------------
def _unzip(data: bytes, password: str) -> list[tuple[str, bytes]]:
    import pyzipper  # wallet zips may use AES; the standard library only does ZipCrypto
    try:
        z = pyzipper.AESZipFile(io.BytesIO(data))
    except Exception as e:  # noqa: BLE001
        raise BillError(tr("Not a valid zip file: {e}", e=e))
    out = []
    with z:
        if password:
            z.setpassword(password.strip().encode())
        for info in z.infolist():
            if info.is_dir():
                continue
            name = _zipname(info)
            if not name.lower().endswith(FILE_EXT[1:]):
                continue
            try:
                out.append((name, z.read(info)))
            except RuntimeError as e:
                msg = str(e).lower()
                if "password" in msg or "encrypted" in msg:
                    raise BillError(tr("Wrong zip password") if password else tr("This zip has a password; enter it to import"),
                                    pending=True)
                raise BillError(tr("Could not unzip: {e}", e=e))
            except Exception as e:  # noqa: BLE001
                raise BillError(tr("Wrong zip password") if password else tr("Could not unzip: {e}", e=e), pending=bool(password))
    if not out:
        raise BillError(tr("No statement file (csv, xlsx, ofx, qfx) inside the zip"))
    return out


def _zipname(info) -> str:
    name = info.filename
    if not info.flag_bits & 0x800:  # Chinese zips often store GBK names without the UTF-8 flag
        try:
            name = name.encode("cp437").decode("gbk")
        except Exception:  # noqa: BLE001
            pass
    return PurePosixPath(name).name


def _text(data: bytes) -> str:
    for enc in ("utf-8-sig", "gb18030", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _rows(name: str, data: bytes) -> list[list[str]]:
    if name.lower().endswith(".xlsx"):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        ws = wb.worksheets[0]
        return [["" if v is None else str(v) for v in row] for row in ws.iter_rows(values_only=True)]
    text = _text(data)
    try:
        dialect = csv.Sniffer().sniff(text[:4000], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    return list(csv.reader(io.StringIO(text), dialect))


def _clean(v) -> str:
    s = str(v or "").replace("\t", "").strip()
    return "" if s == "/" else s


def _money(v) -> Decimal:
    s = _clean(v)
    neg = s.startswith("(") and s.endswith(")") or s.endswith("-")
    s = re.sub(r"[¥￥$€£,\s元()]|USD|CNY", "", s).rstrip("-")
    if s.startswith("--"):
        s = s[2:]
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise BillError(tr("Cannot read the amount: {v}", v=v))
    return -abs(d) if neg else d


DATE_FORMATS = ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d", "%Y/%m/%d", "%m-%d-%Y", "%b %d, %Y", "%d %b %Y", "%B %d, %Y", "%Y%m%d")


def _when(v) -> dt.datetime:
    s = re.sub(r"\s+", " ", _clean(v))
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M", "%m/%d/%Y %H:%M:%S",
                "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M", *DATE_FORMATS):
        try:
            return dt.datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise BillError(tr("Cannot read the date: {v}", v=v))


def _is_date(v) -> bool:
    try:
        _when(v)
        return True
    except BillError:
        return False


# ---------------- OFX / QFX / QBO ----------------
def _ofx_tag(block: str, tag: str) -> str:
    m = re.search(rf"<{tag}>([^<\r\n]*)", block, re.I)
    return m.group(1).strip() if m else ""


def _ofx_date(v: str) -> dt.datetime:
    m = re.match(r"(\d{4})(\d{2})(\d{2})(?:(\d{2})(\d{2})(\d{2})?)?", v or "")
    if not m:
        raise BillError(tr("Cannot read the date: {v}", v=v))
    y, mo, d, h, mi, s = (int(x) if x else 0 for x in m.groups())
    return dt.datetime(y, mo, d, h, mi, s)


def parse_ofx(text: str) -> list[dict]:
    """Returns one entry per account statement in the file."""
    org = _ofx_tag(text, "ORG")
    out = []
    for m in re.finditer(r"<(STMTRS|CCSTMTRS)>(.*?)</\1>", text, re.S | re.I):
        st = m.group(2)
        card = m.group(1).upper() == "CCSTMTRS"
        acct = _ofx_tag(st, "ACCTID")
        acct_type = "credit card" if card else (_ofx_tag(st, "ACCTTYPE").lower() or "bank")
        currency = _ofx_tag(st, "CURDEF") or "USD"
        rows = []
        for t in re.finditer(r"<STMTTRN>(.*?)</STMTTRN>", st, re.S | re.I):
            b = t.group(1)
            when = _ofx_date(_ofx_tag(b, "DTPOSTED"))
            name, memo, ttype = _ofx_tag(b, "NAME"), _ofx_tag(b, "MEMO"), _ofx_tag(b, "TRNTYPE").upper()
            amount = _money(_ofx_tag(b, "TRNAMT"))
            fitid = _ofx_tag(b, "FITID") or _rowhash(when, amount, name + memo, 0)
            rows.append({"external_id": fitid, "transacted_at": when, "posted": when.date(), "amount": amount,
                         "payee": name, "description": memo or name, "memo": memo if memo != name else "",
                         "category": _category(name + " " + memo, amount, ttype == "XFER"),
                         "raw": {"kind": "ofx", "type": ttype, "check": _ofx_tag(b, "CHECKNUM")}})
        bal = _ofx_tag(st, "BALAMT")
        out.append({"kind": "ofx", "rows": rows, "currency": currency, "org": org,
                    "account": acct, "name": " ".join(x for x in (org, acct_type.title(), "…" + acct[-4:] if acct else "") if x),
                    "balance": _money(bal) if bal else None,
                    "balance_date": _ofx_date(_ofx_tag(st, "DTASOF")) if _ofx_tag(st, "DTASOF") else None})
    if not out:
        raise BillError(tr("This OFX/QFX file has no account statement in it"))
    return out


# ---------------- CSV (US banks and cards) ----------------
COLS = {  # first match wins, in this order
    "date": ("transaction date", "trans. date", "trans date", "date", "posting date", "post date", "posted date",
             "date posted", "effective date"),
    "posted": ("post date", "posting date", "posted date", "date posted"),
    "desc": ("description", "transaction description", "payee", "merchant", "merchant name", "name", "original description"),
    "amount": ("amount", "transaction amount", "amount (usd)", "amount usd", "net amount"),
    "debit": ("debit", "debits", "withdrawal", "withdrawals", "debit amount", "withdrawal amount", "charges", "money out"),
    "credit": ("credit", "credits", "deposit", "deposits", "credit amount", "deposit amount", "payments", "money in"),
    "category": ("category",),
    "type": ("type", "transaction type"),
    "id": ("reference", "reference number", "reference no.", "transaction id", "transaction reference", "id", "fitid"),
    "memo": ("memo", "extended details", "notes", "additional info"),
    "status": ("status",),
    "card": ("card no.", "card number", "card member", "account number", "account #", "account"),
}
ISSUERS = [  # (label, header signature, charges are positive in the file)
    ("American Express", {"date", "description", "amount", "extended details"}, True),
    ("American Express", {"date", "description", "card member", "account #", "amount"}, True),
    ("Discover", {"trans. date", "post date", "description", "amount", "category"}, True),
    ("Chase", {"transaction date", "post date", "description", "category", "type", "amount", "memo"}, False),
    ("Chase", {"details", "posting date", "description", "amount", "type", "balance"}, False),
    ("Capital One", {"transaction date", "posted date", "card no.", "description", "category", "debit", "credit"}, False),
    ("Citi", {"status", "date", "description", "debit", "credit"}, False),
    ("Bank of America", {"posted date", "reference number", "payee", "address", "amount"}, False),
    ("Bank of America", {"date", "description", "amount", "running bal."}, False),
]
TRANSFER_RE = re.compile(
    r"thank you|payment\s*-\s*thanks|"
    r"\b(chase|amex|american express|citi|discover|capital ?one|barclay\w*|synchrony|apple ?card|gs bank|bk of amer|"
    r"bank of america|wells fargo|us bank|card ?services?|credit ?card|crd)\b.{0,30}\b(pmt|pymt|payment|autopay|auto pay|epay|e-payment|ach)\b|"
    r"\bautopay\b|online transfer|transfer (to|from)\b|\bxfer\b|internal transfer|"
    r"余额宝|零钱通|提现|充值|还款", re.I)
REFUND_RE = re.compile(r"\brefund|\breturn\b|退款", re.I)


def _category(text: str, amount, xfer=False) -> str | None:
    if xfer or TRANSFER_RE.search(text or ""):
        return TRANSFER
    if amount > 0 and REFUND_RE.search(text or ""):
        return REFUND
    return None


def _rowhash(when, amount, desc, n) -> str:
    # abs(): importing the same file again with the sign flipped must update the rows, not duplicate them
    text = re.sub(r"\s+", " ", (desc or "").strip().lower())
    key = f"{when:%Y-%m-%d}|{abs(Decimal(amount)):.2f}|{text}|{n}"
    return "h:" + hashlib.sha1(key.encode()).hexdigest()[:20]


def _find_header(rows):
    for i, r in enumerate(rows[:40]):
        cells = [_clean(c).lower() for c in r]
        has = lambda k: any(c in COLS[k] for c in cells)  # noqa: E731
        if has("date") and has("desc") and (has("amount") or has("debit") or has("credit")):
            return i
    return None


def parse_csv(name: str, rows: list[list[str]], flip: bool | None = None) -> dict:
    h = _find_header(rows)
    if h is None:
        # Wells Fargo: no header — date, amount, *, check no., description
        data = [r for r in rows if r and any(_clean(c) for c in r)]
        if data and all(len(r) >= 5 and _is_date(r[0]) for r in data[:5]):
            head, body, org = ["date", "amount", "", "", "description"], data, "Wells Fargo"
        else:
            raise BillError(tr("Could not find the columns in this CSV (need a date, a description and an amount or "
                               "debit/credit column). Download the file again as CSV or OFX/QFX from your bank."))
    else:
        head, body, org = [_clean(c).lower() for c in rows[h]], rows[h + 1:], ""
    col = {}
    for key, names in COLS.items():
        for n in names:
            if n in head:
                col[key] = head.index(n)
                break
    if col.get("posted") == col.get("date"):
        col.pop("posted", None)
    issuer_flip = False
    hs = set(head)
    for label, sig, pos in ISSUERS:
        if sig <= hs:
            org, issuer_flip = label, pos
            break
    get = lambda r, k: _clean(r[col[k]]) if k in col and col[k] < len(r) else ""  # noqa: E731
    out, seen, card_hint = [], {}, ""
    for r in body:
        if not r or not get(r, "date") or not _is_date(get(r, "date")):
            continue
        when = _when(get(r, "date"))
        if "amount" in col and get(r, "amount"):
            amount = _money(get(r, "amount"))
        else:
            deb, cre = get(r, "debit"), get(r, "credit")
            amount = (abs(_money(cre)) if cre else 0) - (abs(_money(deb)) if deb else 0)
            amount = Decimal(amount)
        desc, memo, ttype = get(r, "desc"), get(r, "memo"), get(r, "type")
        card_hint = card_hint or get(r, "card")
        out.append({"when": when, "amount": amount, "desc": desc, "memo": memo, "type": ttype,
                    "category_src": get(r, "category"), "ref": get(r, "id"), "status": get(r, "status"),
                    "posted": _when(get(r, "posted")).date() if get(r, "posted") and _is_date(get(r, "posted")) else when.date()})
    if not out:
        raise BillError(tr("No transactions found in this file"))
    # Sign: we store spending as negative. Some cards export charges as positive numbers.
    if flip is None and "amount" in col:
        pays = [t for t in out if re.search(r"thank you|payment", t["desc"], re.I) or t["type"].lower() == "payment"]
        others = [t for t in out if t not in pays]
        auto = issuer_flip or (pays and sum(t["amount"] < 0 for t in pays) > len(pays) / 2
                               and others and sum(t["amount"] > 0 for t in others) > len(others) / 2)
        flip = bool(auto)
    rows_out = []
    for t in out:
        amount = -t["amount"] if flip and "amount" in col else t["amount"]
        base = (t["when"], amount, t["desc"])
        seen[base] = seen.get(base, -1) + 1
        ext = t["ref"] or _rowhash(t["when"], amount, t["desc"], seen[base])
        rows_out.append({"external_id": ext, "transacted_at": t["when"], "posted": t["posted"], "amount": amount,
                         "payee": "", "description": t["desc"], "memo": t["memo"],
                         "category": TRANSFER if t["type"].lower() == "payment" and amount > 0 else _category(t["desc"] + " " + t["memo"], amount),
                         "pending": t["status"].lower() == "pending",
                         "raw": {"kind": "csv", "type": t["type"], "bank_category": t["category_src"]}})
    return {"kind": "csv", "rows": rows_out, "org": org, "flip": flip, "currency": "USD",
            "card": re.sub(r"\D", "", card_hint)[-4:], "name_hint": _name_from_file(name, org, card_hint)}


def _name_from_file(name: str, org: str, card: str) -> str:
    stem = PurePosixPath(name).stem
    stem = re.sub(r"(?i)[_\- ]*(activity|transactions?|statement|download|export|history|\d{6,}|\d{4}-\d{2}-\d{2}).*$", "", stem)
    stem = re.sub(r"[_\-]+", " ", stem).strip()
    last4 = re.sub(r"\D", "", card or "")[-4:]
    parts = [org or stem or tr("Imported account")]
    if last4:
        parts.append("…" + last4)
    elif org and stem and stem.lower() != org.lower():
        parts.append(stem)
    return " ".join(parts)[:80]


# ---------------- Alipay / WeChat Pay ----------------
def _wallet_header(rows):
    for i, r in enumerate(rows):
        if r and _clean(r[0]) == "交易时间" and len([c for c in r if _clean(c)]) >= 6:
            return i
    return None


def _funding(method: str) -> str:
    if re.search(r"银行|信用卡|储蓄卡|借记卡", method):
        return "card"
    if "花呗" in method or "白条" in method:
        return "credit"
    return "wallet" if method and method != "/" else ""


def parse_wallet(rows) -> dict | None:
    h = _wallet_header(rows)
    if h is None:
        return None
    head = [_clean(c) for c in rows[h]]
    col = {c: i for i, c in enumerate(head) if c}
    get = lambda r, k: _clean(r[col[k]]) if k in col and col[k] < len(r) else ""  # noqa: E731
    if "交易订单号" in col:
        kind = "alipay"
    elif "交易单号" in col:
        kind = "wechat"
    else:
        return None
    text = "\n".join(",".join(_clean(c) for c in r) for r in rows[:h])
    account = ""
    if (a := re.search(r"支付宝账户[:：]\s*\[?([^\],\n]+)", text)):
        account = a.group(1).strip()
    if (a := re.search(r"微信昵称[:：]\s*\[([^\]]+)\]", text)):
        account = a.group(1).strip()
    out, closed = [], []
    for r in rows[h + 1:]:
        if not r or not _clean(r[0]) or _clean(r[0]).startswith("-"):
            continue
        if kind == "alipay":
            status, inout, oid = get(r, "交易状态"), get(r, "收/支"), get(r, "交易订单号")
            method, cat_src, goods = get(r, "收/付款方式"), get(r, "交易分类"), get(r, "商品说明")
        else:
            status, inout, oid = get(r, "当前状态"), get(r, "收/支"), get(r, "交易单号")
            method, cat_src, goods = get(r, "支付方式"), get(r, "交易类型"), get(r, "商品")
        if not oid:
            continue
        amt = abs(_money(get(r, "金额") or get(r, "金额(元)")))
        if re.search(r"交易关闭|失败|已撤销|未支付|等待付款", status):
            closed.append((get(r, "商家订单号") or get(r, "商户单号"), get(r, "交易对方"), amt))
            continue
        refund = "退款" in status and inout != "支出" or "退款" in cat_src
        if inout == "支出":
            amount, category = -amt, None
        elif inout == "收入":
            amount, category = amt, (REFUND if refund else None)
        elif refund:
            amount, category = amt, REFUND
        else:  # 不计收支: withdrawals, top-ups, wealth-management moves, repayments
            amount, category = amt, TRANSFER
        when = _when(r[0])
        out.append({"external_id": oid, "transacted_at": when, "posted": when.date(), "amount": amount,
                    "payee": get(r, "交易对方"), "description": goods or cat_src, "memo": get(r, "备注").strip("/"),
                    "category": category,
                    "raw": {"kind": kind, "type": cat_src, "status": status, "in_out": inout, "method": method,
                            "funding": _funding(method), "merchant_order": get(r, "商家订单号") or get(r, "商户单号")}})

    def closed_refund(t):  # refund of a closed order: the money never left, so don't count the refund
        if t["category"] != REFUND:
            return False
        return any(mo and mo == t["raw"]["merchant_order"] or payee and payee == t["payee"] and a == t["amount"]
                   for mo, payee, a in closed)
    kept = [t for t in out if not closed_refund(t)]
    return {"kind": kind, "rows": kept, "org": WALLET_LABEL[kind], "currency": "CNY", "account": account or "default",
            "name": WALLET_LABEL[kind] + (f" ({account})" if account else ""), "skipped": len(closed) + len(out) - len(kept)}


def parse(name: str, data: bytes, flip: bool | None = None) -> list[dict]:
    """Returns a list of statements: {kind, rows, org, currency, account? name? name_hint? ...}."""
    head = data[:2000].decode("latin-1", "replace").upper()
    if name.lower().endswith((".ofx", ".qfx", ".qbo")) or "OFXHEADER" in head or "<OFX>" in head:
        return parse_ofx(_text(data))
    rows = _rows(name, data)
    if (w := parse_wallet(rows)):
        return [w]
    return [parse_csv(name, rows, flip)]


# ---------------- writing ----------------
def _account(st: dict, choice: str, new_name: str) -> int:
    """Pick the account: OFX/wallets carry their own; CSV uses the form choice, a new name, or the file name."""
    if st.get("account"):
        src = st["kind"] if st["kind"] in WALLETS else "ofx"
        row = q1("""INSERT INTO finance_accounts(source, external_id, org, name, currency) VALUES (%s,%s,%s,%s,%s)
                    ON CONFLICT (source, external_id) DO UPDATE SET updated_at = now() RETURNING id""",
                 (src, st["account"], st.get("org", ""), st.get("name") or st["account"], st.get("currency", "USD")))
        if st.get("balance") is not None:
            q("UPDATE finance_accounts SET balance=%s, balance_date=%s WHERE id=%s",
              (st["balance"], st.get("balance_date"), row["id"]))
        return row["id"]
    if choice and choice.isdigit():
        return int(choice)
    name = (new_name or "").strip()[:80] or st.get("name_hint") or tr("Imported account")
    row = q1("""INSERT INTO finance_accounts(source, external_id, org, name, currency) VALUES ('import', %s, %s, %s, %s)
                ON CONFLICT (source, external_id) DO UPDATE SET updated_at = now() RETURNING id""",
             (name.lower(), st.get("org", ""), name, st.get("currency", "USD")))
    return row["id"]


def import_statement(st: dict, choice="", new_name="") -> dict:
    acc = _account(st, choice, new_name)
    if st["kind"] == "csv":
        q("UPDATE finance_accounts SET import_flip=%s WHERE id=%s", (bool(st.get("flip")), acc))
    cur = q1("SELECT currency FROM finance_accounts WHERE id=%s", (acc,))["currency"]
    res = {"new": 0, "updated": 0, "skipped": st.get("skipped", 0), "transfers": 0}
    for t in st["rows"]:
        r = q1("""INSERT INTO finance_transactions(account_id, external_id, posted, transacted_at, amount, currency,
                                                   description, payee, memo, category, pending, raw)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                  ON CONFLICT (account_id, external_id) DO UPDATE SET
                    amount=EXCLUDED.amount, description=EXCLUDED.description, payee=EXCLUDED.payee, memo=EXCLUDED.memo,
                    pending=EXCLUDED.pending, raw=EXCLUDED.raw, updated_at=now(),
                    category=COALESCE(finance_transactions.category, EXCLUDED.category)
                  RETURNING (xmax = 0) AS inserted""",
               (acc, t["external_id"], t["posted"], t["transacted_at"], t["amount"], cur, t["description"], t["payee"],
                t["memo"], t["category"], bool(t.get("pending")), Jsonb(t["raw"])))
        res["new" if r["inserted"] else "updated"] += 1
        res["transfers"] += t["category"] == TRANSFER
    if st["rows"]:
        res["period"] = [str(min(t["posted"] for t in st["rows"])), str(max(t["posted"] for t in st["rows"]))]
    res["account"] = q1("SELECT coalesce(nullif(nickname,''), name) AS n FROM finance_accounts WHERE id=%s", (acc,))["n"]
    return res


def link_wallet_duplicates() -> int:
    """A wallet payment funded by a bank card ↔ the same money in the bank feed: mark the bank line as duplicate."""
    q("""UPDATE finance_transactions t SET dup_of = NULL WHERE dup_of IS NOT NULL
         AND NOT EXISTS (SELECT 1 FROM finance_transactions w WHERE w.id = t.dup_of)""")
    hints = " OR ".join(["(b.description || ' ' || b.payee || ' ' || b.memo) ILIKE %s"] * len(BANK_HINTS))
    rows = q(f"""
        WITH cand AS (
          SELECT DISTINCT ON (b.id) b.id AS bank_id, w.id AS wallet_id
          FROM finance_transactions w
          JOIN finance_accounts wa ON wa.id = w.account_id AND wa.source IN ('alipay', 'wechat')
          JOIN finance_transactions b ON b.amount = w.amount AND b.posted BETWEEN w.posted AND w.posted + 3
          JOIN finance_accounts ba ON ba.id = b.account_id AND ba.source NOT IN ('alipay', 'wechat')
          WHERE w.raw->>'funding' = 'card' AND b.dup_of IS NULL AND ({hints})
            AND NOT EXISTS (SELECT 1 FROM finance_transactions x WHERE x.dup_of = w.id)
          ORDER BY b.id, abs(b.posted - w.posted), w.id
        )
        UPDATE finance_transactions t SET dup_of = cand.wallet_id FROM cand WHERE t.id = cand.bank_id RETURNING t.id""",
             [f"%{h}%" for h in BANK_HINTS])
    return len(rows)


def _needs_account(statements) -> bool:
    return any(not s.get("account") for s in statements)


def handle_file(fid: int, password: str = "", choice: str = "", new_name: str = "", flip: str = "auto",
                require_account=False) -> dict:
    f = q1("SELECT * FROM bill_files WHERE id=%s", (fid,))
    data, name = bytes(f["data"]), f["filename"]
    flip_v = None if flip == "auto" else flip == "yes"
    try:
        is_zip = name.lower().endswith(".zip") or data[:2] == b"PK" and not name.lower().endswith(".xlsx")
        files = _unzip(data, password) if is_zip else [(name, data)]
        statements = [s for n, d in files for s in parse(n, d, flip_v)]
        if require_account and not choice and not new_name and _needs_account(statements):
            raise BillError(tr("CSV files do not say which account they are from: pick the account and import"), pending=True)
        total = {"new": 0, "updated": 0, "skipped": 0, "transfers": 0, "dups": 0, "accounts": []}
        for st in statements:
            r = import_statement(st, choice, new_name)
            for k in ("new", "updated", "skipped", "transfers"):
                total[k] += r[k]
            total["accounts"].append(r["account"])
            if r.get("period"):
                p = total.get("period") or r["period"]
                total["period"] = [min(p[0], r["period"][0]), max(p[1], r["period"][1])]
        total["dups"] = link_wallet_duplicates()
        q("UPDATE bill_files SET status='imported', kind=%s, stats=%s, message='', imported_at=now() WHERE id=%s",
          (statements[0]["kind"], Jsonb(total), fid))
        return total
    except BillError as e:
        q("UPDATE bill_files SET status=%s, message=%s WHERE id=%s", ("pending" if e.pending else "failed", str(e), fid))
        raise


def save_file(filename: str, data: bytes, origin: str = "upload", record_id=None) -> tuple[int, bool]:
    """Store the file once (same content = same file). Returns (id, is_new)."""
    if len(data) > MAX_FILE:
        raise BillError(tr("File too large (over 20 MB); statement files are usually a few hundred KB"))
    h = hashlib.sha256(data).hexdigest()
    if (old := q1("SELECT id FROM bill_files WHERE sha256=%s", (h,))):
        return old["id"], False
    row = q1("INSERT INTO bill_files(filename, sha256, data, origin, record_id) VALUES (%s,%s,%s,%s,%s) RETURNING id",
             (filename[:200], h, data, origin, record_id))
    return row["id"], True


# ---------------- statement files arriving by e-mail ----------------
SENDER_HINT = re.compile(r"alipay|tenpay|wechat|weixin|tencent", re.I)
NAME_HINT = re.compile(r"statement|transaction|activity|export|支付宝|微信|alipay|wechat|账单|流水|交易明细", re.I)


def from_mail(msg, sender: str, record_id) -> int:
    """Called by the IMAP connector. Attachments that look like statements are kept; files that identify their
    own account (OFX, Alipay, WeChat) are imported right away, others wait for the user to pick an account."""
    n = 0
    for part in msg.walk():
        fn = part.get_filename()
        if not fn or not fn.lower().endswith(FILE_EXT):
            continue
        ofx = fn.lower().endswith((".ofx", ".qfx", ".qbo"))
        if not (ofx or SENDER_HINT.search(sender or "") or NAME_HINT.search(fn)):
            continue
        data = part.get_payload(decode=True) or b""
        if not data:
            continue
        try:
            fid, new = save_file(fn, data, "mail", record_id)
        except BillError:
            continue
        if new:
            n += 1
            try:
                handle_file(fid, require_account=True)
            except BillError:
                pass
            except Exception:  # noqa: BLE001
                log.exception("mail statement import failed")
    return n


# ---------------- pages ----------------
def _back(msg):
    return RedirectResponse("/bills?msg=" + quote(msg[:300]), status_code=303)


def _summary(st: dict) -> str:
    s = tr("{new} new, {updated} already there", new=st.get("new", 0), updated=st.get("updated", 0))
    if st.get("accounts"):
        s = ", ".join(dict.fromkeys(st["accounts"])) + ": " + s
    if st.get("transfers"):
        s += tr("; transfers between your own accounts (not counted as income or spending): {n}", n=st["transfers"])
    if st.get("skipped"):
        s += tr("; skipped {n} closed or failed", n=st["skipped"])
    if st.get("dups"):
        s += tr("; {n} bank lines matched wallet payments (counted once)", n=st["dups"])
    return s


def import_accounts():
    return q("""SELECT a.id, a.source, a.org, coalesce(nullif(a.nickname,''), a.name) AS name, a.currency, a.import_flip,
                       count(t.id) AS n, min(t.posted) AS since, max(t.posted) AS until
                FROM finance_accounts a LEFT JOIN finance_transactions t ON t.account_id = a.id
                WHERE a.source IN ('import', 'ofx', 'alipay', 'wechat')
                GROUP BY a.id ORDER BY max(t.posted) DESC NULLS LAST, a.id""")


@router.get("/bills", response_class=HTMLResponse)
def page(request: Request, msg: str = ""):
    from .main import page_auth, tpl
    page_auth(request)
    files = q("""SELECT id, filename, origin, kind, status, message, stats, created_at, imported_at
                 FROM bill_files ORDER BY id DESC LIMIT 50""")
    for f in files:
        f["summary"] = _summary(f["stats"]) if f["status"] == "imported" and f["stats"] else ""
    accounts = import_accounts()
    return tpl.TemplateResponse(request, "bills.html", {"files": files, "accounts": accounts,
                                                        "choosable": [a for a in accounts if a["source"] == "import"],
                                                        "msg": msg, "help": "bills"})


@router.post("/bills/upload")
async def upload(request: Request, file: UploadFile = File(...), password: str = Form(""), account: str = Form(""),
                 new_name: str = Form(""), flip: str = Form("auto")):
    from .main import page_auth
    page_auth(request)
    data = await file.read()
    if not data:
        return _back(tr("No file selected"))
    try:
        fid, new = save_file(file.filename or "statement", data)
        if not new and q1("SELECT status FROM bill_files WHERE id=%s", (fid,))["status"] == "imported" and flip == "auto":
            return _back(tr("This file was already imported"))
        return _back(tr("Imported: {s}", s=_summary(handle_file(fid, password, account, new_name, flip))))
    except BillError as e:
        return _back(tr("Not imported: {e}", e=e))
    except Exception as e:  # noqa: BLE001
        log.exception("bill import failed")
        return _back(tr("Import error: {e}", e=e))


@router.post("/bills/{fid}/import")
def import_pending(request: Request, fid: int, password: str = Form(""), account: str = Form(""),
                   new_name: str = Form(""), flip: str = Form("auto")):
    from .main import page_auth
    page_auth(request)
    try:
        return _back(tr("Imported: {s}", s=_summary(handle_file(fid, password, account, new_name, flip))))
    except BillError as e:
        return _back(tr("Not imported: {e}", e=e))


@router.post("/bills/{fid}/delete")
def delete(request: Request, fid: int):
    from .main import page_auth
    page_auth(request)
    q("DELETE FROM bill_files WHERE id=%s", (fid,))
    return _back(tr("File deleted (imported transactions are kept)"))


@router.post("/bills/account/{aid}")
def account_edit(request: Request, aid: int, name: str = Form(""), action: str = Form("rename")):
    from .main import page_auth
    page_auth(request)
    if action == "delete":
        q("DELETE FROM finance_accounts WHERE id=%s AND source IN ('import','ofx','alipay','wechat')", (aid,))
        return _back(tr("Account and its imported transactions deleted"))
    if name.strip():
        q("UPDATE finance_accounts SET nickname=%s WHERE id=%s", (name.strip()[:80], aid))
    return _back(tr("Saved"))
