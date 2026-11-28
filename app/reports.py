"""Period summaries: income, spending by category, savings."""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta


def build_report(conn: sqlite3.Connection, start: str, end: str) -> dict:
    rows = conn.execute(
        """SELECT t.amount, t.category_id, c.name AS cname, c.kind AS ckind, a.kind AS akind
           FROM transactions t
           JOIN accounts a ON a.id = t.account_id
           LEFT JOIN categories c ON c.id = t.category_id
           WHERE t.date BETWEEN ? AND ?""",
        (start, end),
    ).fetchall()

    groups: dict[tuple[str, str], dict] = {}
    uncategorised = 0
    for r in rows:
        if r["ckind"]:
            kind, name, cid = r["ckind"], r["cname"], r["category_id"]
        else:
            uncategorised += 1
            # Money into a current account is probably income; money into a card is a refund.
            kind = "income" if (r["amount"] > 0 and r["akind"] == "current") else "expense"
            name, cid = "Uncategorised", "none"
        g = groups.setdefault((kind, name), {"name": name, "category_id": cid, "total": 0, "count": 0})
        g["total"] += r["amount"]
        g["count"] += 1

    income = sorted((g for (k, _), g in groups.items() if k == "income"), key=lambda g: -g["total"])
    expenses = sorted(
        ({**g, "total": -g["total"]} for (k, _), g in groups.items() if k == "expense"),
        key=lambda g: -g["total"],
    )
    transfers = [g for (k, _), g in groups.items() if k == "transfer"]

    income_total = sum(g["total"] for g in income)
    expense_total = sum(g["total"] for g in expenses)
    savings = income_total - expense_total
    max_exp = max((g["total"] for g in expenses), default=0) or 1
    for g in expenses:
        g["pct"] = max(0, round(100 * g["total"] / max_exp))
        gross = sum(x["total"] for x in expenses if x["total"] > 0)
        g["share"] = round(100 * g["total"] / gross) if gross > 0 and g["total"] > 0 else None

    return {
        "start": start, "end": end,
        "income": income, "expenses": expenses,
        "income_total": income_total, "expense_total": expense_total,
        "savings": savings,
        "savings_rate": round(100 * savings / income_total) if income_total > 0 else None,
        "transfer_net": sum(g["total"] for g in transfers),
        "transfer_count": sum(g["count"] for g in transfers),
        "uncategorised": uncategorised,
        "tx_count": len(rows),
    }


def attach_comparison(report: dict, previous: dict | None) -> None:
    """Adds prev/delta per expense category from an earlier report."""
    report["previous"] = previous
    prev = {g["name"]: g["total"] for g in (previous or {}).get("expenses", [])}
    for g in report["expenses"]:
        p = prev.get(g["name"])
        g["prev"] = p
        g["delta"] = None if p is None else g["total"] - p


def open_period_start(conn: sqlite3.Connection, today: date | None = None) -> str:
    """The running period starts the day after the last closed period (or 1st of this month)."""
    today = today or date.today()
    last = conn.execute("SELECT MAX(end_date) FROM periods").fetchone()[0]
    if last:
        return (date.fromisoformat(last) + timedelta(days=1)).isoformat()
    return today.replace(day=1).isoformat()


def previous_period(conn: sqlite3.Connection, before: str):
    return conn.execute(
        "SELECT * FROM periods WHERE end_date < ? ORDER BY end_date DESC LIMIT 1", (before,)
    ).fetchone()


def period_name(start: str, end: str) -> str:
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    if s.year == e.year:
        return f"{s.day} {s:%b} – {e.day} {e:%b %Y}"
    return f"{s.day} {s:%b %Y} – {e.day} {e:%b %Y}"
