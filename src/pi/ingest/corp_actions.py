"""WP B3 (1.6): NSE corporate-actions CSV reader and PURPOSE classifier.

**Provisional:** written from NSE's published export layout (SYMBOL, COMPANY NAME, SERIES,
PURPOSE, FACE VALUE, EX-DATE, RECORD DATE, ...), before a real file was available. Strict:
missing columns, bad dates or an impossible ratio raise `ParseError`. The classifier never
guesses a ratio: text it does not recognise becomes `other`.

Ratios follow pi.store.raw `corp_actions`: new:old shares. Bonus 1:1 -> (1, 1); face-value
split 10 -> 2 -> (5, 1).
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from fractions import Fraction

import polars as pl

from pi.ingest.parsers import Parsed, ParseError, _text
from pi.store.raw import SOURCES

FMT = "corp_actions_csv"
_REQUIRED = ["symbol", "series", "purpose", "exdate", "recorddate"]


@dataclass(frozen=True)
class ActionPart:
    action_type: str  # split | bonus | dividend | rights | buyback | demerger | other
    ratio_new: int | None = None
    ratio_old: int | None = None
    amount: float | None = None


# ------------------------------------------------------------------------- classifier

# Combined purposes: "A And B", "A & B", "A / B". A "/" in "Rs 10/-" is not a separator.
_SEPARATOR = re.compile(r"\s+and\s+|\s*&\s*|\s*/(?!\s*-)\s*", re.IGNORECASE)
_NUM = r"(\d+(?:\.\d+)?)"
_CUR = r"(?:rs\.?|re\.?|inr|₹)"
_SPLIT = re.compile(r"split|sub[\s-]*division|sub[\s-]*divide|consolidation", re.IGNORECASE)
_FACE_VALUES = re.compile(rf"from\s+{_CUR}?\s*{_NUM}\D*?to\s+{_CUR}?\s*{_NUM}", re.IGNORECASE)
_BONUS = re.compile(r"bonus\D*?(\d+)\s*:\s*(\d+)", re.IGNORECASE)
_AMOUNT = re.compile(rf"{_CUR}\s*-?\s*{_NUM}", re.IGNORECASE)


def _split_part(segment: str) -> ActionPart:
    m = _FACE_VALUES.search(segment)
    if not m:
        return ActionPart("other")  # a split with no readable face values: never guess
    old_fv, new_fv = Fraction(m.group(1)), Fraction(m.group(2))
    if old_fv <= 0 or new_fv <= 0 or old_fv == new_fv:
        return ActionPart("other")
    ratio = old_fv / new_fv  # new shares per old share; < 1 for a consolidation
    return ActionPart("split", ratio.numerator, ratio.denominator)


def _bonus_part(segment: str) -> ActionPart:
    m = _BONUS.search(segment)
    if not m:
        return ActionPart("other")
    new, old = int(m.group(1)), int(m.group(2))
    if new <= 0 or old <= 0:
        raise ParseError(f"bonus with a zero ratio: {segment!r}")
    return ActionPart("bonus", new, old)


def _classify_segment(segment: str) -> ActionPart:
    low = segment.lower()
    if _SPLIT.search(segment):
        return _split_part(segment)
    if "bonus" in low:
        return _bonus_part(segment)
    if "dividend" in low:
        m = _AMOUNT.search(segment)
        return ActionPart("dividend", amount=float(m.group(1)) if m else None)
    if re.search(r"\brights?\b", low):
        return ActionPart("rights")
    if re.search(r"buy[\s-]*back", low):
        return ActionPart("buyback")
    if "demerger" in low:
        return ActionPart("demerger")
    return ActionPart("other")


def classify(purpose: str) -> list[ActionPart]:
    """One `ActionPart` per action named in a PURPOSE text (several if combined)."""
    parts = [_classify_segment(s) for s in _SEPARATOR.split(purpose) if s.strip()]
    return parts or [ActionPart("other")]


# ----------------------------------------------------------------------------- reader


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.casefold())


def detect(first_line: str, head: str) -> bool:
    cols = {_norm(c) for c in first_line.split(",")}
    return {"symbol", "purpose", "exdate"} <= cols


def _list_date(filename: str) -> date:
    found = re.findall(r"(\d{2})-(\d{2})-(\d{4})", filename)
    if not found:
        raise ParseError(f"{FMT}: no dd-mm-yyyy list date in filename {filename!r}")
    if len(found) > 1 and not (
        len(found) == 2 and re.search(r"\d{4}\s*[-_ ]*to[-_ ]*\s*\d{2}-", filename, re.IGNORECASE)
    ):
        raise ParseError(f"{FMT}: ambiguous list date in filename {filename!r}")
    d, m, y = found[-1]  # a range export "A-to-B" is listed as of its end date
    try:
        return date(int(y), int(m), int(d))
    except ValueError as exc:
        raise ParseError(f"{FMT}: bad list date in filename {filename!r}") from exc


def _date(value: str | None, what: str) -> date | None:
    v = (value or "").strip()
    if v in ("", "-"):
        return None
    try:
        return datetime.strptime(v, "%d-%b-%Y").replace(tzinfo=UTC).date()
    except ValueError as exc:
        raise ParseError(f"{FMT}: bad {what} {v!r}") from exc


def parse(content: bytes, filename: str) -> Parsed:
    list_date = _list_date(filename)
    try:
        df = pl.read_csv(
            io.StringIO(_text(content)), infer_schema=False, truncate_ragged_lines=True
        )
    except pl.exceptions.PolarsError as exc:
        raise ParseError(f"{FMT}: not readable as CSV: {exc}") from exc
    df = df.rename({c: _norm(c) for c in df.columns})
    missing = [c for c in _REQUIRED if c not in df.columns]
    if missing:
        raise ParseError(f"{FMT}: missing columns {missing}; found {df.columns[:20]}")
    if df.height == 0:
        raise ParseError(f"{FMT}: no rows")

    rows: list[dict[str, object]] = []
    for r in df.iter_rows(named=True):
        symbol = (r["symbol"] or "").strip()
        purpose = (r["purpose"] or "").strip()
        if not symbol or not purpose:
            raise ParseError(f"{FMT}: row with blank symbol or purpose: {r}")
        ex_date, record_date = _date(r["exdate"], "EX-DATE"), _date(r["recorddate"], "RECORD DATE")
        for part in classify(purpose):
            rows.append(
                {
                    "list_date": list_date,
                    "symbol": symbol,
                    "series": (r["series"] or "").strip() or None,
                    "purpose": purpose,
                    "action_type": part.action_type,
                    "ex_date": ex_date,
                    "record_date": record_date,
                    "ratio_new": part.ratio_new,
                    "ratio_old": part.ratio_old,
                    "amount": part.amount,
                }
            )
    frame = pl.DataFrame(rows, schema=SOURCES["corp_actions"].columns)
    return Parsed("corp_actions", FMT, list_date, frame, content)
