# Books — a QuickBooks-style accounting app

Double-entry bookkeeping web app (Python, Flask, SQLite). Amounts are stored as integer cents.

## Run
```
pip install -r requirements.txt
python app.py          # http://127.0.0.1:5000
```
The database (`books.db`) is created on first run with a Kenya-flavoured chart of accounts
(M-Pesa, VAT 16%, PAYE). Set `BOOKS_DB` to use another file, `PORT` to change the port.

## Features
- Dashboard: income / expenses / net, receivables, payables, cash balances, overdue invoices, 6-month chart
- Customers and vendors (with KRA PIN)
- Invoices and bills: multi-line, VAT, payments (partial or full, M-Pesa/bank/cash), void with reversing entry
- Direct expenses (optionally extracting recoverable input VAT)
- Chart of accounts, per-account ledger with running balance
- Manual journal entries (opening balances, owner capital, depreciation, corrections), validated to balance
- Reports: Profit & Loss, Balance Sheet, Trial Balance, A/R and A/P aging, VAT summary; printable pages

## Getting started
1. Post an opening balance: Journal entries → Manual entry (Dr Bank, Cr Owner's Equity).
2. Add customers, then create invoices; record payments from the invoice page.
3. Check Reports → Trial Balance: it must always show "Books are in balance".

## Not included (ideas for next steps)
User login/roles, bank statement import and reconciliation, inventory, payroll, recurring invoices,
email sending, multi-currency, KRA eTIMS integration, Postgres backend, CSV/PDF export.
There is no authentication: run it locally or put it behind a login/reverse proxy before exposing it.
