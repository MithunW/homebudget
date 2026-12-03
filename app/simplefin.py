"""Minimal SimpleFIN client (https://www.simplefin.org/protocol.html), stdlib only.

SimpleFIN is a tiny read-only bank-data protocol. UK open banking bridges such as
Synci and Lunch Flow expose it, so this one client works with either — swapping
provider means pasting a new setup token, not changing code.

Flow: setup token (base64 of a claim URL) --POST--> access URL with basic-auth
credentials --GET /accounts--> accounts + transactions as JSON.
"""
from __future__ import annotations

import base64
import binascii
import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from .parsers import ParseError, Row, parse_amount

try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo("Europe/London")
except Exception:  # tzdata missing
    LOCAL_TZ = timezone.utc

USER_AGENT = "homebudget/1.0 (+self-hosted)"


class SimpleFINError(Exception):
    pass


@dataclass
class RemoteAccount:
    id: str
    name: str
    conn_name: str
    currency: str
    balance: int | None  # pence
    balance_date: str | None
    transactions: list[dict] = field(default_factory=list)


def _check_url(url: str) -> urllib.parse.SplitResult:
    parts = urllib.parse.urlsplit(url)
    local = parts.hostname in ("127.0.0.1", "localhost")
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        raise SimpleFINError("Refusing a non-HTTPS SimpleFIN URL.")
    if not parts.hostname:
        raise SimpleFINError("That URL has no host.")
    return parts


def decode_setup_token(token: str) -> str:
    token = "".join(token.split())
    try:
        url = base64.b64decode(token + "=" * (-len(token) % 4), validate=False).decode("utf-8").strip()
    except (binascii.Error, UnicodeDecodeError):
        url = ""
    if not url.startswith(("https://", "http://")):
        raise SimpleFINError("That doesn't look like a SimpleFIN setup token — it should be one long string of letters and digits.")
    return url


def claim(setup_token: str, timeout: float = 30) -> str:
    """Exchange a one-time setup token for a long-lived access URL."""
    claim_url = decode_setup_token(setup_token)
    _check_url(claim_url)
    req = urllib.request.Request(claim_url, data=b"", method="POST",
                                 headers={"User-Agent": USER_AGENT, "Content-Length": "0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            access_url = resp.read().decode("utf-8").strip()
    except urllib.error.HTTPError as e:
        if e.code == 403:
            raise SimpleFINError(
                "The provider rejected this token: it was already used or doesn't exist. If you didn't use it "
                "yourself, revoke it at the provider and create a new one.")
        raise SimpleFINError(f"Claiming the token failed (HTTP {e.code}).")
    except urllib.error.URLError as e:
        raise SimpleFINError(f"Couldn't reach the provider: {e.reason}")
    parts = _check_url(access_url)
    if not parts.username:
        raise SimpleFINError("The provider returned an unexpected access URL.")
    return access_url


def display_host(access_url: str) -> str:
    """Host only — never show the embedded credentials."""
    return urllib.parse.urlsplit(access_url).hostname or "?"


def fetch(access_url: str, start: date | None = None, end: date | None = None,
          balances_only: bool = False, account_ids: list[str] | None = None,
          timeout: float = 60) -> tuple[list[RemoteAccount], list[str]]:
    """GET /accounts. Returns (accounts, user-displayable error messages)."""
    p = _check_url(access_url)
    user = urllib.parse.unquote(p.username or "")
    password = urllib.parse.unquote(p.password or "")
    netloc = p.hostname + (f":{p.port}" if p.port else "")
    base = urllib.parse.urlunsplit((p.scheme, netloc, p.path.rstrip("/"), "", ""))

    params: list[tuple[str, str]] = []
    if start:
        params.append(("start-date", str(_epoch(start))))
    if end:
        params.append(("end-date", str(_epoch(end))))
    if balances_only:
        params.append(("balances-only", "1"))
    for aid in account_ids or []:
        params.append(("account", aid))
    url = base + "/accounts" + ("?" + urllib.parse.urlencode(params) if params else "")

    auth = base64.b64encode(f"{user}:{password}".encode()).decode()
    req = urllib.request.Request(url, headers={"Authorization": f"Basic {auth}", "Accept": "application/json",
                                               "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 402:
            raise SimpleFINError("The provider says payment is required — check your subscription.")
        if e.code == 403:
            raise SimpleFINError("Access was revoked or the credentials are no longer valid. Create a new setup "
                                 "token at the provider and add it again.")
        raise SimpleFINError(f"The provider returned HTTP {e.code}.")
    except urllib.error.URLError as e:
        raise SimpleFINError(f"Couldn't reach the provider: {e.reason}")
    except json.JSONDecodeError:
        raise SimpleFINError("The provider sent a response that isn't valid JSON.")
    return parse_account_set(data)


def parse_account_set(data: dict) -> tuple[list[RemoteAccount], list[str]]:
    # v2 uses errlist/connections; v1 uses errors/org. Accept both.
    errors = [e.get("msg") or e.get("code", "unknown error") for e in data.get("errlist") or [] if isinstance(e, dict)]
    errors += [str(e) for e in data.get("errors") or []]
    conn_names = {c.get("conn_id"): c.get("name") for c in data.get("connections") or [] if isinstance(c, dict)}

    accounts = []
    for a in data.get("accounts") or []:
        org = a.get("org") or {}
        conn_name = conn_names.get(a.get("conn_id")) or org.get("name") or org.get("domain") or ""
        try:
            balance = parse_amount(str(a.get("balance", "")))
        except ParseError:
            balance = None
        bdate = a.get("balance-date")
        accounts.append(RemoteAccount(
            id=str(a["id"]), name=a.get("name") or str(a["id"]), conn_name=conn_name,
            currency=a.get("currency") or "", balance=balance,
            balance_date=_to_date(bdate).isoformat() if bdate else None,
            transactions=list(a.get("transactions") or []),
        ))
    return accounts, errors


def to_rows(account: RemoteAccount, flip_sign: bool = False, include_pending: bool = False) -> list[Row]:
    """Convert SimpleFIN transactions to our Row type. Fingerprint = provider's stable id."""
    rows = []
    for t in account.transactions:
        if (t.get("pending") or not t.get("posted")) and not include_pending:
            continue  # pending amounts/ids can change; take them once they post
        ts = t.get("transacted_at") or t.get("posted")
        try:
            amount = parse_amount(str(t.get("amount", "")))
        except ParseError:
            continue
        if amount is None or not ts:
            continue
        desc = (t.get("description") or t.get("payee") or t.get("memo") or "(no description)").strip()
        rows.append(Row(date=_to_date(ts), description=" ".join(desc.split()),
                        amount=-amount if flip_sign else amount,
                        fingerprint=f"sfin:{t.get('id')}"))
    return rows


def _epoch(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=LOCAL_TZ).timestamp())


def _to_date(ts) -> date:
    return datetime.fromtimestamp(int(ts), tz=LOCAL_TZ).date()
