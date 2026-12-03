# Home Budget

A small self-hosted app for tracking a couple's pooled income, spending and savings. You import bank and card CSVs each week, the app categorises them with rules, and you close a period on whatever date you choose (e.g. the day before payday) to see what you saved.

FastAPI + SQLite + server-rendered HTML. One container, no JavaScript build, no third party sees your data.

## How it works

- **Accounts**: Lloyds current, Amex, Barclaycard, plus a "Cash / manual" account, all set up on first run. Add one account per real account (e.g. "Lloyds (wife)").
- **Bank sync** (recommended): connect your banks once through an open banking provider, then press **Sync now** whenever you want new transactions. See [Bank sync](#bank-sync).
- **Import**: or upload a CSV and pick the account. The preview shows each row, its category and any duplicates. Nothing is saved until you confirm.
  - Columns are found by their header names, not by a fixed layout, so the app copes with Lloyds (Debit/Credit columns), Amex (one Amount column) and most other formats. If the bank puts extra lines above the header row, it skips them.
  - Duplicates: each row gets a fingerprint from its date, amount and description, so files with overlapping dates are safe. Two identical rows *in the same file* (two £8.20 Ubers on one day) are both kept.
  - Sign: amounts are stored as negative for money out. Amex shows purchases as positive, so its account has **flip sign** turned on. If a card export comes in with the signs the wrong way round, the preview warns you and one click fixes it for good.
- **Rules**: "description contains X → category". Longer patterns beat shorter ones (`UBER EATS` beats `UBER`). If you set a category by hand, it is locked and rules never overwrite it. Use **Make rule** (the ⋯ menu on a transaction) to create a rule from a real description.
- **Transfers**: card bill payments ("AMERICAN EXP…" from Lloyds, "PAYMENT RECEIVED" on the card) go into a *transfer* category and are left out of income and spending, so nothing is counted twice. The report warns you if the two sides don't cancel out, which usually means one statement hasn't been imported yet.
- **Periods**: the **Now** page shows the open period, which runs from the day after the last closed period until today. Click **Close period** with an end date to freeze it, and the next period starts the day after. Each period report compares every category against the previous period.
- **Uncategorised**: money coming into a current account counts as income and anything else counts as spending, but these rows are highlighted so you can sort them.

## Run it at home with Tailscale

On the always-on machine (a home PC, Mac mini, Raspberry Pi 4/5 or NAS with Docker):

```bash
git init homebudget && cd homebudget   # or unzip this folder
docker compose up -d --build
```

The compose file only listens on `127.0.0.1:8000`. To make it reachable from both phones, privately and over HTTPS:

```bash
# install Tailscale on this machine and log in, then:
sudo tailscale serve --bg 8000
tailscale serve status        # shows https://<machine>.<tailnet>.ts.net
```

Install Tailscale on both phones. Your wife can join your tailnet, or you can [share just this machine](https://tailscale.com/kb/1084/sharing) with her Tailscale account. Open the URL, and the first visit asks you to create the first login. Add her login under **Settings → Logins**.

> A laptop works too, but the app is only reachable while the laptop is awake.

## Weekly routine (≈2 minutes)

1. **Sync → Sync now.** (Or, without bank sync: download a CSV per account covering the last ~10 days and **Import** each one. Overlaps are skipped.)
2. You land on the uncategorised rows. Set their categories, and click **Make rule** for anything that will come up again.
3. At month end (or payday), go to **Now → Close period**.

## Bank sync

The app reads transactions over **SimpleFIN**, a small read-only protocol. UK open banking providers expose it, so you choose (and can switch) providers without code changes:

| Provider | UK coverage | Cost (check their site) |
|---|---|---|
| [Synci](https://synci.io) | Lists Lloyds Personal, American Express and Barclaycard UK | From ~€2/month, 14-day trial |
| [Lunch Flow](https://lunchflow.app) | UK & EU banks; check your banks in their picker | From £5/month for 4 connections |

You log in to each bank on the bank's own page/app — the provider never sees your password, and access is read-only. UK consent usually lasts ~90 days; the provider will ask you to reconfirm, and any provider warning shows on the Sync page.

**Setup**

1. Sign up with the provider and connect each bank: Lloyds (both of yours, if you have two), Amex, Barclaycard.
   On Lunch Flow, set each connection's description field (e.g. *Remittance Information Unstructured*) or descriptions come through blank.
2. In the provider, create a **SimpleFIN** destination and copy its **setup token**.
3. In Home Budget: **Sync → Connect a provider**, paste the token. Tokens are single-use: if you see "already used" and it wasn't you, revoke it at the provider.
4. For each bank account, pick the local account it feeds and a **From** date (defaults to the day after your newest existing transaction, so CSV history isn't duplicated). **Save**.
5. On the **check** page, purchases should be negative. If a card shows them positive, press **Flip signs** (saved per account).
6. **Sync now.** Pending transactions are skipped until they post; card transactions are dated by purchase date when the provider sends it.

Each sync re-reads the last 10 days (late-posting card transactions), skips anything already imported by the provider's transaction ID, and appears under **Import → Recent imports**, so it can be undone.

Want it hands-off after all? `docker compose exec -T app python -m app.cli sync` from cron does the same thing.

**Security notes**: the provider's access URL (with its credentials) is stored in `data/budget.db`, next to the transactions it unlocks, and is never shown in the UI. Removing a provider in the app doesn't revoke it — revoke it at the provider too.

### If you stick with CSV

Bank exports are on the **desktop websites**, not the apps:
- **Lloyds**: account → *Statement options* → *Export transactions* (CSV), last 12 months.
- **Amex**: *Statements & Activity* → custom date range → *Download* → CSV.
- **Barclaycard**: moved into Barclays Online Banking in August 2026. At least one user has reported its CSV rounding amounts down to whole pounds, so check it or prefer bank sync for this card.

## First-time setup tips

- Add income rules for the exact descriptions in your statements, e.g. your employer's payroll name → **Salary** and the university's payment reference → **Stipend**. Set *Direction: Money in*.
- Add a **transfer**-kind category for money moved into savings or an ISA (e.g. "Savings transfer"). That way saving isn't counted as spending, and the "Saved" figure stays income minus spending.
- Transfers between your two current accounts: add a rule matching your own names → *Transfer / card payment*.

## Migrating your Excel history

Save the sheet as CSV with columns `Date, Expense Type, Amount` (a `Description` column is optional). Make spending **negative** and income positive. On import, tick **Use the file's Category column**. Any category names it doesn't recognise are created automatically. Then add **Periods → Add a past period** for each month.

## Backups

All data lives in `./data/budget.db` (SQLite). Back it up nightly:

```bash
# crontab -e
15 3 * * * cd /path/to/homebudget && docker compose exec -T app python -m app.cli backup /data/backup-$(date +\%u).db
```

That keeps seven rolling copies inside `./data`. Copy them off the machine too (cloud drive, USB). **Settings → Download everything as CSV** gives you a portable export.

CLI (inside the container: `docker compose exec app …`):

```bash
python -m app.cli adduser <name>
python -m app.cli passwd <name>
python -m app.cli backup /data/backup.db
```

## Develop

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest httpx
pytest -q
DATA_DIR=./data uvicorn app.main:app --reload
```

Code map: `parsers.py` (CSV → rows), `simplefin.py` (SimpleFIN client → rows), `sync.py` (account links, sync runs), `ingest.py` (single write path + dedupe), `rules.py` (categorisation), `reports.py` (period maths), `main.py` (routes), `templates/`.

## Possible next steps

- **Budgets per category**, with an over/under indicator on the period report.
- **Split transactions** (e.g. one Tesco shop that's part groceries, part household).
