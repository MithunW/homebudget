"""SQLite storage. Amounts are integer pence; negative = money out."""
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "./data"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS accounts(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('current','credit')),
  flip_sign INTEGER NOT NULL DEFAULT 0,   -- 1 = file shows spending as positive (Amex etc.)
  archived INTEGER NOT NULL DEFAULT 0);

CREATE TABLE IF NOT EXISTS categories(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('expense','income','transfer')));

CREATE TABLE IF NOT EXISTS rules(
  id INTEGER PRIMARY KEY, pattern TEXT NOT NULL,
  is_regex INTEGER NOT NULL DEFAULT 0,
  direction TEXT NOT NULL DEFAULT 'any' CHECK(direction IN ('any','in','out')),
  account_id INTEGER REFERENCES accounts(id) ON DELETE CASCADE,
  category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
  priority INTEGER NOT NULL DEFAULT 0);

CREATE TABLE IF NOT EXISTS imports(
  id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  filename TEXT, imported_by TEXT,
  imported_at TEXT NOT NULL DEFAULT (datetime('now')),
  added INTEGER NOT NULL DEFAULT 0, skipped INTEGER NOT NULL DEFAULT 0);

CREATE TABLE IF NOT EXISTS transactions(
  id INTEGER PRIMARY KEY,
  account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  date TEXT NOT NULL, description TEXT NOT NULL, amount INTEGER NOT NULL,
  category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
  category_locked INTEGER NOT NULL DEFAULT 0,   -- set by a human; rules won't override
  note TEXT, fingerprint TEXT NOT NULL,
  import_id INTEGER REFERENCES imports(id) ON DELETE CASCADE,
  created_by TEXT,
  UNIQUE(account_id, fingerprint));
CREATE INDEX IF NOT EXISTS ix_tx_date ON transactions(date);

CREATE TABLE IF NOT EXISTS periods(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL,
  start_date TEXT NOT NULL, end_date TEXT NOT NULL,
  CHECK(end_date >= start_date));

-- Bank sync via SimpleFIN (Synci, Lunch Flow, ...). access_url embeds credentials:
-- it lives in the same file as the transactions it unlocks, never shown in the UI.
CREATE TABLE IF NOT EXISTS sync_sources(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, access_url TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  last_sync_at TEXT, last_error TEXT);

CREATE TABLE IF NOT EXISTS sync_links(
  id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL REFERENCES sync_sources(id) ON DELETE CASCADE,
  remote_id TEXT NOT NULL, remote_name TEXT, conn_name TEXT, currency TEXT,
  balance INTEGER, balance_date TEXT,
  account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,  -- NULL = not synced
  sync_from TEXT,                                  -- ignore transactions before this date
  flip_sign INTEGER NOT NULL DEFAULT 0,
  last_synced_at TEXT,
  UNIQUE(source_id, remote_id));

CREATE TABLE IF NOT EXISTS pending_imports(
  token TEXT PRIMARY KEY, account_id INTEGER NOT NULL, filename TEXT,
  raw TEXT NOT NULL, use_category_column INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT (datetime('now')));
"""

DEFAULT_ACCOUNTS = [
    ("Lloyds current", "current", 0),
    ("Amex", "credit", 1),
    ("Barclaycard", "credit", 1),
    ("Cash / manual", "current", 0),
]

DEFAULT_CATEGORIES = [
    ("Groceries", "expense"), ("Eating out", "expense"), ("Travel", "expense"),
    ("Rent", "expense"), ("Bills & utilities", "expense"), ("Subscriptions", "expense"),
    ("Shopping", "expense"), ("Health", "expense"), ("Entertainment", "expense"),
    ("Gifts", "expense"), ("Fees & charges", "expense"), ("Other spending", "expense"),
    ("Salary", "income"), ("Stipend", "income"), ("Other income", "income"),
    ("Transfer / card payment", "transfer"),
]

# (pattern, category, direction). Longer patterns win over shorter ones at equal priority.
DEFAULT_RULES = [
    *[(p, "Groceries", "any") for p in [
        "TESCO", "SAINSBURY", "ALDI", "LIDL", "ASDA", "MORRISON", "CO-OP", "WAITROSE",
        "M&S SIMPLY FOOD", "ICELAND", "OCADO"]],
    *[(p, "Eating out", "any") for p in [
        "UBER EATS", "DELIVEROO", "JUST EAT", "MCDONALD", "GREGGS", "STARBUCKS",
        "COSTA", "NANDOS", "KFC", "PRET"]],
    *[(p, "Travel", "any") for p in [
        "UBER", "TRAINLINE", "NATIONAL RAIL", "TFL", "STAGECOACH", "ARRIVA",
        "BOLT", "EMR", "AVANTI", "LNER", "NATIONAL EXPRESS", "MEGABUS", "RYANAIR",
        "EASYJET", "BRITISH AIRWAYS", "SHELL", "BP ", "ESSO"]],
    *[(p, "Bills & utilities", "any") for p in [
        "OCTOPUS ENERGY", "SEVERN TRENT", "SKY ", "O2 ", "VIRGIN MEDIA", "BT GROUP",
        "COUNCIL TAX", "TV LICENCE", "EE LIMITED", "VODAFONE", "GIFFGAFF"]],
    *[(p, "Subscriptions", "any") for p in [
        "NETFLIX", "SPOTIFY", "AMAZON PRIME", "DISNEY PLUS", "APPLE.COM/BILL",
        "GOOGLE ONE", "YOUTUBE", "OPENAI", "ANTHROPIC", "CLAUDE.AI", "PUREGYM", "THE GYM"]],
    *[(p, "Shopping", "out") for p in ["AMAZON", "AMZN", "ARGOS", "PRIMARK", "IKEA", "BOOTS", "SUPERDRUG"]],
    # Card payments: outgoing from the current account, incoming on the card. Excluded from totals.
    ("AMERICAN EXP", "Transfer / card payment", "any"),
    ("AMEX", "Transfer / card payment", "any"),
    ("BARCLAYCARD", "Transfer / card payment", "any"),
    ("PAYMENT RECEIVED", "Transfer / card payment", "in"),
    ("PAYMENT - THANK YOU", "Transfer / card payment", "in"),
    ("PAYMENT THANK YOU", "Transfer / card payment", "in"),
    ("DIRECT DEBIT PAYMENT", "Transfer / card payment", "in"),
]


def db_path() -> Path:
    return DATA_DIR / "budget.db"


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def session():
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with session() as conn:
        conn.executescript(SCHEMA)
        if conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == 0:
            conn.executemany("INSERT INTO categories(name, kind) VALUES (?, ?)", DEFAULT_CATEGORIES)
            cat = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM categories")}
            conn.executemany(
                "INSERT INTO rules(pattern, category_id, direction) VALUES (?, ?, ?)",
                [(p, cat[c], d) for p, c, d in DEFAULT_RULES],
            )
        if conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0:
            conn.executemany("INSERT INTO accounts(name, kind, flip_sign) VALUES (?, ?, ?)", DEFAULT_ACCOUNTS)
