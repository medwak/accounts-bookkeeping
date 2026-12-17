"""Books - a small QuickBooks-style accounting app.  Run: python app.py"""
import os
from datetime import date, timedelta

from flask import Flask, flash, g, redirect, render_template, request, url_for

import ledger as L

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-change-me")
app.config["DB_PATH"] = os.environ.get("BOOKS_DB", os.path.join(os.path.dirname(__file__), "books.db"))
app.jinja_env.filters["money"] = L.money
app.jinja_env.globals.update(CURRENCY=L.CURRENCY, doc_state=L.doc_state, today=lambda: date.today().isoformat())


def db():
    if "db" not in g:
        g.db = L.connect(app.config["DB_PATH"])
        L.init_db(g.db)
    return g.db


@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d:
        d.close()


def accounts(types=None, bank=False):
    q, args = "SELECT * FROM accounts WHERE active=1", []
    if types:
        q += f" AND type IN ({','.join('?' * len(types))})"
        args += types
    if bank:
        q += " AND is_bank=1"
    return db().execute(q + " ORDER BY code", args).fetchall()


def guarded(fn):
    """Run fn(); commit on success, roll back + flash on accounting errors."""
    try:
        r = fn()
        db().commit()
        return r
    except L.AccountingError as e:
        db().rollback()
        flash(str(e), "error")
    return None


def period():
    today = date.today()
    start = request.args.get("start") or today.replace(month=1, day=1).isoformat()
    end = request.args.get("end") or today.isoformat()
    return start, end


# ---------- dashboard ----------
@app.route("/")
def dashboard():
    d = db()
    bal = {r["code"]: r for r in L.balances(d)}
    start = date.today().replace(month=1, day=1).isoformat()
    _, _, ti, te, net = L.profit_loss(d, start, date.today().isoformat())
    banks = [r for r in bal.values() if r["is_bank"]]
    overdue = d.execute("SELECT d.*,c.name cname FROM docs d JOIN contacts c ON c.id=d.contact_id WHERE d.kind='invoice' "
                        "AND d.status='open' AND d.paid<d.total AND d.due_date<? ORDER BY d.due_date LIMIT 8",
                        (date.today().isoformat(),)).fetchall()
    recent = d.execute("SELECT * FROM journal_entries ORDER BY date DESC,id DESC LIMIT 8").fetchall()
    months = L.monthly(d)
    peak = max([1] + [max(m[1], m[2]) for m in months])
    return render_template("dashboard.html", ar=bal[L.AR]["balance"], ap=bal[L.AP]["balance"], banks=banks,
                           income=ti, expense=te, net=net, overdue=overdue, recent=recent, months=months, peak=peak)


# ---------- chart of accounts ----------
@app.route("/accounts")
def accounts_list():
    return render_template("accounts.html", rows=L.balances(db()))


@app.route("/accounts/new", methods=["POST"])
def account_new():
    f = request.form
    try:
        db().execute("INSERT INTO accounts(code,name,type,is_bank) VALUES(?,?,?,?)",
                     (f["code"].strip(), f["name"].strip(), f["type"], 1 if f.get("is_bank") else 0))
        db().commit()
    except Exception as e:  # duplicate code etc.
        db().rollback()
        flash(f"Could not add account: {e}", "error")
    return redirect(url_for("accounts_list"))


@app.route("/accounts/<int:aid>")
def account_ledger(aid):
    d = db()
    a = d.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
    if not a:
        return "Account not found", 404
    rows = d.execute("SELECT e.id eid,e.date,e.memo,e.ref,l.debit,l.credit FROM journal_lines l JOIN journal_entries e "
                     "ON e.id=l.entry_id WHERE l.account_id=? ORDER BY e.date,e.id", (aid,)).fetchall()
    run, out = 0, []
    for r in rows:
        run += (r["debit"] - r["credit"]) if a["type"] in ("asset", "expense") else (r["credit"] - r["debit"])
        out.append((r, run))
    return render_template("ledger.html", a=a, rows=out, balance=run)


# ---------- contacts ----------
@app.route("/contacts/<kind>")
def contacts(kind):
    if kind not in ("customer", "vendor"):
        return "Not found", 404
    rows = db().execute("""SELECT c.*, COALESCE(SUM(CASE WHEN d.status='open' THEN d.total-d.paid END),0) owed
        FROM contacts c LEFT JOIN docs d ON d.contact_id=c.id WHERE c.kind=? GROUP BY c.id ORDER BY c.name""",
                        (kind,)).fetchall()
    return render_template("contacts.html", kind=kind, rows=rows)


@app.route("/contacts/<kind>/new", methods=["POST"])
def contact_new(kind):
    f = request.form
    if not f.get("name", "").strip():
        flash("Name is required", "error")
    else:
        db().execute("INSERT INTO contacts(name,kind,email,phone,address,pin) VALUES(?,?,?,?,?,?)",
                     (f["name"].strip(), kind, f.get("email"), f.get("phone"), f.get("address"), f.get("pin")))
        db().commit()
    return redirect(url_for("contacts", kind=kind))


# ---------- invoices & bills ----------
KINDS = {"invoices": "invoice", "bills": "bill"}


@app.route("/<any(invoices,bills):section>")
def doc_list(section):
    kind = KINDS[section]
    rows = db().execute("SELECT d.*,c.name cname FROM docs d JOIN contacts c ON c.id=d.contact_id WHERE d.kind=? "
                        "ORDER BY d.date DESC,d.id DESC", (kind,)).fetchall()
    return render_template("docs.html", section=section, kind=kind, rows=rows)


@app.route("/<any(invoices,bills):section>/new", methods=["GET", "POST"])
def doc_new(section):
    kind = KINDS[section]
    ckind = "customer" if kind == "invoice" else "vendor"
    if request.method == "POST":
        f = request.form
        items = [dict(description=a, qty=b, unit_price=c, account_id=e) for a, b, c, e in
                 zip(f.getlist("description"), f.getlist("qty"), f.getlist("unit_price"), f.getlist("account_id"))]
        when = f.get("date") or date.today().isoformat()
        due = f.get("due_date") or (date.fromisoformat(when) + timedelta(days=30)).isoformat()
        rate = L.dec(f.get("vat_rate"), "0") if f.get("apply_vat") else L.dec("0")
        did = guarded(lambda: L.create_doc(db(), kind, int(f.get("contact_id") or 0), when, due, items, rate,
                                           f.get("notes", ""), f.get("number") or None))
        if did:
            return redirect(url_for("doc_view", section=section, did=did))
    return render_template("doc_form.html", section=section, kind=kind,
                           contacts=db().execute("SELECT * FROM contacts WHERE kind=? ORDER BY name", (ckind,)).fetchall(),
                           accts=accounts(["income"] if kind == "invoice" else ["expense", "asset"]),
                           number=L.next_number(db(), kind), vat=L.DEFAULT_VAT, f=request.form)


@app.route("/<any(invoices,bills):section>/<int:did>")
def doc_view(section, did):
    d = db()
    doc = d.execute("SELECT d.*,c.name cname,c.email,c.phone,c.address,c.pin FROM docs d JOIN contacts c "
                    "ON c.id=d.contact_id WHERE d.id=? AND d.kind=?", (did, KINDS[section])).fetchone()
    if not doc:
        return "Not found", 404
    lines = d.execute("SELECT l.*,a.name aname FROM doc_lines l JOIN accounts a ON a.id=l.account_id WHERE doc_id=?",
                      (did,)).fetchall()
    pays = d.execute("SELECT p.*,a.name aname FROM payments p JOIN accounts a ON a.id=p.account_id WHERE doc_id=? "
                     "ORDER BY p.date", (did,)).fetchall()
    return render_template("doc_view.html", section=section, doc=doc, lines=lines, pays=pays, banks=accounts(bank=True))


@app.route("/<any(invoices,bills):section>/<int:did>/pay", methods=["POST"])
def doc_pay(section, did):
    f = request.form
    if not _is_kind(did, section):
        return "Not found", 404
    guarded(lambda: L.record_payment(db(), did, f.get("date") or date.today().isoformat(), L.cents(f.get("amount")),
                                     int(f["account_id"]), f.get("method", "")))
    return redirect(url_for("doc_view", section=section, did=did))


def _is_kind(did, section):
    return db().execute("SELECT 1 FROM docs WHERE id=? AND kind=?", (did, KINDS[section])).fetchone() is not None


@app.route("/<any(invoices,bills):section>/<int:did>/void", methods=["POST"])
def doc_void(section, did):
    if not _is_kind(did, section):
        return "Not found", 404
    guarded(lambda: L.void_doc(db(), did, date.today().isoformat()))
    return redirect(url_for("doc_view", section=section, did=did))


# ---------- expenses & journal ----------
@app.route("/expenses/new", methods=["GET", "POST"])
def expense_new():
    if request.method == "POST":
        f = request.form
        ok = guarded(lambda: L.record_expense(db(), f.get("date") or date.today().isoformat(), int(f["expense_id"]),
                                              int(f["bank_id"]), L.cents(f.get("amount")), bool(f.get("vat")),
                                              f.get("memo", "")))
        if ok:
            flash("Expense recorded", "ok")
            return redirect(url_for("journal"))
    return render_template("expense_form.html", expenses=accounts(["expense"]), banks=accounts(bank=True))


@app.route("/journal")
def journal():
    d = db()
    entries = d.execute("SELECT e.*, (SELECT SUM(debit) FROM journal_lines WHERE entry_id=e.id) amt FROM journal_entries e "
                        "ORDER BY e.date DESC,e.id DESC LIMIT 200").fetchall()
    return render_template("journal.html", entries=entries)


@app.route("/journal/new", methods=["GET", "POST"])
def journal_new():
    if request.method == "POST":
        f = request.form
        lines = [(int(a), L.cents(dr), L.cents(cr)) for a, dr, cr in
                 zip(f.getlist("account_id"), f.getlist("debit"), f.getlist("credit")) if a]
        ok = guarded(lambda: L.post_entry(db(), f.get("date") or date.today().isoformat(), f.get("memo", ""), lines,
                                          source="manual"))
        if ok:
            return redirect(url_for("journal"))
    return render_template("journal_form.html", accts=accounts())


@app.route("/journal/<int:eid>")
def journal_view(eid):
    d = db()
    e = d.execute("SELECT * FROM journal_entries WHERE id=?", (eid,)).fetchone()
    if not e:
        return "Not found", 404
    lines = d.execute("SELECT l.*,a.code,a.name FROM journal_lines l JOIN accounts a ON a.id=l.account_id "
                      "WHERE entry_id=?", (eid,)).fetchall()
    return render_template("journal_view.html", e=e, lines=lines)


# ---------- reports ----------
@app.route("/reports")
def reports():
    return render_template("reports.html")


@app.route("/reports/trial-balance")
def r_tb():
    end = request.args.get("end") or date.today().isoformat()
    rows, td, tc = L.trial_balance(db(), end)
    return render_template("r_tb.html", rows=rows, td=td, tc=tc, end=end)


@app.route("/reports/profit-loss")
def r_pl():
    start, end = period()
    inc, exp, ti, te, net = L.profit_loss(db(), start, end)
    return render_template("r_pl.html", inc=inc, exp=exp, ti=ti, te=te, net=net, start=start, end=end)


@app.route("/reports/balance-sheet")
def r_bs():
    end = request.args.get("end") or date.today().isoformat()
    sect, net, ta, tl, te = L.balance_sheet(db(), end)
    return render_template("r_bs.html", sect=sect, net=net, ta=ta, tl=tl, te=te, end=end)


@app.route("/reports/aging/<any(invoice,bill):kind>")
def r_aging(kind):
    buckets, rows, totals, grand = L.aging(db(), kind)
    return render_template("r_aging.html", kind=kind, buckets=buckets, rows=rows, totals=totals, grand=grand)


@app.route("/reports/vat")
def r_vat():
    start, end = period()
    b = {r["code"]: r for r in L.balances(db(), start, end)}
    out, inp = b[L.VAT_OUT]["balance"], b[L.VAT_IN]["balance"]
    return render_template("r_vat.html", out=out, inp=inp, start=start, end=end)


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1", host="127.0.0.1", port=int(os.environ.get("PORT", 5000)))
