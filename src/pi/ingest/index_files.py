"""NIFTY 500 index file readers (WP B2): historical price and total-return (TRI) CSVs as
downloaded from niftyindices.com / NSE.

**Provisional:** written from the published layouts, before any real file was available.
Strict like pi.ingest.parsers: anything unexpected raises `ParseError` so the inbox
quarantines the file with the reason.

A download holds many days. `parse` returns one `Parsed` per date (source `nifty500_price`
or `nifty500_tri`); every `Parsed.content` is the whole file's bytes (the inbox handles that).
Only NIFTY 500 is accepted. The index name comes from an "Index Name" column, else from the
filename (the part before "_Historical", else before the first "_").
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime
from pathlib import Path

import polars as pl

from pi.ingest.parsers import Parsed, ParseError, _canonical, _csv, _text

INDEX = "nifty500"  # "NIFTY 500" after _norm

# Headers are normalised (trimmed, case-folded, everything except letters and digits removed)
# before lookup, so "Total Returns Index", "TotalReturnsIndex" and " total_returns_index "
# are all the same. Accepted aliases per canonical field (in normalised form):
ALIASES: dict[str, frozenset[str]] = {
    "date": frozenset({"date", "tradedate", "timestamp"}),
    "open": frozenset({"open", "openindexvalue", "openprice"}),
    "high": frozenset({"high", "highindexvalue", "highprice"}),
    "low": frozenset({"low", "lowindexvalue", "lowprice"}),
    "close": frozenset({"close", "closeindexvalue", "closeprice"}),
    "tri": frozenset({"totalreturnsindex", "totalreturnindex", "tri", "totalreturnsindexvalue"}),
    "index_name": frozenset({"indexname", "index"}),
}
_DATE_FORMATS = ("%d-%b-%Y", "%d %b %Y")
_BLANK = {"", "-"}


def _norm(header: str) -> str:
    return re.sub(r"[^a-z0-9]", "", header.strip().casefold())


def _field_of(norm: str) -> str | None:
    return next((f for f, names in ALIASES.items() if norm in names), None)


def detect(first_line: str, head: str) -> bool:
    """True if the header line has a date column plus a close or TRI column. Bhavcopy headers
    (TradDt / TIMESTAMP with SYMBOL) and MTO lines have no such pair. `head` is accepted for
    the common detect signature."""
    fields = {_field_of(_norm(h)) for h in first_line.split(",")}
    if "date" not in fields or not ({"close", "tri"} & fields):
        return False
    return "symbol" not in first_line.casefold()


def _index_name(filename: str) -> str | None:
    stem = Path(filename).stem
    if not stem:
        return None
    m = re.search(r"_historical", stem, re.IGNORECASE)
    return stem[: m.start()] if m else stem.split("_")[0]


def _date(text: str, line: int, fmt: str) -> date:
    t = text.strip().title()
    for f in _DATE_FORMATS:
        try:
            return datetime.strptime(t, f).date()  # noqa: DTZ007
        except ValueError:
            continue
    raise ParseError(f"{fmt}: row {line}: unrecognised date {text!r}")


def _float(text: str | None, label: str, line: int, fmt: str, *, optional: bool) -> float | None:
    t = (text or "").strip().replace(",", "")
    if optional and t in _BLANK:
        return None
    try:
        v = float(t)
    except ValueError:
        raise ParseError(f"{fmt}: row {line}: bad {label} {text!r}") from None
    if not math.isfinite(v):
        raise ParseError(f"{fmt}: row {line}: non-finite {label} {text!r}")
    return v


def parse(content: bytes, filename: str) -> list[Parsed]:
    df = _csv(_text(content))
    cols: dict[str, str] = {}  # canonical field -> original column name
    for original in df.columns:
        f = _field_of(_norm(original))
        if f is None:
            continue
        if f in cols:
            raise ParseError(f"index file: two columns map to {f!r}: {cols[f]!r}, {original!r}")
        cols[f] = original
    if "date" not in cols:
        raise ParseError(f"index file: no date column; found {df.columns[:12]}")
    if "close" in cols and "tri" in cols:
        raise ParseError("index file: has both a close and a total-returns column")
    if "close" in cols:
        source = "nifty500_price"
    elif "tri" in cols:
        source = "nifty500_tri"
    else:
        raise ParseError(f"index file: no close or total-returns column; found {df.columns[:12]}")
    fmt = source

    # The index: the column (every row) if present, else the filename. Must be NIFTY 500.
    if "index_name" in cols:
        names = {v.strip() for v in df.get_column(cols["index_name"]).fill_null("").to_list()}
    else:
        name = _index_name(filename)
        if name is None:
            raise ParseError(f"{fmt}: no index name (no Index Name column, no usable filename)")
        names = {name}
    bad = sorted(n for n in names if _norm(n) != INDEX)
    if bad:
        raise ParseError(f"{fmt}: unsupported index {bad[0]!r}; only NIFTY 500 is accepted")

    rows: list[tuple] = []
    seen: set[date] = set()
    for line, rec in enumerate(df.iter_rows(named=True), start=2):
        if not any((v or "").strip() for v in rec.values()):
            continue  # blank line
        d = _date(rec[cols["date"]] or "", line, fmt)
        if d in seen:
            raise ParseError(f"{fmt}: duplicate date {d}")
        seen.add(d)
        if source == "nifty500_tri":
            tri = _float(rec[cols["tri"]], "total returns index", line, fmt, optional=False)
            if tri <= 0:  # type: ignore[operator]
                raise ParseError(f"{fmt}: row {line}: total returns index {tri} must be > 0")
            rows.append((d, tri))
            continue
        o, h, lo = (
            _float(rec[cols[k]], k, line, fmt, optional=True) if k in cols else None
            for k in ("open", "high", "low")
        )
        c = _float(rec[cols["close"]], "close", line, fmt, optional=False)
        if c <= 0:  # type: ignore[operator]
            raise ParseError(f"{fmt}: row {line}: close {c} must be > 0")
        if h is not None and lo is not None:
            if h < lo:
                raise ParseError(f"{fmt}: row {line}: high {h} < low {lo}")
            for label, v in (("open", o), ("close", c)):
                if v is not None and not lo <= v <= h:
                    raise ParseError(f"{fmt}: row {line}: {label} {v} outside [{lo}, {h}]")
        rows.append((d, o, h, lo, c))
    if not rows:
        raise ParseError(f"{fmt}: no data rows")

    names_ = (
        ("trade_date", "tri")
        if source == "nifty500_tri"
        else ("trade_date", "open", "high", "low", "close")
    )
    schema = {k: pl.Date if k == "trade_date" else pl.Float64 for k in names_}
    out = []
    for row in sorted(rows, key=lambda r: r[0]):
        frame = _canonical(source, pl.DataFrame([row], schema=schema, orient="row"))
        out.append(Parsed(source, fmt, row[0], frame, content))
    return out
