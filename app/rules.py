"""Merchant -> category rules."""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass


@dataclass
class Rule:
    id: int
    pattern: str
    is_regex: bool
    direction: str
    account_id: int | None
    category_id: int
    _rx: re.Pattern | None = None

    def matches(self, description: str, amount: int, account_id: int) -> bool:
        if self.account_id is not None and self.account_id != account_id:
            return False
        if self.direction == "in" and amount <= 0:
            return False
        if self.direction == "out" and amount >= 0:
            return False
        if self.is_regex:
            if self._rx is None:
                try:
                    self._rx = re.compile(self.pattern, re.IGNORECASE)
                except re.error:
                    return False
            return bool(self._rx.search(description))
        return self.pattern.upper() in description.upper()


def load_rules(conn: sqlite3.Connection) -> list[Rule]:
    rows = conn.execute(
        "SELECT * FROM rules ORDER BY priority DESC, length(pattern) DESC, id"
    ).fetchall()
    return [Rule(r["id"], r["pattern"], bool(r["is_regex"]), r["direction"], r["account_id"], r["category_id"]) for r in rows]


def categorise(rules: list[Rule], description: str, amount: int, account_id: int) -> int | None:
    for rule in rules:
        if rule.matches(description, amount, account_id):
            return rule.category_id
    return None


def reapply(conn: sqlite3.Connection, only_uncategorised: bool = False) -> int:
    """Re-run rules over transactions a human hasn't categorised by hand."""
    rules = load_rules(conn)
    where = "category_locked = 0" + (" AND category_id IS NULL" if only_uncategorised else "")
    changed = 0
    for t in conn.execute(f"SELECT id, description, amount, account_id, category_id FROM transactions WHERE {where}").fetchall():
        cat = categorise(rules, t["description"], t["amount"], t["account_id"])
        if cat != t["category_id"]:
            conn.execute("UPDATE transactions SET category_id = ? WHERE id = ?", (cat, t["id"]))
            changed += 1
    return changed


def suggest_pattern(description: str) -> str:
    """'TESCO STORES 3297 SOMETOWN GB' -> 'TESCO STORES'. Drops refs, numbers, card suffixes."""
    words = []
    for w in re.split(r"\s+", description.strip()):
        if re.search(r"\d", w) or w in {"GB", "GBR", "UK", "LTD", "CD", "DEB", "DD", "FPO", "FPI", "BGC", "SO"}:
            if words:
                break
            continue
        words.append(w)
        if len(words) == 3:
            break
    return " ".join(words) or description[:20]
