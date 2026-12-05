"""CSV import (WP 1.7 fallback): our own templates in, ledger entries out.

Templates live in templates/. Lines starting with `#` and blank lines are ignored. All
parsing is strict: any problem raises TradeImportError naming the physical line, and nothing
is returned for a file with an error (no partial imports). Money is Decimal, parsed from the
string, never float. Unknown columns are rejected so a typo cannot silently change a default.

`charges_ex_stt` in the trades template are the allowable charges and **must exclude STT**
(STT goes only in `stt`, which is required and never enters cost; do not paste a broker total
into `charges_ex_stt`). Put `dp_charge` on one sell row per stock, demat and day; a BUY with a
dp_charge, or a SELL with a credit_date, raises rather than being dropped.
A blank `credit_date` on a BUY means the settlement date: T+2 trading days for trades before
27 Jan 2023, T+1 from then on (skipping weekends and holidays).
Opening-lot `cost` is the **total** lot cost (not per share), including allowable buy charges
and excluding STT.
"""

from __future__ import annotations

import csv
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from pi.ledger.book import Buy, Opening, Sell
from pi.ledger.reconcile import BrokerHolding
from pi.refdata.calendar import expected_trading_days

IsinLookup = Callable[[str], int | None]

TRADE_COLS = ["trade_date", "symbol", "isin", "side", "qty", "price", "charges_ex_stt", "stt"]
TRADE_COLS += ["dp_charge", "demat"]  # credit_date is optional
HOLDING_COLS = ["as_of", "isin", "symbol", "qty", "demat"]
OPENING_COLS = ["isin", "demat", "qty", "cost", "acquired", "entered"]


class TradeImportError(ValueError):
    """A template file has a problem; the message names the line."""


def _rows(
    src: str | Path, required: list[str], optional: tuple[str, ...] = ()
) -> list[tuple[int, dict[str, str]]]:
    if isinstance(src, Path) or ("\n" not in src and Path(src).is_file()):
        text = Path(src).read_text(encoding="utf-8-sig")
    else:
        text = src.removeprefix("﻿")
    lines = [
        (n, line)
        for n, line in enumerate(text.splitlines(), 1)
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not lines:
        raise TradeImportError("no header row")
    hn, hline = lines[0]
    header = [c.strip() for c in next(csv.reader([hline]))]
    missing = [c for c in required if c not in header]
    if missing:
        raise TradeImportError(f"line {hn}: missing required column(s) {', '.join(missing)}")
    unknown = [c for c in header if c not in required and c not in optional]
    if unknown:
        raise TradeImportError(f"line {hn}: unknown column(s) {', '.join(unknown)}")
    out = []
    for n, line in lines[1:]:
        cells = [c.strip() for c in next(csv.reader([line]))]
        if len(cells) != len(header):
            raise TradeImportError(f"line {n}: expected {len(header)} fields, got {len(cells)}")
        out.append((n, dict(zip(header, cells, strict=True))))
    return out


def _date(n: int, row: dict[str, str], col: str) -> date:
    try:
        return date.fromisoformat(row[col])
    except ValueError:
        raise TradeImportError(f"line {n}: bad {col} {row[col]!r}, expected YYYY-MM-DD") from None


def _int(n: int, row: dict[str, str], col: str) -> int:
    s = row[col]
    if not s.isascii() or not s.isdigit() or int(s) <= 0:
        raise TradeImportError(f"line {n}: {col} must be a positive whole number, got {s!r}")
    return int(s)


def _money(n: int, row: dict[str, str], col: str, *, positive: bool, blank_ok: bool = False):
    s = row[col]
    if not s and blank_ok:
        return Decimal(0)
    try:
        v = Decimal(s)
    except InvalidOperation:
        raise TradeImportError(f"line {n}: {col} is not a decimal number: {s!r}") from None
    if not v.is_finite() or v < 0 or (positive and v == 0):
        what = "greater than 0" if positive else "finite and not negative"
        raise TradeImportError(f"line {n}: {col} must be {what}, got {s!r}")
    return v


def _text(n: int, row: dict[str, str], col: str) -> str:
    if not row[col]:
        raise TradeImportError(f"line {n}: {col} is empty")
    return row[col]


def _security(n: int, row: dict[str, str], isin_to_id: IsinLookup) -> int:
    isin = _text(n, row, "isin")
    sid = isin_to_id(isin)
    if sid is None:
        raise TradeImportError(f"line {n}: unknown ISIN {isin!r}")
    return sid


T1_FROM = date(2023, 1, 27)  # equity settlement moved from T+2 to T+1 on this date


def _settlement_date(d: date, holidays: frozenset[date]) -> date | None:
    """T+2 (before 27 Jan 2023) or T+1 trading day after d; None if no trading day within 60d."""
    days = expected_trading_days(d + timedelta(days=1), d + timedelta(days=60), holidays)
    k = 1 if d >= T1_FROM else 2
    return days[k - 1] if len(days) >= k else None


def load_trades(
    path_or_text: str | Path, isin_to_id: IsinLookup, holidays: frozenset[date]
) -> list[Buy | Sell]:
    """Trades template to Buy and Sell entries, in file order."""
    out: list[Buy | Sell] = []
    for n, row in _rows(path_or_text, TRADE_COLS, ("credit_date",)):
        trade_date = _date(n, row, "trade_date")
        sid = _security(n, row, isin_to_id)
        side = row["side"].upper()
        if side not in ("BUY", "SELL"):
            raise TradeImportError(f"line {n}: side must be BUY or SELL, got {row['side']!r}")
        qty = _int(n, row, "qty")
        price = _money(n, row, "price", positive=True)
        charges = _money(n, row, "charges_ex_stt", positive=False)
        stt = _money(n, row, "stt", positive=False)
        dp = _money(n, row, "dp_charge", positive=False, blank_ok=True)
        demat = _text(n, row, "demat")
        if side == "SELL":
            if row.get("credit_date"):
                raise TradeImportError(f"line {n}: credit_date is not allowed on a SELL")
            out.append(Sell(sid, demat, trade_date, qty, price, charges, dp, stt))
            continue
        if dp:
            raise TradeImportError(f"line {n}: dp_charge belongs on a SELL, not a BUY")
        if row.get("credit_date"):
            credit = _date(n, row, "credit_date")
            if credit < trade_date:
                raise TradeImportError(f"line {n}: credit_date {credit} is before trade_date")
        else:
            credit = _settlement_date(trade_date, holidays)
            if credit is None:
                raise TradeImportError(
                    f"line {n}: no trading day after {trade_date}; check holidays"
                )
        out.append(Buy(sid, demat, trade_date, qty, price, charges, credit, stt))
    return out


def load_holdings(path_or_text: str | Path, isin_to_id: IsinLookup) -> list[BrokerHolding]:
    """Holdings template to BrokerHolding rows."""
    out = []
    for n, row in _rows(path_or_text, HOLDING_COLS):
        as_of = _date(n, row, "as_of")
        sid = _security(n, row, isin_to_id)
        out.append(BrokerHolding(sid, _text(n, row, "demat"), _int(n, row, "qty"), as_of))
    return out


def load_opening(path_or_text: str | Path, isin_to_id: IsinLookup) -> list[Opening]:
    """Opening-lots template to Opening entries."""
    out = []
    for n, row in _rows(path_or_text, OPENING_COLS):
        sid = _security(n, row, isin_to_id)
        acquired = _date(n, row, "acquired")
        entered = _date(n, row, "entered")
        if entered < acquired:
            raise TradeImportError(f"line {n}: entered {entered} is before acquired {acquired}")
        cost = _money(n, row, "cost", positive=False)
        out.append(
            Opening(sid, _text(n, row, "demat"), _int(n, row, "qty"), cost, acquired, entered)
        )
    return out
