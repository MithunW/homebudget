"""Bank sync: pull transactions from SimpleFIN sources into linked local accounts."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from . import simplefin
from .ingest import insert_rows
from .reports import open_period_start

# Re-fetch this many days before the last sync: card transactions can post days after
# they happen. Already-imported ones are skipped by their provider id.
OVERLAP_DAYS = 10
# Cap on the first sync (some providers only hold ~60–90 days anyway).
MAX_LOOKBACK_DAYS = 90


@dataclass
class SyncResult:
    added: int = 0
    skipped: int = 0
    per_account: list[tuple[str, int]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")


def add_source(conn: sqlite3.Connection, name: str, setup_token: str) -> int:
    access_url = simplefin.claim(setup_token)
    sid = conn.execute("INSERT INTO sync_sources(name, access_url) VALUES (?, ?)",
                       (name.strip() or simplefin.display_host(access_url), access_url)).lastrowid
    # Commit now: the token is single-use, so the access URL must not be lost if the refresh below fails.
    conn.commit()
    refresh_accounts(conn, sid)
    return sid


def default_sync_from(conn: sqlite3.Connection, account_id: int | None) -> str:
    """Day after the newest transaction already in the account (no overlap with CSV history),
    otherwise the start of the current period."""
    if account_id:
        last = conn.execute("SELECT MAX(date) FROM transactions WHERE account_id = ?", (account_id,)).fetchone()[0]
        if last:
            return (date.fromisoformat(last) + timedelta(days=1)).isoformat()
    return open_period_start(conn)


def refresh_accounts(conn: sqlite3.Connection, source_id: int) -> list[str]:
    """Fetch the provider's account list (balances only) and upsert links. Keeps existing mappings."""
    src = conn.execute("SELECT * FROM sync_sources WHERE id = ?", (source_id,)).fetchone()
    try:
        accounts, errors = simplefin.fetch(src["access_url"], balances_only=True)
    except simplefin.SimpleFINError as e:
        conn.execute("UPDATE sync_sources SET last_error = ? WHERE id = ?", (str(e), source_id))
        return [str(e)]
    for a in accounts:
        conn.execute(
            """INSERT INTO sync_links(source_id, remote_id, remote_name, conn_name, currency, balance, balance_date)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(source_id, remote_id) DO UPDATE SET remote_name = excluded.remote_name,
                 conn_name = excluded.conn_name, currency = excluded.currency,
                 balance = excluded.balance, balance_date = excluded.balance_date""",
            (source_id, a.id, a.name, a.conn_name, a.currency, a.balance, a.balance_date))
    conn.execute("UPDATE sync_sources SET last_error = ? WHERE id = ?", ("; ".join(errors) or None, source_id))
    return errors


def preview_link(conn: sqlite3.Connection, link_id: int, days: int = 30):
    """Recent transactions for one remote account, signs applied — to check mapping before syncing."""
    link = conn.execute("SELECT l.*, s.access_url FROM sync_links l JOIN sync_sources s ON s.id = l.source_id "
                        "WHERE l.id = ?", (link_id,)).fetchone()
    accounts, errors = simplefin.fetch(link["access_url"], start=date.today() - timedelta(days=days),
                                       account_ids=[link["remote_id"]])
    acct = next((a for a in accounts if a.id == link["remote_id"]), None)
    rows = simplefin.to_rows(acct, flip_sign=bool(link["flip_sign"])) if acct else []
    rows.sort(key=lambda r: r.date, reverse=True)
    return link, rows, errors


def run_sync(conn: sqlite3.Connection, user: str | None, today: date | None = None) -> SyncResult:
    today = today or date.today()
    result = SyncResult()
    for src in conn.execute("SELECT * FROM sync_sources ORDER BY id").fetchall():
        links = conn.execute(
            "SELECT l.*, a.name AS account_name FROM sync_links l JOIN accounts a ON a.id = l.account_id "
            "WHERE l.source_id = ? AND l.account_id IS NOT NULL", (src["id"],)).fetchall()
        if not links:
            continue

        def start_for(link) -> date:
            floor = today - timedelta(days=MAX_LOOKBACK_DAYS)
            s = date.fromisoformat(link["sync_from"]) if link["sync_from"] else floor
            if link["last_synced_at"]:
                s = max(s, date.fromisoformat(link["last_synced_at"][:10]) - timedelta(days=OVERLAP_DAYS))
            return max(s, floor)

        start = min(start_for(l) for l in links)
        try:
            accounts, errors = simplefin.fetch(src["access_url"], start=start, end=today + timedelta(days=1),
                                               account_ids=[l["remote_id"] for l in links])
        except simplefin.SimpleFINError as e:
            conn.execute("UPDATE sync_sources SET last_error = ? WHERE id = ?", (str(e), src["id"]))
            result.errors.append(f"{src['name']}: {e}")
            continue
        result.errors += [f"{src['name']}: {e}" for e in errors]
        by_id = {a.id: a for a in accounts}
        for link in links:
            acct = by_id.get(link["remote_id"])
            if acct is None:
                result.errors.append(f"{src['name']}: no data returned for {link['remote_name']} — it may need reconnecting at the provider.")
                continue
            cutoff = date.fromisoformat(link["sync_from"]) if link["sync_from"] else None
            rows = [r for r in simplefin.to_rows(acct, flip_sign=bool(link["flip_sign"]))
                    if cutoff is None or r.date >= cutoff]
            added, skipped = insert_rows(conn, link["account_id"], rows,
                                         f"Bank sync: {src['name']} / {link['remote_name']}", user)
            result.added += added
            result.skipped += skipped
            result.per_account.append((link["account_name"], added))
            conn.execute("UPDATE sync_links SET last_synced_at = ?, balance = COALESCE(?, balance), "
                         "balance_date = COALESCE(?, balance_date) WHERE id = ?",
                         (_now(), acct.balance, acct.balance_date, link["id"]))
        conn.execute("UPDATE sync_sources SET last_sync_at = ?, last_error = ? WHERE id = ?",
                     (_now(), "; ".join(errors) or None, src["id"]))
    return result
