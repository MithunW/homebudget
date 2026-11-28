"""Header-driven CSV parsing for UK bank/card exports.

Rather than hard-coding each bank's layout (which they change without notice), we
locate the header row and pick columns by name:
  * Lloyds: Transaction Date / Transaction Description / Debit Amount / Credit Amount
  * Amex:   Date / Description / Amount  (charges positive -> account.flip_sign = 1)
  * Barclaycard and others: any file with a date, a description and either an
    Amount column or Debit/Credit (Money out / Money in) columns.
"""
from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation


class ParseError(ValueError):
    pass


@dataclass
class Row:
    date: date
    description: str
    amount: int  # pence, negative = money out
    category: str | None = None
    fingerprint: str = ""


@dataclass
class ParseResult:
    rows: list[Row]
    columns: dict[str, str]  # role -> header used
    skipped_lines: list[str] = field(default_factory=list)


DATE_FORMATS = ["%d/%m/%Y", "%d/%m/%y", "%Y-%m-%d", "%d-%m-%Y", "%d %b %Y",
                "%d %b %y", "%d-%b-%Y", "%d-%b-%y", "%d %B %Y", "%d.%m.%Y"]

DATE_HEADERS = ["transaction date", "date", "trans date", "posting date", "date posted"]
DESC_HEADERS = ["transaction description", "description", "merchant", "details",
                "narrative", "memo", "payee", "transaction details", "name"]
AMOUNT_HEADERS = ["amount", "value", "transaction amount", "amount (gbp)", "amount(gbp)"]
DEBIT_HEADERS = ["debit amount", "debit", "money out", "paid out", "out", "withdrawals"]
CREDIT_HEADERS = ["credit amount", "credit", "money in", "paid in", "in", "deposits"]
CATEGORY_HEADERS = ["category", "expense type", "type of expense"]


def decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ParseError("Could not read file encoding")


def parse_date(s: str) -> date:
    s = s.strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    raise ParseError(f"Unrecognised date {s!r}")


def parse_amount(s: str | None) -> int | None:
    """'£1,234.56' -> 123456, '(12.00)' -> -1200, '' -> None."""
    s = (s or "").strip().replace("£", "").replace(",", "").replace(" ", "").replace("GBP", "")
    if not s:
        return None
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg, s = True, s[1:-1]
    try:
        value = Decimal(s)
    except InvalidOperation:
        raise ParseError(f"Unrecognised amount {s!r}")
    pence = int((value * 100).quantize(Decimal("1")))
    return -pence if neg else pence


def _norm(h: str) -> str:
    return re.sub(r"\s+", " ", (h or "").strip().lower())


def _pick(headers: list[str], candidates: list[str], exclude: set[int]) -> int | None:
    normed = [_norm(h) for h in headers]
    for cand in candidates:  # exact match in priority order
        for i, h in enumerate(normed):
            if i not in exclude and h == cand:
                return i
    for cand in candidates:  # then substring, for things like "Date (dd/mm/yyyy)"
        if len(cand) < 4:
            continue
        for i, h in enumerate(normed):
            if i not in exclude and cand in h and "posted" not in h and "processed" not in h:
                return i
    return None


def _find_header(rows: list[list[str]]) -> int:
    for i, row in enumerate(rows[:20]):
        normed = [_norm(c) for c in row]
        has_date = any("date" in c for c in normed)
        has_money = any(c in AMOUNT_HEADERS + DEBIT_HEADERS + CREDIT_HEADERS or "amount" in c for c in normed)
        if has_date and has_money:
            return i
    raise ParseError(
        "Couldn't find a header row with a date and an amount column. "
        "Open the CSV, check the first line has column names, and try again."
    )


def normalise_description(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip()).upper()


def parse_csv(text: str, flip_sign: bool = False, use_category_column: bool = False) -> ParseResult:
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    all_rows = [r for r in csv.reader(io.StringIO(text), dialect)]
    if not all_rows:
        raise ParseError("File is empty")

    h = _find_header(all_rows)
    headers = all_rows[h]
    used: set[int] = set()

    i_date = _pick(headers, DATE_HEADERS, used); used.add(i_date) if i_date is not None else None
    i_debit = _pick(headers, DEBIT_HEADERS, used)
    i_credit = _pick(headers, CREDIT_HEADERS, used | ({i_debit} if i_debit is not None else set()))
    split = i_debit is not None and i_credit is not None
    i_amount = None
    if split:
        used |= {i_debit, i_credit}
    else:
        i_amount = _pick(headers, AMOUNT_HEADERS, used)
        if i_amount is not None:
            used.add(i_amount)
    i_cat = _pick(headers, CATEGORY_HEADERS, used) if use_category_column else None
    if i_cat is not None:
        used.add(i_cat)
    i_desc = _pick(headers, DESC_HEADERS, used)

    if i_date is None or (not split and i_amount is None):
        raise ParseError(f"Need a date and an amount column; found headers: {', '.join(headers)}")
    if i_desc is None and i_cat is None:
        raise ParseError(f"Need a description column; found headers: {', '.join(headers)}")

    columns = {"date": headers[i_date]}
    if split:
        columns.update(debit=headers[i_debit], credit=headers[i_credit])
    else:
        columns["amount"] = headers[i_amount] + (" (sign flipped)" if flip_sign else "")
    if i_desc is not None:
        columns["description"] = headers[i_desc]
    if i_cat is not None:
        columns["category"] = headers[i_cat]

    def cell(row, i):
        return row[i].strip() if i is not None and i < len(row) else ""

    rows: list[Row] = []
    skipped: list[str] = []
    for raw in all_rows[h + 1:]:
        if not any(c.strip() for c in raw):
            continue
        try:
            d = parse_date(cell(raw, i_date))
            if split:
                debit = parse_amount(cell(raw, i_debit)) or 0
                credit = parse_amount(cell(raw, i_credit)) or 0
                amount = credit - abs(debit)
            else:
                amount = parse_amount(cell(raw, i_amount))
                if amount is None:
                    raise ParseError("no amount")
                if flip_sign:
                    amount = -amount
        except ParseError:
            skipped.append(",".join(raw)[:120])
            continue
        category = cell(raw, i_cat) or None
        desc = cell(raw, i_desc) or category or "(no description)"
        rows.append(Row(date=d, description=re.sub(r"\s+", " ", desc), amount=amount, category=category))

    assign_fingerprints(rows)
    return ParseResult(rows=rows, columns=columns, skipped_lines=skipped)


def assign_fingerprints(rows: list[Row]) -> None:
    """Stable ID per transaction so overlapping weekly exports don't double-import.

    Identical (date, amount, description) rows inside one file — e.g. two £2.50 bus
    fares on the same day — get an occurrence index so both are kept.
    """
    seen: Counter = Counter()
    for r in rows:
        key = (r.date.isoformat(), r.amount, normalise_description(r.description))
        seen[key] += 1
        raw = "|".join(map(str, key)) + f"|{seen[key]}"
        r.fingerprint = hashlib.sha1(raw.encode()).hexdigest()
