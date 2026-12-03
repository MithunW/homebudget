"""Bank sync against an in-process fake SimpleFIN server."""
import base64
import importlib
import json
import os
import tempfile
import threading
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

TODAY = date.today()
USER, PASSWORD = "user", "pa@ss"  # '@' must survive URL-encoding in the access URL


def ts(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, 12).timestamp())


class FakeSimpleFIN:
    def __init__(self):
        self.unused_tokens = {"tok1", "tok2"}
        self.mode = "ok"          # ok | 402 | 403
        self.errlist = []
        self.requests = []
        self.accounts = [
            {"id": "acc-lloyds", "name": "Classic Account", "conn_id": "c1", "currency": "GBP",
             "balance": "2310.55", "balance-date": ts(TODAY), "transactions": [
                {"id": "l1", "posted": ts(TODAY - timedelta(5)), "amount": "-42.18", "description": "TESCO STORES 3297"},
                {"id": "l2", "posted": ts(TODAY - timedelta(4)), "amount": "3200.00", "description": "ACME LTD SALARY"},
                {"id": "l3", "posted": 0, "pending": True, "amount": "-9.99", "description": "SPOTIFY"},
                {"id": "l4", "posted": ts(TODAY - timedelta(40)), "amount": "-100.00", "description": "OLD THING"},
            ]},
            # Card that reports purchases as positive, to exercise the sign check.
            {"id": "acc-amex", "name": "BA Amex", "conn_id": "c2", "currency": "GBP",
             "balance": "-512.40", "balance-date": ts(TODAY), "transactions": [
                {"id": "a1", "posted": ts(TODAY - timedelta(3)), "transacted_at": ts(TODAY - timedelta(4)),
                 "amount": "61.30", "description": "SAINSBURYS S/MKTS"},
                {"id": "a2", "posted": ts(TODAY - timedelta(2)), "amount": "-512.40", "description": "PAYMENT RECEIVED - THANK YOU"},
                {"id": "a3", "posted": ts(TODAY - timedelta(1)), "amount": "10.99", "description": "NETFLIX.COM"},
            ]},
        ]

    def handler(fake):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body, ctype="application/json"):
                data = body.encode() if isinstance(body, str) else body
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                tok = self.path.rsplit("/", 1)[-1]
                if self.path.startswith("/simplefin/claim/") and tok in fake.unused_tokens:
                    fake.unused_tokens.discard(tok)
                    port = self.server.server_address[1]
                    return self._send(200, f"http://{USER}:pa%40ss@127.0.0.1:{port}/simplefin", "text/plain")
                self._send(403, "Forbidden", "text/plain")

            def do_GET(self):
                u = urlsplit(self.path)
                fake.requests.append(self.path)
                expected = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
                if u.path != "/simplefin/accounts" or self.headers.get("Authorization") != expected or fake.mode == "403":
                    return self._send(403, "{}")
                if fake.mode == "402":
                    return self._send(402, "{}")
                q = parse_qs(u.query)
                start = int(q.get("start-date", ["0"])[0])
                end = int(q.get("end-date", [str(10**12)])[0])
                wanted = set(q.get("account", []))
                out = []
                for a in fake.accounts:
                    if wanted and a["id"] not in wanted:
                        continue
                    a2 = {k: v for k, v in a.items() if k != "transactions"}
                    if "1" not in q.get("balances-only", []):
                        a2["transactions"] = [t for t in a["transactions"]
                                              if t.get("pending") or start <= t["posted"] < end]
                    out.append(a2)
                body = {"errlist": fake.errlist, "accounts": out,
                        "connections": [{"conn_id": "c1", "name": "Lloyds Personal", "org_id": "lloyds", "sfin_url": "x"},
                                        {"conn_id": "c2", "name": "American Express", "org_id": "amex", "sfin_url": "x"}]}
                self._send(200, json.dumps(body))
        return H


@pytest.fixture(scope="module")
def env():
    fake = FakeSimpleFIN()
    server = ThreadingHTTPServer(("127.0.0.1", 0), fake.handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    tmp = tempfile.mkdtemp()
    os.environ["DATA_DIR"] = tmp
    from app import db
    db.DATA_DIR = Path(tmp)
    from app import main
    importlib.reload(main)
    from fastapi.testclient import TestClient
    client = TestClient(main.app)
    client.post("/setup", data={"username": "alice", "password": "correct-horse"})

    def token(t):
        return base64.b64encode(f"http://127.0.0.1:{port}/simplefin/claim/{t}".encode()).decode()

    yield fake, client, token
    server.shutdown()


def q(sql, *args):
    from app import db
    with db.session() as conn:
        return conn.execute(sql, args).fetchall()


def test_rejects_garbage_and_plain_http():
    from app import simplefin
    with pytest.raises(simplefin.SimpleFINError):
        simplefin.decode_setup_token("not a token!!")
    with pytest.raises(simplefin.SimpleFINError):
        simplefin._check_url("http://example.com/simplefin")


def test_end_to_end(env):
    fake, client, token = env

    # bad token -> friendly error, nothing stored
    assert "look like a SimpleFIN setup token" in client.post("/sync/sources", data={"setup_token": "nope"}).text
    assert q("SELECT COUNT(*) FROM sync_sources")[0][0] == 0

    # good token -> source + both remote accounts listed with balances
    page = client.post("/sync/sources", data={"name": "Fake", "setup_token": token("tok1")}).text
    assert "Classic Account" in page and "BA Amex" in page and "Lloyds Personal" in page
    assert "pa%40ss" not in page and "pa@ss" not in page        # credentials never rendered
    links = {r["remote_id"]: r for r in q("SELECT * FROM sync_links")}
    assert links["acc-lloyds"]["balance"] == 231055 and links["acc-amex"]["balance"] == -51240

    # a token can only be claimed once
    page = client.post("/sync/sources", data={"setup_token": token("tok1")}).text
    assert "already used" in page

    acc = {r["name"]: r["id"] for r in q("SELECT id, name FROM accounts")}
    cat = {r["name"]: r["id"] for r in q("SELECT id, name FROM categories")}
    since = (TODAY - timedelta(30)).isoformat()

    # link Lloyds; preview excludes pending
    page = client.post(f"/sync/links/{links['acc-lloyds']['id']}",
                       data={"account_id": acc["Lloyds current"], "sync_from": since}).text
    assert "TESCO STORES 3297" in page and "SPOTIFY" not in page

    # link Amex: positive purchases trigger the sign warning; flipping clears it
    page = client.post(f"/sync/links/{links['acc-amex']['id']}",
                       data={"account_id": acc["Amex"], "sync_from": since}).text
    assert "Flip signs (recommended)" in page
    page = client.post(f"/sync/links/{links['acc-amex']['id']}/flip").text
    assert "Flip signs (recommended)" not in page and "-£61.30" in page

    # first sync: 2 Lloyds (pending + pre-cutoff skipped) + 3 Amex
    page = client.post("/sync/run").text
    assert "Synced 5 new transactions" in page
    rows = {r["description"]: r for r in q("SELECT * FROM transactions")}
    assert set(rows) == {"TESCO STORES 3297", "ACME LTD SALARY", "SAINSBURYS S/MKTS", "PAYMENT RECEIVED - THANK YOU", "NETFLIX.COM"}
    assert rows["SAINSBURYS S/MKTS"]["amount"] == -6130
    assert rows["SAINSBURYS S/MKTS"]["date"] == (TODAY - timedelta(4)).isoformat()   # purchase date, not posting date
    assert rows["PAYMENT RECEIVED - THANK YOU"]["amount"] == 51240
    assert rows["SAINSBURYS S/MKTS"]["category_id"] == cat["Groceries"]
    assert rows["PAYMENT RECEIVED - THANK YOU"]["category_id"] == cat["Transfer / card payment"]
    assert rows["TESCO STORES 3297"]["fingerprint"] == "sfin:l1"

    # second sync is idempotent and only asks for the linked accounts
    fake.requests.clear()
    assert "Synced 0 new transactions" in client.post("/sync/run").text
    assert all("account=acc-lloyds" in r and "account=acc-amex" in r for r in fake.requests)

    # pending transaction posts -> picked up next time
    fake.accounts[0]["transactions"].append(
        {"id": "l5", "posted": ts(TODAY), "amount": "-9.99", "description": "SPOTIFY"})
    assert "Synced 1 new transactions" in client.post("/sync/run").text

    # provider-side warnings are surfaced, not swallowed
    fake.errlist = [{"code": "con.auth", "msg": "Lloyds needs reconnecting", "conn_id": "c1"}]
    page = client.post("/sync/run").text
    assert "Lloyds needs reconnecting" in page
    fake.errlist = []

    # 402 / 403 give actionable messages and leave data alone
    fake.mode = "402"
    assert "payment is required" in client.post("/sync/run").text
    fake.mode = "403"
    assert "revoked" in client.post("/sync/run").text
    fake.mode = "ok"
    assert q("SELECT COUNT(*) FROM transactions")[0][0] == 6

    # each sync with new rows is an undoable import
    labels = [r["filename"] for r in q("SELECT filename FROM imports")]
    assert any(l.startswith("Bank sync: Fake / BA Amex") for l in labels)

    # unlinking stops syncing that account
    client.post(f"/sync/links/{links['acc-amex']['id']}", data={"account_id": ""})
    fake.accounts[1]["transactions"].append(
        {"id": "a4", "posted": ts(TODAY), "amount": "5.00", "description": "COSTA"})
    assert "Synced 0 new transactions" in client.post("/sync/run").text

    # CLI path (for cron)
    from app import cli
    fake.accounts[0]["transactions"].append(
        {"id": "l6", "posted": ts(TODAY), "amount": "-3.00", "description": "GREGGS"})
    assert cli.main(["sync"]) == 0
    assert q("SELECT COUNT(*) FROM transactions WHERE description = 'GREGGS'")[0][0] == 1

    # pages render
    assert client.get("/sync").status_code == 200
    assert "Sync" in client.get("/").text
