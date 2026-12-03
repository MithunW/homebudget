from __future__ import annotations

import csv
import io
import secrets
import uuid
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import db, reports, simplefin, sync
from .auth import RequireLogin, hash_password, secret_key, user_count, verify_password
from .ingest import insert_rows
from .parsers import ParseError, decode, parse_csv
from .rules import categorise, load_rules, reapply, suggest_pattern

BASE = Path(__file__).parent
MAX_UPLOAD = 5 * 1024 * 1024

db.init_db()
app = FastAPI(title="Home Budget", docs_url=None, redoc_url=None)
app.add_middleware(RequireLogin)
app.add_middleware(SessionMiddleware, secret_key=secret_key(), same_site="lax",
                   max_age=60 * 60 * 24 * 30, https_only=False)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")


def money(pence: int | None, signed: bool = False) -> str:
    if pence is None:
        return "–"
    sign = "-" if pence < 0 else ("+" if signed and pence > 0 else "")
    return f"{sign}£{abs(pence) / 100:,.2f}"


def nice_date(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.day} {d:%b %Y}"


templates.env.filters["money"] = money
templates.env.filters["nice_date"] = nice_date


def render(request: Request, name: str, **ctx):
    ctx.setdefault("user", request.session.get("user"))
    ctx.setdefault("flash", request.session.pop("flash", None))
    return templates.TemplateResponse(request, name, ctx)


def redirect(url: str, flash: str | None = None, request: Request | None = None):
    if flash and request is not None:
        request.session["flash"] = flash
    return RedirectResponse(url, status_code=303)


def safe_next(url: str | None, default: str) -> str:
    return url if url and url.startswith("/") and not url.startswith("//") else default


def lookups(conn):
    return {
        "accounts": conn.execute("SELECT * FROM accounts ORDER BY archived, id").fetchall(),
        "categories": conn.execute(
            "SELECT * FROM categories ORDER BY CASE kind WHEN 'expense' THEN 0 WHEN 'income' THEN 1 ELSE 2 END, name"
        ).fetchall(),
    }


# ---------------------------------------------------------------- auth

@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/setup", response_class=HTMLResponse)
def setup_form(request: Request):
    if user_count() > 0:
        return redirect("/login")
    return render(request, "setup.html")


@app.post("/setup")
def setup(request: Request, username: str = Form(...), password: str = Form(...)):
    if user_count() > 0:
        return redirect("/login")
    if len(password) < 8:
        return render(request, "setup.html", error="Use at least 8 characters.")
    with db.session() as conn:
        conn.execute("INSERT INTO users(username, pw_hash) VALUES (?, ?)", (username.strip(), hash_password(password)))
    request.session["user"] = username.strip()
    return redirect("/settings", "Account created. Add a login for your partner under Settings.", request)


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    return render(request, "login.html")


@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...)):
    with db.session() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username.strip(),)).fetchone()
    if not row or not verify_password(password, row["pw_hash"]):
        return render(request, "login.html", error="Wrong username or password.")
    request.session["user"] = row["username"]
    return redirect("/")


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return redirect("/login")


# ---------------------------------------------------------------- dashboard & periods

@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    today = date.today().isoformat()
    with db.session() as conn:
        start = reports.open_period_start(conn)
        end = max(today, start)
        rep = reports.build_report(conn, start, end)
        prev = reports.previous_period(conn, start)
        reports.attach_comparison(rep, reports.build_report(conn, prev["start_date"], prev["end_date"]) if prev else None)
        last_import = conn.execute(
            "SELECT a.name, MAX(t.date) AS last_date FROM accounts a LEFT JOIN transactions t ON t.account_id = a.id "
            "WHERE a.archived = 0 GROUP BY a.id ORDER BY a.id"
        ).fetchall()
    return render(request, "report.html", report=rep, title="Current period", is_open=True,
                  prev_period=prev, last_import=last_import, today=today)


@app.post("/periods/close")
def close_period(request: Request, end_date: str = Form(...), name: str = Form("")):
    with db.session() as conn:
        start = reports.open_period_start(conn)
        if end_date < start:
            return redirect("/", f"End date must be on or after {start}.", request)
        conn.execute("INSERT INTO periods(name, start_date, end_date) VALUES (?, ?, ?)",
                     (name.strip() or reports.period_name(start, end_date), start, end_date))
    return redirect("/periods", "Period closed. A new one starts the next day.", request)


@app.get("/periods", response_class=HTMLResponse)
def periods(request: Request):
    with db.session() as conn:
        rows = conn.execute("SELECT * FROM periods ORDER BY end_date DESC").fetchall()
        items = []
        for p in rows:
            r = reports.build_report(conn, p["start_date"], p["end_date"])
            items.append({"p": p, "r": r})
    return render(request, "periods.html", items=items)


@app.post("/periods")
def add_period(request: Request, start_date: str = Form(...), end_date: str = Form(...), name: str = Form("")):
    if end_date < start_date:
        return redirect("/periods", "End date is before start date.", request)
    with db.session() as conn:
        conn.execute("INSERT INTO periods(name, start_date, end_date) VALUES (?, ?, ?)",
                     (name.strip() or reports.period_name(start_date, end_date), start_date, end_date))
    return redirect("/periods", "Period added.", request)


@app.post("/periods/{pid}/delete")
def delete_period(request: Request, pid: int):
    with db.session() as conn:
        conn.execute("DELETE FROM periods WHERE id = ?", (pid,))
    return redirect("/periods", "Period removed (transactions are untouched).", request)


@app.get("/periods/{pid}", response_class=HTMLResponse)
def period_report(request: Request, pid: int):
    with db.session() as conn:
        p = conn.execute("SELECT * FROM periods WHERE id = ?", (pid,)).fetchone()
        if not p:
            return redirect("/periods")
        rep = reports.build_report(conn, p["start_date"], p["end_date"])
        prev = reports.previous_period(conn, p["start_date"])
        reports.attach_comparison(rep, reports.build_report(conn, prev["start_date"], prev["end_date"]) if prev else None)
    return render(request, "report.html", report=rep, title=p["name"], is_open=False, prev_period=prev)


@app.get("/report", response_class=HTMLResponse)
def adhoc_report(request: Request, start: str, end: str):
    with db.session() as conn:
        rep = reports.build_report(conn, start, end)
        reports.attach_comparison(rep, None)
    return render(request, "report.html", report=rep, title=reports.period_name(start, end), is_open=False, prev_period=None)


# ---------------------------------------------------------------- transactions

@app.get("/transactions", response_class=HTMLResponse)
def transactions(request: Request, start: str = "", end: str = "", account: str = "",
                 category: str = "", q: str = ""):
    where, args = [], []
    if start:
        where.append("t.date >= ?"); args.append(start)
    if end:
        where.append("t.date <= ?"); args.append(end)
    if account:
        where.append("t.account_id = ?"); args.append(int(account))
    if category == "none":
        where.append("t.category_id IS NULL")
    elif category:
        where.append("t.category_id = ?"); args.append(int(category))
    if q:
        where.append("t.description LIKE ?"); args.append(f"%{q}%")
    sql = ("SELECT t.*, a.name AS account_name, c.name AS category_name, c.kind AS category_kind "
           "FROM transactions t JOIN accounts a ON a.id = t.account_id "
           "LEFT JOIN categories c ON c.id = t.category_id "
           + ("WHERE " + " AND ".join(where) if where else "")
           + " ORDER BY t.date DESC, t.id DESC LIMIT 1000")
    with db.session() as conn:
        rows = conn.execute(sql, args).fetchall()
        lk = lookups(conn)
    filters = {"start": start, "end": end, "account": account, "category": category, "q": q}
    here = "/transactions?" + urlencode({k: v for k, v in filters.items() if v})
    total = sum(r["amount"] for r in rows)
    return render(request, "transactions.html", rows=rows, filters=filters, here=here, total=total,
                  suggest=suggest_pattern, **lk)


@app.post("/transactions/{tid}/category")
def set_category(request: Request, tid: int, category_id: str = Form(""), next: str = Form("/transactions")):
    with db.session() as conn:
        conn.execute("UPDATE transactions SET category_id = ?, category_locked = 1 WHERE id = ?",
                     (int(category_id) if category_id else None, tid))
    return redirect(safe_next(next, "/transactions"))


@app.post("/transactions/{tid}/note")
def set_note(request: Request, tid: int, note: str = Form(""), next: str = Form("/transactions")):
    with db.session() as conn:
        conn.execute("UPDATE transactions SET note = ? WHERE id = ?", (note.strip() or None, tid))
    return redirect(safe_next(next, "/transactions"))


@app.post("/transactions/{tid}/delete")
def delete_tx(request: Request, tid: int, next: str = Form("/transactions")):
    with db.session() as conn:
        conn.execute("DELETE FROM transactions WHERE id = ?", (tid,))
    return redirect(safe_next(next, "/transactions"), "Transaction deleted.", request)


@app.get("/transactions/new", response_class=HTMLResponse)
def new_tx_form(request: Request):
    with db.session() as conn:
        lk = lookups(conn)
    return render(request, "new_tx.html", today=date.today().isoformat(), **lk)


@app.post("/transactions/new")
def new_tx(request: Request, tx_date: str = Form(...), description: str = Form(...),
           amount: str = Form(...), direction: str = Form("out"), account_id: int = Form(...),
           category_id: str = Form("")):
    from .parsers import parse_amount
    try:
        pence = abs(parse_amount(amount) or 0)
    except ParseError:
        return redirect("/transactions/new", "Couldn't read that amount.", request)
    if pence == 0:
        return redirect("/transactions/new", "Amount must be more than zero.", request)
    pence = -pence if direction == "out" else pence
    with db.session() as conn:
        cat = int(category_id) if category_id else categorise(load_rules(conn), description, pence, account_id)
        conn.execute(
            "INSERT INTO transactions(account_id, date, description, amount, category_id, category_locked, fingerprint, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (account_id, tx_date, description.strip(), pence, cat, 1 if category_id else 0,
             f"manual-{uuid.uuid4()}", request.session.get("user")))
    return redirect("/transactions", "Added.", request)


@app.get("/export.csv")
def export_csv(start: str = "", end: str = ""):
    with db.session() as conn:
        rows = conn.execute(
            "SELECT t.date, a.name AS account, t.description, t.amount, c.name AS category, c.kind, t.note "
            "FROM transactions t JOIN accounts a ON a.id = t.account_id LEFT JOIN categories c ON c.id = t.category_id "
            "WHERE (? = '' OR t.date >= ?) AND (? = '' OR t.date <= ?) ORDER BY t.date, t.id",
            (start, start, end, end)).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Account", "Description", "Amount", "Category", "Kind", "Note"])
    for r in rows:
        w.writerow([r["date"], r["account"], r["description"], f"{r['amount'] / 100:.2f}",
                    r["category"] or "", r["kind"] or "", r["note"] or ""])
    name = f"transactions_{start or 'all'}_{end or 'all'}.csv"
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ---------------------------------------------------------------- import

@app.get("/import", response_class=HTMLResponse)
def import_form(request: Request):
    with db.session() as conn:
        lk = lookups(conn)
        history = conn.execute(
            "SELECT i.*, a.name AS account_name FROM imports i JOIN accounts a ON a.id = i.account_id "
            "ORDER BY i.id DESC LIMIT 20").fetchall()
        conn.execute("DELETE FROM pending_imports WHERE created_at < datetime('now', '-1 day')")
    return render(request, "import.html", history=history, **lk)


@app.post("/import")
async def import_upload(request: Request, account_id: int = Form(...), file: UploadFile = File(...),
                        use_category_column: str = Form("")):
    data = await file.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        return redirect("/import", "File is over 5 MB — is that the right export?", request)
    try:
        text = decode(data)
    except ParseError as e:
        return redirect("/import", str(e), request)
    token = secrets.token_urlsafe(16)
    with db.session() as conn:
        conn.execute("INSERT INTO pending_imports(token, account_id, filename, raw, use_category_column) VALUES (?, ?, ?, ?, ?)",
                     (token, account_id, file.filename, text, 1 if use_category_column else 0))
    return redirect(f"/import/{token}")


def _parse_pending(conn, token):
    p = conn.execute("SELECT * FROM pending_imports WHERE token = ?", (token,)).fetchone()
    if not p:
        return None, None, None
    acct = conn.execute("SELECT * FROM accounts WHERE id = ?", (p["account_id"],)).fetchone()
    result = parse_csv(p["raw"], flip_sign=bool(acct["flip_sign"]), use_category_column=bool(p["use_category_column"]))
    return p, acct, result


@app.get("/import/{token}", response_class=HTMLResponse)
def import_preview(request: Request, token: str):
    with db.session() as conn:
        try:
            p, acct, result = _parse_pending(conn, token)
        except ParseError as e:
            conn.execute("DELETE FROM pending_imports WHERE token = ?", (token,))
            return redirect("/import", f"Couldn't read that file: {e}", request)
        if not p:
            return redirect("/import", "That upload expired — please upload again.", request)
        existing = {r[0] for r in conn.execute("SELECT fingerprint FROM transactions WHERE account_id = ?", (acct["id"],))}
        rules = load_rules(conn)
        catnames = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM categories")}
        preview = []
        for r in result.rows:
            cid = categorise(rules, r.description, r.amount, acct["id"])
            preview.append({"row": r, "dup": r.fingerprint in existing,
                            "category": r.category or catnames.get(cid)})
    new = [x for x in preview if not x["dup"]]
    money_in = sum(1 for x in new if x["row"].amount > 0)
    # Purchases should come out negative. If most rows on a card are positive, the sign is probably inverted.
    sign_warning = acct["kind"] == "credit" and new and money_in > len(new) / 2
    dates = [x["row"].date for x in preview]
    return render(request, "import_preview.html", token=token, acct=acct, result=result, preview=preview,
                  new_count=len(new), dup_count=len(preview) - len(new), sign_warning=sign_warning,
                  date_range=(min(dates), max(dates)) if dates else None, filename=p["filename"])


@app.post("/import/{token}/flip")
def import_flip(request: Request, token: str):
    with db.session() as conn:
        p = conn.execute("SELECT account_id FROM pending_imports WHERE token = ?", (token,)).fetchone()
        if p:
            conn.execute("UPDATE accounts SET flip_sign = 1 - flip_sign WHERE id = ?", (p["account_id"],))
    return redirect(f"/import/{token}", "Sign flipped and saved for this account.", request)


@app.post("/import/{token}/cancel")
def import_cancel(request: Request, token: str):
    with db.session() as conn:
        conn.execute("DELETE FROM pending_imports WHERE token = ?", (token,))
    return redirect("/import", "Import cancelled.", request)


@app.post("/import/{token}/confirm")
def import_confirm(request: Request, token: str):
    with db.session() as conn:
        try:
            p, acct, result = _parse_pending(conn, token)
        except ParseError as e:
            return redirect("/import", f"Couldn't read that file: {e}", request)
        if not p:
            return redirect("/import", "That upload expired — please upload again.", request)
        added, skipped = insert_rows(conn, acct["id"], result.rows, p["filename"], request.session.get("user"))
        conn.execute("DELETE FROM pending_imports WHERE token = ?", (token,))
    return redirect(f"/transactions?category=none",
                    f"Imported {added} new transactions into {acct['name']} ({skipped} already there). "
                    "Showing anything still uncategorised.", request)


@app.post("/imports/{iid}/undo")
def undo_import(request: Request, iid: int):
    with db.session() as conn:
        n = conn.execute("SELECT COUNT(*) FROM transactions WHERE import_id = ?", (iid,)).fetchone()[0]
        conn.execute("DELETE FROM imports WHERE id = ?", (iid,))
    return redirect("/import", f"Import undone — {n} transactions removed.", request)


# ---------------------------------------------------------------- rules

@app.get("/rules", response_class=HTMLResponse)
def rules_page(request: Request, pattern: str = "", category_id: str = "", direction: str = "any"):
    with db.session() as conn:
        rules = conn.execute(
            "SELECT r.*, c.name AS category_name, a.name AS account_name FROM rules r "
            "JOIN categories c ON c.id = r.category_id LEFT JOIN accounts a ON a.id = r.account_id "
            "ORDER BY c.name, r.priority DESC, r.pattern").fetchall()
        lk = lookups(conn)
    return render(request, "rules.html", rules=rules, prefill={"pattern": pattern, "category_id": category_id,
                                                                "direction": direction}, **lk)


@app.post("/rules")
def add_rule(request: Request, pattern: str = Form(...), category_id: int = Form(...),
             direction: str = Form("any"), account_id: str = Form(""), is_regex: str = Form(""),
             priority: int = Form(0), overwrite: str = Form("")):
    pattern = pattern.strip()
    if not pattern:
        return redirect("/rules", "Pattern can't be empty.", request)
    if is_regex:
        import re
        try:
            re.compile(pattern)
        except re.error as e:
            return redirect("/rules", f"Invalid regex: {e}", request)
    with db.session() as conn:
        conn.execute("INSERT INTO rules(pattern, category_id, direction, account_id, is_regex, priority) VALUES (?, ?, ?, ?, ?, ?)",
                     (pattern, category_id, direction, int(account_id) if account_id else None, 1 if is_regex else 0, priority))
        changed = reapply(conn, only_uncategorised=not overwrite)
    return redirect("/rules", f"Rule added — {changed} existing transactions updated.", request)


@app.post("/rules/{rid}/delete")
def delete_rule(request: Request, rid: int):
    with db.session() as conn:
        conn.execute("DELETE FROM rules WHERE id = ?", (rid,))
    return redirect("/rules", "Rule deleted.", request)


@app.post("/rules/reapply")
def reapply_rules(request: Request):
    with db.session() as conn:
        changed = reapply(conn)
    return redirect("/rules", f"Rules re-applied — {changed} transactions changed (hand-set ones untouched).", request)


# ---------------------------------------------------------------- settings

@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request):
    with db.session() as conn:
        lk = lookups(conn)
        users = conn.execute("SELECT username FROM users ORDER BY id").fetchall()
        counts = {r[0]: r[1] for r in conn.execute("SELECT account_id, COUNT(*) FROM transactions GROUP BY account_id")}
    return render(request, "settings.html", users=users, counts=counts, **lk)


@app.post("/users")
def add_user(request: Request, username: str = Form(...), password: str = Form(...)):
    if len(password) < 8:
        return redirect("/settings", "Password needs at least 8 characters.", request)
    with db.session() as conn:
        if conn.execute("SELECT 1 FROM users WHERE username = ?", (username.strip(),)).fetchone():
            return redirect("/settings", "That username exists.", request)
        conn.execute("INSERT INTO users(username, pw_hash) VALUES (?, ?)", (username.strip(), hash_password(password)))
    return redirect("/settings", f"Login created for {username.strip()}.", request)


@app.post("/password")
def change_password(request: Request, current: str = Form(...), new: str = Form(...)):
    with db.session() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (request.session.get("user"),)).fetchone()
        if not row or not verify_password(current, row["pw_hash"]):
            return redirect("/settings", "Current password is wrong.", request)
        if len(new) < 8:
            return redirect("/settings", "New password needs at least 8 characters.", request)
        conn.execute("UPDATE users SET pw_hash = ? WHERE id = ?", (hash_password(new), row["id"]))
    return redirect("/settings", "Password changed.", request)


@app.post("/accounts")
def add_account(request: Request, name: str = Form(...), kind: str = Form("current"), flip_sign: str = Form("")):
    with db.session() as conn:
        try:
            conn.execute("INSERT INTO accounts(name, kind, flip_sign) VALUES (?, ?, ?)",
                         (name.strip(), kind, 1 if flip_sign else 0))
        except Exception:
            return redirect("/settings", "An account with that name exists.", request)
    return redirect("/settings", "Account added.", request)


@app.post("/accounts/{aid}")
def update_account(request: Request, aid: int, name: str = Form(...), kind: str = Form("current"),
                   flip_sign: str = Form(""), archived: str = Form("")):
    with db.session() as conn:
        conn.execute("UPDATE accounts SET name = ?, kind = ?, flip_sign = ?, archived = ? WHERE id = ?",
                     (name.strip(), kind, 1 if flip_sign else 0, 1 if archived else 0, aid))
    return redirect("/settings", "Account saved.", request)


@app.post("/categories")
def add_category(request: Request, name: str = Form(...), kind: str = Form("expense")):
    with db.session() as conn:
        try:
            conn.execute("INSERT INTO categories(name, kind) VALUES (?, ?)", (name.strip(), kind))
        except Exception:
            return redirect("/settings", "That category exists.", request)
    return redirect("/settings", "Category added.", request)


@app.post("/categories/{cid}")
def update_category(request: Request, cid: int, name: str = Form(...), kind: str = Form(...)):
    with db.session() as conn:
        conn.execute("UPDATE categories SET name = ?, kind = ? WHERE id = ?", (name.strip(), kind, cid))
    return redirect("/settings", "Category saved.", request)


@app.post("/categories/{cid}/delete")
def delete_category(request: Request, cid: int):
    with db.session() as conn:
        conn.execute("DELETE FROM categories WHERE id = ?", (cid,))
    return redirect("/settings", "Category deleted; its transactions are now uncategorised.", request)


# ---------------------------------------------------------------- bank sync (SimpleFIN)

@app.get("/sync", response_class=HTMLResponse)
def sync_page(request: Request):
    with db.session() as conn:
        sources = conn.execute("SELECT * FROM sync_sources ORDER BY id").fetchall()
        links = conn.execute(
            "SELECT l.*, s.name AS source_name FROM sync_links l JOIN sync_sources s ON s.id = l.source_id "
            "ORDER BY l.account_id IS NULL, s.id, l.conn_name, l.remote_name").fetchall()
        lk = lookups(conn)
        defaults = {l["id"]: l["sync_from"] or sync.default_sync_from(conn, l["account_id"]) for l in links}
    return render(request, "sync.html", sources=sources, links=links, defaults=defaults,
                  host=lambda s: simplefin.display_host(s["access_url"]),
                  linked=sum(1 for l in links if l["account_id"]), **lk)


@app.post("/sync/sources")
def add_sync_source(request: Request, name: str = Form(""), setup_token: str = Form(...)):
    with db.session() as conn:
        try:
            sync.add_source(conn, name, setup_token)
        except simplefin.SimpleFINError as e:
            return redirect("/sync", f"Couldn't add that source: {e}", request)
    return redirect("/sync", "Connected. Now choose which local account each bank account feeds into.", request)


@app.post("/sync/sources/{sid}/refresh")
def refresh_sync_source(request: Request, sid: int):
    with db.session() as conn:
        errors = sync.refresh_accounts(conn, sid)
    return redirect("/sync", ("Provider says: " + "; ".join(errors)) if errors else "Account list refreshed.", request)


@app.post("/sync/sources/{sid}/delete")
def delete_sync_source(request: Request, sid: int):
    with db.session() as conn:
        conn.execute("DELETE FROM sync_sources WHERE id = ?", (sid,))
    return redirect("/sync", "Source removed. Already-imported transactions are kept. Also revoke access at the provider.", request)


@app.post("/sync/links/{lid}")
def save_sync_link(request: Request, lid: int, account_id: str = Form(""), sync_from: str = Form(""),
                   flip_sign: str = Form("")):
    with db.session() as conn:
        aid = int(account_id) if account_id else None
        conn.execute("UPDATE sync_links SET account_id = ?, sync_from = ?, flip_sign = ? WHERE id = ?",
                     (aid, sync_from or (sync.default_sync_from(conn, aid) if aid else None), 1 if flip_sign else 0, lid))
    if aid:
        return redirect(f"/sync/links/{lid}/preview", "Saved. Check the signs below: purchases should be negative.", request)
    return redirect("/sync", "Saved — this account won't be synced.", request)


@app.get("/sync/links/{lid}/preview", response_class=HTMLResponse)
def preview_sync_link(request: Request, lid: int):
    with db.session() as conn:
        try:
            link, rows, errors = sync.preview_link(conn, lid)
        except simplefin.SimpleFINError as e:
            return redirect("/sync", str(e), request)
        acct = conn.execute("SELECT * FROM accounts WHERE id = ?", (link["account_id"],)).fetchone() if link["account_id"] else None
    money_in = sum(1 for r in rows if r.amount > 0)
    sign_warning = bool(acct and acct["kind"] == "credit" and rows and money_in > len(rows) / 2)
    return render(request, "sync_preview.html", link=link, rows=rows[:40], errors=errors, acct=acct,
                  sign_warning=sign_warning)


@app.post("/sync/links/{lid}/flip")
def flip_sync_link(request: Request, lid: int):
    with db.session() as conn:
        conn.execute("UPDATE sync_links SET flip_sign = 1 - flip_sign WHERE id = ?", (lid,))
    return redirect(f"/sync/links/{lid}/preview", "Sign flipped for this account.", request)


@app.post("/sync/run")
def run_sync_now(request: Request):
    with db.session() as conn:
        res = sync.run_sync(conn, request.session.get("user"))
    parts = [f"{name}: +{n}" for name, n in res.per_account]
    msg = f"Synced {res.added} new transactions" + (f" ({', '.join(parts)})" if parts else "") + "."
    if res.errors:
        msg += " Problems: " + " | ".join(res.errors)
    return redirect("/transactions?category=none" if res.added else "/sync", msg, request)
