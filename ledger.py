"""Core accounting logic: schema, double-entry posting, documents, reports.

All money is stored as integer cents to avoid floating point errors.
"""
import sqlite3
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

CURRENCY = "KES"
DEFAULT_VAT = Decimal("16")

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(
  id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  type TEXT NOT NULL CHECK(type IN ('asset','liability','equity','income','expense')),
  is_bank INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS contacts(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('customer','vendor')),
  email TEXT, phone TEXT, address TEXT, pin TEXT);
CREATE TABLE IF NOT EXISTS journal_entries(
  id INTEGER PRIMARY KEY, date TEXT NOT NULL, memo TEXT, ref TEXT, source TEXT, source_id INTEGER);
CREATE TABLE IF NOT EXISTS journal_lines(
  id INTEGER PRIMARY KEY, entry_id INTEGER NOT NULL REFERENCES journal_entries(id) ON DELETE CASCADE,
  account_id INTEGER NOT NULL REFERENCES accounts(id), debit INTEGER NOT NULL DEFAULT 0,
  credit INTEGER NOT NULL DEFAULT 0, CHECK(debit>=0 AND credit>=0));
CREATE TABLE IF NOT EXISTS docs(
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('invoice','bill')),
  number TEXT NOT NULL, contact_id INTEGER NOT NULL REFERENCES contacts(id),
  date TEXT NOT NULL, due_date TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
  subtotal INTEGER NOT NULL, tax INTEGER NOT NULL, total INTEGER NOT NULL,
  paid INTEGER NOT NULL DEFAULT 0, notes TEXT, entry_id INTEGER);
CREATE TABLE IF NOT EXISTS doc_lines(
  id INTEGER PRIMARY KEY, doc_id INTEGER NOT NULL REFERENCES docs(id) ON DELETE CASCADE,
  description TEXT, qty TEXT NOT NULL, unit_price INTEGER NOT NULL, amount INTEGER NOT NULL,
  account_id INTEGER NOT NULL REFERENCES accounts(id));
CREATE TABLE IF NOT EXISTS payments(
  id INTEGER PRIMARY KEY, doc_id INTEGER NOT NULL REFERENCES docs(id), date TEXT NOT NULL,
  amount INTEGER NOT NULL, account_id INTEGER NOT NULL REFERENCES accounts(id),
  method TEXT, entry_id INTEGER);
CREATE INDEX IF NOT EXISTS ix_lines_acct ON journal_lines(account_id);
CREATE INDEX IF NOT EXISTS ix_lines_entry ON journal_lines(entry_id);
"""

# (code, name, type, is_bank) -- a Kenya-flavoured starter chart of accounts
SEED_ACCOUNTS = [
    ("1000", "Cash on Hand", "asset", 1), ("1010", "Bank Account", "asset", 1),
    ("1020", "M-Pesa", "asset", 1), ("1100", "Accounts Receivable", "asset", 0),
    ("1300", "VAT Input (Recoverable)", "asset", 0), ("1500", "Equipment", "asset", 0),
    ("2000", "Accounts Payable", "liability", 0), ("2100", "VAT Payable", "liability", 0),
    ("2200", "PAYE & Payroll Liabilities", "liability", 0), ("2500", "Loans Payable", "liability", 0),
    ("3000", "Owner's Equity", "equity", 0), ("3200", "Owner's Drawings", "equity", 0),
    ("4000", "Sales Revenue", "income", 0), ("4100", "Service Revenue", "income", 0),
    ("4900", "Other Income", "income", 0), ("5000", "Cost of Goods Sold", "expense", 0),
    ("6000", "Rent", "expense", 0), ("6100", "Salaries & Wages", "expense", 0),
    ("6200", "Utilities", "expense", 0), ("6300", "Internet & Phone", "expense", 0),
    ("6400", "Transport & Fuel", "expense", 0), ("6500", "Office Supplies", "expense", 0),
    ("6600", "Marketing & Advertising", "expense", 0), ("6700", "Professional Fees", "expense", 0),
    ("6800", "Bank & M-Pesa Charges", "expense", 0), ("6900", "Miscellaneous Expense", "expense", 0),
]
AR, AP, VAT_OUT, VAT_IN = "1100", "2000", "2100", "1300"


class AccountingError(ValueError):
    pass


# ---------- helpers ----------
def cents(v):
    try:
        d = Decimal(str(v if v not in (None, "") else "0").replace(",", ""))
    except InvalidOperation:
        raise AccountingError(f"Invalid amount: {v!r}")
    return int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def dec(v, default="0"):
    try:
        return Decimal(str(v if v not in (None, "") else default).replace(",", ""))
    except InvalidOperation:
        raise AccountingError(f"Invalid number: {v!r}")


def money(c):
    return f"{Decimal(c or 0) / 100:,.2f}"


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def init_db(db):
    db.executescript(SCHEMA)
    if not db.execute("SELECT 1 FROM accounts").fetchone():
        db.executemany("INSERT INTO accounts(code,name,type,is_bank) VALUES(?,?,?,?)", SEED_ACCOUNTS)
    db.commit()


def acct_id(db, code):
    r = db.execute("SELECT id FROM accounts WHERE code=?", (code,)).fetchone()
    if not r:
        raise AccountingError(f"System account {code} is missing")
    return r["id"]


# ---------- posting ----------
def post_entry(db, when, memo, lines, source=None, source_id=None, ref=None):
    """lines: iterable of (account_id, debit_cents, credit_cents). Must balance."""
    lines = [(a, d, c) for a, d, c in lines if d or c]
    td, tc = sum(l[1] for l in lines), sum(l[2] for l in lines)
    if not lines or td != tc or td <= 0:
        raise AccountingError(f"Entry is not balanced (debits {money(td)} vs credits {money(tc)})")
    cur = db.execute("INSERT INTO journal_entries(date,memo,ref,source,source_id) VALUES(?,?,?,?,?)",
                     (when, memo, ref, source, source_id))
    eid = cur.lastrowid
    db.executemany("INSERT INTO journal_lines(entry_id,account_id,debit,credit) VALUES(?,?,?,?)",
                   [(eid, a, d, c) for a, d, c in lines])
    return eid


def reverse_entry(db, entry_id, when, memo):
    rows = db.execute("SELECT account_id,debit,credit FROM journal_lines WHERE entry_id=?", (entry_id,)).fetchall()
    return post_entry(db, when, memo, [(r["account_id"], r["credit"], r["debit"]) for r in rows],
                      source="reversal", source_id=entry_id)


def next_number(db, kind):
    prefix = "INV" if kind == "invoice" else "BILL"
    n = db.execute("SELECT COUNT(*) FROM docs WHERE kind=?", (kind,)).fetchone()[0] + 1
    while db.execute("SELECT 1 FROM docs WHERE kind=? AND number=?", (kind, f"{prefix}-{n:04d}")).fetchone():
        n += 1
    return f"{prefix}-{n:04d}"


# ---------- invoices & bills ----------
def create_doc(db, kind, contact_id, when, due, items, vat_rate, notes="", number=None):
    """items: list of dicts(description, qty, unit_price, account_id)."""
    clean = []
    for it in items:
        if not (it.get("description") or "").strip() and not dec(it.get("unit_price")):
            continue
        qty, price = dec(it["qty"], "1"), cents(it["unit_price"])
        amount = int((Decimal(price) * qty).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        clean.append((it["description"], str(qty), price, amount, int(it["account_id"])))
    if not clean:
        raise AccountingError("Add at least one line item")
    if not db.execute("SELECT 1 FROM contacts WHERE id=?", (contact_id,)).fetchone():
        raise AccountingError("Choose a customer/vendor")
    subtotal = sum(c[3] for c in clean)
    tax = int((Decimal(subtotal) * vat_rate / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    total = subtotal + tax
    if total <= 0:
        raise AccountingError("Total must be greater than zero")
    number = number or next_number(db, kind)
    cur = db.execute("INSERT INTO docs(kind,number,contact_id,date,due_date,subtotal,tax,total,notes) "
                     "VALUES(?,?,?,?,?,?,?,?,?)", (kind, number, contact_id, when, due, subtotal, tax, total, notes))
    did = cur.lastrowid
    db.executemany("INSERT INTO doc_lines(doc_id,description,qty,unit_price,amount,account_id) VALUES(?,?,?,?,?,?)",
                   [(did, *c) for c in clean])
    per_acct = {}
    for _, _, _, amount, a in clean:
        per_acct[a] = per_acct.get(a, 0) + amount
    if kind == "invoice":
        lines = [(acct_id(db, AR), total, 0)] + [(a, 0, v) for a, v in per_acct.items()] + [(acct_id(db, VAT_OUT), 0, tax)]
        memo = f"Invoice {number}"
    else:
        lines = [(a, v, 0) for a, v in per_acct.items()] + [(acct_id(db, VAT_IN), tax, 0), (acct_id(db, AP), 0, total)]
        memo = f"Bill {number}"
    eid = post_entry(db, when, memo, lines, source=kind, source_id=did, ref=number)
    db.execute("UPDATE docs SET entry_id=? WHERE id=?", (eid, did))
    return did


def record_payment(db, doc_id, when, amount, bank_id, method=""):
    doc = db.execute("SELECT * FROM docs WHERE id=?", (doc_id,)).fetchone()
    if not doc or doc["status"] == "void":
        raise AccountingError("Document not found or void")
    if amount <= 0 or amount > doc["total"] - doc["paid"]:
        raise AccountingError(f"Payment must be between 0.01 and {money(doc['total'] - doc['paid'])}")
    cur = db.execute("INSERT INTO payments(doc_id,date,amount,account_id,method) VALUES(?,?,?,?,?)",
                     (doc_id, when, amount, bank_id, method))
    if doc["kind"] == "invoice":
        lines, memo = [(bank_id, amount, 0), (acct_id(db, AR), 0, amount)], f"Payment received {doc['number']}"
    else:
        lines, memo = [(acct_id(db, AP), amount, 0), (bank_id, 0, amount)], f"Payment made {doc['number']}"
    eid = post_entry(db, when, memo, lines, source="payment", source_id=cur.lastrowid, ref=doc["number"])
    db.execute("UPDATE payments SET entry_id=? WHERE id=?", (eid, cur.lastrowid))
    db.execute("UPDATE docs SET paid=paid+? WHERE id=?", (amount, doc_id))


def void_doc(db, doc_id, when):
    doc = db.execute("SELECT * FROM docs WHERE id=?", (doc_id,)).fetchone()
    if not doc or doc["status"] == "void":
        raise AccountingError("Document not found or already void")
    if doc["paid"]:
        raise AccountingError("Cannot void a document with payments recorded")
    reverse_entry(db, doc["entry_id"], when, f"Void {doc['number']}")
    db.execute("UPDATE docs SET status='void' WHERE id=?", (doc_id,))


def doc_state(doc, today=None):
    today = today or date.today().isoformat()
    if doc["status"] == "void":
        return "void"
    if doc["paid"] >= doc["total"]:
        return "paid"
    if doc["due_date"] < today:
        return "overdue"
    return "partial" if doc["paid"] else "open"


def record_expense(db, when, expense_id, bank_id, amount, vat_included, memo):
    """Direct expense paid from a bank/cash account (optionally with recoverable VAT)."""
    if amount <= 0:
        raise AccountingError("Amount must be greater than zero")
    vat = 0
    if vat_included:
        vat = int((Decimal(amount) * DEFAULT_VAT / (100 + DEFAULT_VAT)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return post_entry(db, when, memo or "Expense", [(expense_id, amount - vat, 0), (acct_id(db, VAT_IN), vat, 0),
                                                    (bank_id, 0, amount)], source="expense")


# ---------- reporting ----------
def balances(db, start=None, end=None):
    rows = db.execute("""
      SELECT a.id,a.code,a.name,a.type,a.is_bank, COALESCE(SUM(x.debit),0) d, COALESCE(SUM(x.credit),0) c
      FROM accounts a LEFT JOIN (
         SELECT l.account_id,l.debit,l.credit FROM journal_lines l JOIN journal_entries e ON e.id=l.entry_id
         WHERE (? IS NULL OR e.date>=?) AND (? IS NULL OR e.date<=?)) x ON x.account_id=a.id
      GROUP BY a.id ORDER BY a.code""", (start, start, end, end)).fetchall()
    out = []
    for r in rows:
        bal = r["d"] - r["c"] if r["type"] in ("asset", "expense") else r["c"] - r["d"]
        out.append({**dict(r), "balance": bal})
    return out


def trial_balance(db, end=None):
    rows = [r for r in balances(db, None, end) if r["d"] or r["c"]]
    for r in rows:
        net = r["d"] - r["c"]
        r["tb_debit"], r["tb_credit"] = (net, 0) if net >= 0 else (0, -net)
    return rows, sum(r["tb_debit"] for r in rows), sum(r["tb_credit"] for r in rows)


def profit_loss(db, start, end):
    rows = [r for r in balances(db, start, end) if r["type"] in ("income", "expense") and r["balance"]]
    inc = [r for r in rows if r["type"] == "income"]
    exp = [r for r in rows if r["type"] == "expense"]
    ti, te = sum(r["balance"] for r in inc), sum(r["balance"] for r in exp)
    return inc, exp, ti, te, ti - te


def balance_sheet(db, end):
    rows = balances(db, None, end)
    sect = {t: [r for r in rows if r["type"] == t and r["balance"]] for t in ("asset", "liability", "equity")}
    net = sum(r["balance"] for r in rows if r["type"] == "income") - sum(r["balance"] for r in rows if r["type"] == "expense")
    ta = sum(r["balance"] for r in sect["asset"])
    tl = sum(r["balance"] for r in sect["liability"])
    te = sum(r["balance"] for r in sect["equity"]) + net
    return sect, net, ta, tl, te


def aging(db, kind, today=None):
    today = date.fromisoformat(today) if today else date.today()
    docs = db.execute("SELECT d.*,c.name cname FROM docs d JOIN contacts c ON c.id=d.contact_id "
                      "WHERE d.kind=? AND d.status='open' AND d.paid<d.total", (kind,)).fetchall()
    buckets = ["Current", "1-30", "31-60", "61-90", "90+"]
    table = {}
    for d in docs:
        late = (today - date.fromisoformat(d["due_date"])).days
        b = 0 if late <= 0 else 1 if late <= 30 else 2 if late <= 60 else 3 if late <= 90 else 4
        row = table.setdefault(d["cname"], [0] * 5)
        row[b] += d["total"] - d["paid"]
    rows = [(n, v, sum(v)) for n, v in sorted(table.items())]
    totals = [sum(r[1][i] for r in rows) for i in range(5)]
    return buckets, rows, totals, sum(totals)


def monthly(db, months=6):
    today = date.today().replace(day=1)
    out = []
    for i in range(months - 1, -1, -1):
        y, m = today.year, today.month - i
        while m <= 0:
            m += 12
            y -= 1
        s = date(y, m, 1)
        e = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
        _, _, ti, te, _ = profit_loss(db, s.isoformat(), e.isoformat())
        out.append((s.strftime("%b %y"), ti, te))
    return out
