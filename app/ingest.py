"""Single write path for new transactions, shared by CSV import and bank sync."""
from __future__ import annotations

import sqlite3

from .parsers import Row
from .rules import categorise, load_rules


def insert_rows(conn: sqlite3.Connection, account_id: int, rows: list[Row], label: str,
                user: str | None) -> tuple[int, int]:
    """Insert rows into an account, categorising by rules. Returns (added, skipped_duplicates).

    Duplicates are detected by UNIQUE(account_id, fingerprint). An `imports` record is kept
    (for undo) only when something was actually added.
    """
    rules = load_rules(conn)
    cats = {r["name"].lower(): r["id"] for r in conn.execute("SELECT id, name FROM categories")}
    import_id = conn.execute("INSERT INTO imports(account_id, filename, imported_by) VALUES (?, ?, ?)",
                             (account_id, label, user)).lastrowid
    added = skipped = 0
    for r in rows:
        locked = 0
        if r.category:  # migrating a spreadsheet with its own categories
            key = r.category.strip().lower()
            if key not in cats:
                kind = "income" if r.amount > 0 else "expense"
                cats[key] = conn.execute("INSERT INTO categories(name, kind) VALUES (?, ?)",
                                         (r.category.strip(), kind)).lastrowid
            cid, locked = cats[key], 1
        else:
            cid = categorise(rules, r.description, r.amount, account_id)
        cur = conn.execute(
            "INSERT OR IGNORE INTO transactions(account_id, date, description, amount, category_id, "
            "category_locked, fingerprint, import_id, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (account_id, r.date.isoformat(), r.description, r.amount, cid, locked, r.fingerprint, import_id, user))
        if cur.rowcount:
            added += 1
        else:
            skipped += 1
    if added:
        conn.execute("UPDATE imports SET added = ?, skipped = ? WHERE id = ?", (added, skipped, import_id))
    else:
        conn.execute("DELETE FROM imports WHERE id = ?", (import_id,))
    return added, skipped
