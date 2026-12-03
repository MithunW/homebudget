import os
import re
import tempfile
from pathlib import Path

import pytest

FIX = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def client():
    tmp = tempfile.mkdtemp()
    os.environ["DATA_DIR"] = tmp
    import importlib
    from app import db
    db.DATA_DIR = Path(tmp)
    from app import main
    importlib.reload(main)
    from fastapi.testclient import TestClient
    return TestClient(main.app)


# ------------------------------------------------------------- parsers

def test_lloyds_debit_credit():
    from app.parsers import parse_csv
    r = parse_csv((FIX / "lloyds.csv").read_text())
    assert r.columns["debit"] == "Debit Amount" and r.columns["description"] == "Transaction Description"
    amounts = [x.amount for x in r.rows]
    assert amounts == [-4218, -51240, -820, -820, 165000, 320000, -2345]
    # identical same-day Uber fares must both survive with distinct fingerprints
    assert len({x.fingerprint for x in r.rows}) == len(r.rows)


def test_amex_flip_and_ignores_amex_category_by_default():
    from app.parsers import parse_csv
    r = parse_csv((FIX / "amex.csv").read_text(), flip_sign=True)
    assert [x.amount for x in r.rows] == [-6130, -1099, 51240, 1500]
    assert all(x.category is None for x in r.rows)
    assert r.rows[0].description == "SAINSBURYS S/MKTS SOMETOWN"


def test_preamble_and_money_columns():
    from app.parsers import parse_csv
    r = parse_csv((FIX / "generic_moneyinout.csv").read_text())
    assert [x.amount for x in r.rows] == [-102450, 500]


def test_spreadsheet_migration_category_column():
    from app.parsers import parse_csv
    text = "Date,Expense Type,Amount\n01/10/2026,Grocery shopping,-55.20\n01/10/2026,Salary,3000\n"
    r = parse_csv(text, use_category_column=True)
    assert [(x.category, x.amount, x.description) for x in r.rows] == [
        ("Grocery shopping", -5520, "Grocery shopping"), ("Salary", 300000, "Salary")]


def test_fingerprint_stable_across_overlapping_files():
    from app.parsers import parse_csv
    full = (FIX / "lloyds.csv").read_text().splitlines()
    a = parse_csv("\n".join(full[:5]))
    b = parse_csv("\n".join([full[0]] + full[3:]))
    assert {x.fingerprint for x in a.rows} & {x.fingerprint for x in b.rows}


def test_amount_parsing():
    from app.parsers import parse_amount
    assert parse_amount("£1,234.56") == 123456
    assert parse_amount("(12.00)") == -1200
    assert parse_amount("-0.5") == -50
    assert parse_amount("") is None


def test_suggest_pattern():
    from app.rules import suggest_pattern
    assert suggest_pattern("TESCO STORES 3297 SOMETOWN GB") == "TESCO STORES"
    assert suggest_pattern("UBER *TRIP") == "UBER *TRIP"


# ------------------------------------------------------------- end to end

def _upload(client, account_id, path):
    r = client.post("/import", data={"account_id": account_id},
                    files={"file": (path.name, path.read_bytes(), "text/csv")}, follow_redirects=False)
    assert r.status_code == 303
    return r.headers["location"].rsplit("/", 1)[1]


def test_full_flow(client):
    # first run -> setup
    r = client.get("/", follow_redirects=False)
    assert r.headers["location"] == "/setup"
    client.post("/setup", data={"username": "alice", "password": "correct-horse"})
    r = client.get("/")
    assert r.status_code == 200 and "Current period" in r.text

    # second login
    client.post("/users", data={"username": "partner", "password": "another-pass"})

    from app import db
    with db.session() as conn:
        acc = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM accounts")}
        cat = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM categories")}

    # Lloyds import with preview
    tok = _upload(client, acc["Lloyds current"], FIX / "lloyds.csv")
    prev = client.get(f"/import/{tok}")
    assert "7</b> new" in prev.text and "Flip signs (recommended)" not in prev.text
    client.post(f"/import/{tok}/confirm")

    # re-importing the same file adds nothing
    tok = _upload(client, acc["Lloyds current"], FIX / "lloyds.csv")
    assert "0</b> new" in client.get(f"/import/{tok}").text
    client.post(f"/import/{tok}/cancel")

    # Amex: un-flip to provoke the warning, then flip back
    client.post(f"/accounts/{acc['Amex']}", data={"name": "Amex", "kind": "credit"})
    tok = _upload(client, acc["Amex"], FIX / "amex.csv")
    assert "Flip signs (recommended)" not in client.get(f"/import/{tok}").text  # 2 of 4 positive -> not majority
    client.post(f"/import/{tok}/flip")
    client.post(f"/import/{tok}/confirm")

    with db.session() as conn:
        rows = {r["description"]: (r["amount"], r["category_id"]) for r in conn.execute("SELECT * FROM transactions")}
    assert rows["TESCO STORES 3297"] == (-4218, cat["Groceries"])
    assert rows["UBER EATS"][1] == cat["Eating out"]          # longer pattern beats UBER
    assert rows["UBER *TRIP"][1] == cat["Travel"]
    assert rows["AMERICAN EXP 3773"][1] == cat["Transfer / card payment"]
    assert rows["PAYMENT RECEIVED - THANK YOU"] == (51240, cat["Transfer / card payment"])
    assert rows["NETFLIX.COM"][1] == cat["Subscriptions"]

    # income rules
    client.post("/rules", data={"pattern": "ACME LTD", "category_id": cat["Salary"], "direction": "in"})
    client.post("/rules", data={"pattern": "EXAMPLE UNIV", "category_id": cat["Stipend"], "direction": "in"})

    # report for the period
    from app import reports
    with db.session() as conn:
        rep = reports.build_report(conn, "2026-11-01", "2026-11-30")
    assert rep["income_total"] == 485000
    # spend: tesco 42.18 + uber 16.40 + uber eats 23.45 + sainsburys 61.30 + netflix 10.99 - amazon refund 15.00
    assert rep["expense_total"] == 4218 + 1640 + 2345 + 6130 + 1099 - 1500
    assert rep["transfer_net"] == 0
    assert rep["savings"] == 485000 - rep["expense_total"]
    assert rep["uncategorised"] == 1  # the Amazon refund (rule is money-out only)

    # hand-set category is locked against re-apply
    with db.session() as conn:
        tid = conn.execute("SELECT id FROM transactions WHERE description = 'TESCO STORES 3297'").fetchone()[0]
    client.post(f"/transactions/{tid}/category", data={"category_id": cat["Shopping"], "next": "/transactions"})
    client.post("/rules/reapply")
    with db.session() as conn:
        assert conn.execute("SELECT category_id FROM transactions WHERE id = ?", (tid,)).fetchone()[0] == cat["Shopping"]

    # close period, dashboard rolls forward (seed an earlier period so the test doesn't depend on today's date)
    client.post("/periods", data={"start_date": "2026-10-01", "end_date": "2026-10-31", "name": "October"})
    client.post("/periods/close", data={"end_date": "2026-11-27"})
    with db.session() as conn:
        assert reports.open_period_start(conn) == "2026-11-28"
    page = client.get("/periods").text
    assert "Nov 2026" in page and "£4,850.00" in page

    # all pages render
    for url in ["/", "/transactions", "/transactions?category=none", "/import", "/rules", "/settings",
                "/transactions/new", "/report?start=2026-11-01&end=2026-11-30", "/export.csv"]:
        assert client.get(url).status_code == 200, url
    with db.session() as conn:
        pid = conn.execute("SELECT id FROM periods ORDER BY end_date DESC").fetchone()[0]
    assert "Spending by category" in client.get(f"/periods/{pid}").text

    # manual add
    client.post("/transactions/new", data={"tx_date": "2026-11-28", "description": "Market cash", "amount": "12.50",
                                           "direction": "out", "account_id": acc["Cash / manual"]})
    assert "Market cash" in client.get("/transactions").text

    # undo import
    with db.session() as conn:
        iid = conn.execute("SELECT id FROM imports WHERE account_id = ?", (acc["Amex"],)).fetchone()[0]
    client.post(f"/imports/{iid}/undo")
    with db.session() as conn:
        assert conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id = ?", (acc["Amex"],)).fetchone()[0] == 0

    # logout -> gated; login works
    client.post("/logout")
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert "Wrong" in client.post("/login", data={"username": "partner", "password": "nope-nope"}).text
    client.post("/login", data={"username": "partner", "password": "another-pass"})
    assert client.get("/").status_code == 200
