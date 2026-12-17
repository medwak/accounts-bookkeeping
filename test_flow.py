import os, tempfile, re
os.environ["BOOKS_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
import app as A, ledger as L
c = A.app.test_client()
def ok(r, label):
    assert r.status_code in (200, 302), (label, r.status_code, r.data[:400]); return r
for p in ["/", "/accounts", "/invoices", "/bills", "/journal", "/reports", "/reports/trial-balance", "/reports/profit-loss",
          "/reports/balance-sheet", "/reports/aging/invoice", "/reports/aging/bill", "/reports/vat", "/contacts/customer",
          "/contacts/vendor", "/invoices/new", "/bills/new", "/expenses/new", "/journal/new"]:
    ok(c.get(p), p)
with A.app.app_context():
    d = A.db(); ids = {r["code"]: r["id"] for r in d.execute("SELECT id,code FROM accounts")}
# opening capital 1,000,000 into bank
ok(c.post("/journal/new", data={"date":"2026-01-01","memo":"Capital","account_id":[ids["1010"],ids["3000"]],"debit":["1000000",""],"credit":["","1000000"]}),"je")
# unbalanced entry must be rejected
r = c.post("/journal/new", data={"memo":"bad","account_id":[ids["1010"],ids["3000"]],"debit":["100",""],"credit":["","90"]})
assert b"not balanced" in r.data
c.post("/contacts/customer/new", data={"name":"Acme Ltd"}); c.post("/contacts/vendor/new", data={"name":"Landlord"})
r = c.post("/invoices/new", data={"contact_id":1,"date":"2026-11-01","apply_vat":"on","vat_rate":"16","description":["Consulting","Setup"],
    "qty":["10","1"],"unit_price":["5000","2500.50"],"account_id":[ids["4100"],ids["4000"]]})
assert r.status_code==302, r.data[:500]
# 52,500.50 subtotal, VAT 8,400.08, total 60,900.58
inv = A.L.connect(A.app.config["DB_PATH"]).execute("SELECT * FROM docs").fetchone()
assert (inv["subtotal"], inv["tax"], inv["total"]) == (5250050, 840008, 6090058), dict(inv)
ok(c.post("/invoices/1/pay", data={"date":"2026-11-10","amount":"20000","account_id":ids["1020"],"method":"MPESA"}),"pay")
r = c.post("/invoices/1/pay", data={"amount":"999999999","account_id":ids["1020"]}, follow_redirects=True); assert b"Payment must be" in r.data
c.post("/bills/new", data={"contact_id":2,"date":"2026-11-02","apply_vat":"on","vat_rate":"16","description":"Rent","qty":"1","unit_price":"30000","account_id":ids["6000"]})
assert c.post("/bills/1/pay", data={"amount":"1","account_id":ids["1010"]}).status_code==404
ok(c.post("/bills/2/pay", data={"amount":"34800","account_id":ids["1010"]}),"billpay")
ok(c.post("/expenses/new", data={"date":"2026-11-15","expense_id":ids["6200"],"bank_id":ids["1000"],"amount":"1160","vat":"on","memo":"Power"}),"exp")
# void an unpaid invoice
c.post("/invoices/new", data={"contact_id":1,"description":"x","qty":"1","unit_price":"100","account_id":ids["4000"]})
r = c.post("/invoices/3/void", follow_redirects=True); print(re.findall(rb'flash [a-z]+">[^<]*|pill [a-z]+', r.data)); assert b"pill void" in r.data
r = c.post("/invoices/1/void", follow_redirects=True); assert b"Cannot void" in r.data
d = A.L.connect(A.app.config["DB_PATH"])
rows, td, tc = L.trial_balance(d); assert td == tc and td > 0, (td, tc)
sect, net, ta, tl, te = L.balance_sheet(d, "2026-12-31"); assert ta == tl + te, (ta, tl, te)
b = {r["code"]: r["balance"] for r in L.balances(d)}
assert b["1100"] == 6090058 - 2000000 and b["2000"] == 0 and b["2100"] == 840008 and b["1300"] == 496000, b
print("trial balance", td/100, "net", net/100, "AR", b["1100"]/100, "VAT payable", b["2100"]/100)
for p in ["/", "/invoices/1", "/bills/2", "/reports/profit-loss", "/reports/balance-sheet", "/reports/aging/invoice", "/reports/vat", "/accounts/1"]:
    ok(c.get(p), p)
print("ALL OK")
