# Home Budget

A small self-hosted app for tracking a couple's pooled income, spending and savings. You import bank and card CSVs each week, the app categorises them with rules, and you close a period on whatever date you choose (e.g. the day before payday) to see what you saved.

FastAPI + SQLite + server-rendered HTML. One container, no JavaScript build, no third party sees your data.

## How it works

- **Accounts**: Lloyds current, Amex, Barclaycard, plus a "Cash / manual" account, all set up on first run. Add one account per real account (e.g. "Lloyds (wife)").
- **Import**: upload a CSV and pick the account. The preview shows each row, its category and any duplicates. Nothing is saved until you confirm.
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

## Weekly routine (≈5 minutes)

1. Download a CSV from Lloyds, Amex and Barclaycard covering the last ~10 days. The overlap with last week is skipped automatically.
2. **Import** each file, check the preview, then confirm.
3. You land on the uncategorised rows. Set their categories, and click **Make rule** for anything that will come up again.
4. At month end (or payday), go to **Now → Close period**.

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

Code map: `parsers.py` (CSV → rows), `rules.py` (categorisation), `reports.py` (period maths), `main.py` (routes), `templates/`.

## Possible next steps

- **Open banking sync**: add a provider module that outputs the same `Row` objects the CSV parser does, and the rest of the app works unchanged.
- **Budgets per category**, with an over/under indicator on the period report.
- **Split transactions** (e.g. one Tesco shop that's part groceries, part household).
