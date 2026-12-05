"""Parsers for NSE daily files (WP 1.2). Each maps one exchange format onto a canonical
raw schema in pi.store.raw.SOURCES.

**Provisional:** written from NSE's published layouts, before any real file was available.
Every parser is strict. A missing column, a second trade date, an impossible price or a
suspiciously short file raises `ParseError`, so the inbox sends the file to quarantine with
the reason instead of storing a guess. When real files arrive, tests/test_golden_files.py
parses every file placed in tests/fixtures/ and shows what, if anything, differs.

Formats:
- UDiFF CM bhavcopy (from 8 Jul 2024): BhavCopy_NSE_CM_0_0_0_YYYYMMDD_F_0000.csv
- Legacy CM bhavcopy (before 8 Jul 2024): cmDDMONYYYYbhav.csv
- Security-wise delivery position: MTO_DDMMYYYY.DAT
Files may be zipped (one member).
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import polars as pl

from pi.store.raw import SOURCES

# A full trading day has about 2,000-2,500 equity rows. Fewer than this means a truncated
# or wrong file. Tests pass a lower floor for their small synthetic files.
MIN_ROWS = 1000


class ParseError(ValueError):
    """The file isn't a valid NSE file of the expected kind; quarantine it."""


@dataclass(frozen=True)
class Parsed:
    source: str  # key into pi.store.raw.SOURCES
    fmt: str  # udiff_bhavcopy | legacy_bhavcopy | mto_delivery
    trade_date: date
    frame: pl.DataFrame
    content: bytes  # the decompressed file bytes; their SHA-256 identifies the version


def read_bytes(path: Path) -> bytes:
    """File contents, unzipped if the file is a zip archive with exactly one member."""
    raw = path.read_bytes()
    if raw[:4] != b"PK\x03\x04":
        return raw
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        members = [m for m in zf.namelist() if not m.endswith("/")]
        if len(members) != 1:
            raise ParseError(f"zip must contain exactly one file, found {len(members)}")
        return zf.read(members[0])


def _text(content: bytes) -> str:
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return content.decode("latin-1")


def _csv(text: str) -> pl.DataFrame:
    try:
        df = pl.read_csv(io.StringIO(text), infer_schema=False, truncate_ragged_lines=True)
    except pl.exceptions.PolarsError as exc:
        raise ParseError(f"not readable as CSV: {exc}") from exc
    df = df.rename({c: c.strip() for c in df.columns})
    return df.select([c for c in df.columns if c and not c.startswith("_duplicated")])


def _require(df: pl.DataFrame, columns: list[str], fmt: str) -> None:
    missing = [c for c in columns if c not in df.columns]
    if missing:
        raise ParseError(f"{fmt}: missing columns {missing}; found {df.columns[:20]}")


def _num(col: str, dtype: pl.DataType) -> pl.Expr:
    return pl.col(col).str.strip_chars().str.replace_all(",", "").cast(dtype, strict=True)


def _check_prices(df: pl.DataFrame, fmt: str) -> None:
    traded = df.filter(pl.col("volume") > 0)
    bad = traded.filter(
        (pl.col("low") <= 0)
        | (pl.col("high") < pl.col("low"))
        | (pl.col("close") < pl.col("low"))
        | (pl.col("close") > pl.col("high"))
        | (pl.col("open") < pl.col("low"))
        | (pl.col("open") > pl.col("high"))
    )
    if bad.height:
        sample = bad.select("symbol", "series").head(3).rows()
        raise ParseError(f"{fmt}: {bad.height} rows with impossible prices, e.g. {sample}")


def _one_date(dates: pl.Series, fmt: str) -> date:
    unique = dates.drop_nulls().unique().to_list()
    if len(unique) != 1:
        raise ParseError(f"{fmt}: expected one trade date, found {sorted(unique)[:5]}")
    return unique[0]


def _check_rows(df: pl.DataFrame, fmt: str, min_rows: int) -> None:
    if df.height < min_rows:
        raise ParseError(f"{fmt}: only {df.height} rows; a full day has over {min_rows}")


def _canonical(source: str, df: pl.DataFrame) -> pl.DataFrame:
    return df.select([pl.col(c).cast(t) for c, t in SOURCES[source].columns.items()])


# --------------------------------------------------------------------------- bhavcopy

UDIFF_COLUMNS = [
    "TradDt", "Sgmt", "ISIN", "TckrSymb", "SctySrs", "OpnPric", "HghPric", "LwPric",
    "ClsPric", "PrvsClsgPric", "TtlTradgVol", "TtlTrfVal", "TtlNbOfTxsExctd",
]  # fmt: skip
LEGACY_COLUMNS = [
    "SYMBOL", "SERIES", "OPEN", "HIGH", "LOW", "CLOSE", "PREVCLOSE", "TOTTRDQTY",
    "TOTTRDVAL", "TIMESTAMP", "TOTALTRADES", "ISIN",
]  # fmt: skip


def parse_udiff(content: bytes, min_rows: int = MIN_ROWS) -> Parsed:
    fmt = "udiff_bhavcopy"
    df = _csv(_text(content))
    _require(df, UDIFF_COLUMNS, fmt)
    df = df.filter(pl.col("Sgmt").str.strip_chars() == "CM")
    try:
        out = df.select(
            pl.col("TradDt").str.strip_chars().str.to_date("%Y-%m-%d").alias("trade_date"),
            pl.col("ISIN").str.strip_chars().alias("isin"),
            pl.col("TckrSymb").str.strip_chars().alias("symbol"),
            pl.col("SctySrs").str.strip_chars().alias("series"),
            _num("OpnPric", pl.Float64()).alias("open"),
            _num("HghPric", pl.Float64()).alias("high"),
            _num("LwPric", pl.Float64()).alias("low"),
            _num("ClsPric", pl.Float64()).alias("close"),
            _num("PrvsClsgPric", pl.Float64()).alias("prev_close"),
            _num("TtlTradgVol", pl.Float64()).cast(pl.Int64()).alias("volume"),
            _num("TtlTrfVal", pl.Float64()).alias("value"),
            _num("TtlNbOfTxsExctd", pl.Float64()).cast(pl.Int64()).alias("trades"),
        )
    except pl.exceptions.PolarsError as exc:
        raise ParseError(f"{fmt}: bad value: {exc}") from exc
    return _finish("bhavcopy", fmt, out, content, min_rows)


def parse_legacy(content: bytes, min_rows: int = MIN_ROWS) -> Parsed:
    fmt = "legacy_bhavcopy"
    df = _csv(_text(content))
    _require(df, LEGACY_COLUMNS, fmt)
    try:
        out = df.select(
            pl.col("TIMESTAMP").str.strip_chars().str.to_titlecase()
            .str.to_date("%d-%b-%Y").alias("trade_date"),
            pl.col("ISIN").str.strip_chars().alias("isin"),
            pl.col("SYMBOL").str.strip_chars().alias("symbol"),
            pl.col("SERIES").str.strip_chars().alias("series"),
            _num("OPEN", pl.Float64()).alias("open"),
            _num("HIGH", pl.Float64()).alias("high"),
            _num("LOW", pl.Float64()).alias("low"),
            _num("CLOSE", pl.Float64()).alias("close"),
            _num("PREVCLOSE", pl.Float64()).alias("prev_close"),
            _num("TOTTRDQTY", pl.Float64()).cast(pl.Int64()).alias("volume"),
            _num("TOTTRDVAL", pl.Float64()).alias("value"),
            _num("TOTALTRADES", pl.Float64()).cast(pl.Int64()).alias("trades"),
        )  # fmt: skip
    except pl.exceptions.PolarsError as exc:
        raise ParseError(f"{fmt}: bad value: {exc}") from exc
    return _finish("bhavcopy", fmt, out, content, min_rows)


def _finish(source: str, fmt: str, out: pl.DataFrame, content: bytes, min_rows: int) -> Parsed:
    out = out.filter(pl.col("isin").is_not_null() & (pl.col("isin") != ""))
    _check_rows(out, fmt, min_rows)
    d = _one_date(out.get_column("trade_date"), fmt)
    if source == "bhavcopy":
        _check_prices(out, fmt)
        dupes = out.group_by("isin", "series").len().filter(pl.col("len") > 1)
        if dupes.height:
            raise ParseError(f"{fmt}: duplicate (ISIN, series) rows, e.g. {dupes.head(3).rows()}")
    return Parsed(source, fmt, d, _canonical(source, out), content)


# --------------------------------------------------------------------------- delivery (MTO)

_MTO_DATE = re.compile(r"Trade Date\s*<\s*(\d{2}-[A-Za-z]{3}-\d{4})\s*>")
_MTO_HEADER_DATE = re.compile(r"^10,MTO,(\d{8})\b")


def parse_mto(content: bytes, min_rows: int = MIN_ROWS) -> Parsed:
    """Security-wise delivery position. Data rows are record type 20:
    20,<sr no>,<symbol>,<series>,<qty traded>,<deliverable qty>,<% deliverable>.
    The header lines carry the trade date; both forms, when present, must agree."""
    fmt = "mto_delivery"
    text = _text(content)
    dates: set[date] = set()
    rows: list[tuple] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if m := _MTO_DATE.search(line):
            dates.add(datetime.strptime(m.group(1).title(), "%d-%b-%Y").date())  # noqa: DTZ007
        if m := _MTO_HEADER_DATE.match(line):
            dates.add(datetime.strptime(m.group(1), "%d%m%Y").date())  # noqa: DTZ007
        if not line.startswith("20,"):
            continue
        fields = [f.strip() for f in line.split(",")]
        if len(fields) != 7:
            raise ParseError(f"{fmt}: line {line_no} has {len(fields)} fields, expected 7")
        try:
            traded, deliv = int(fields[4]), int(fields[5])
            pct = float(fields[6]) if fields[6] not in ("", "-") else None
        except ValueError as exc:
            raise ParseError(f"{fmt}: line {line_no}: {exc}") from exc
        if deliv > traded or traded < 0 or deliv < 0:
            raise ParseError(f"{fmt}: line {line_no}: deliverable {deliv} > traded {traded}")
        rows.append((fields[2], fields[3], traded, deliv, pct))
    if len(dates) != 1:
        raise ParseError(f"{fmt}: expected one trade date in the header, found {sorted(dates)}")
    d = dates.pop()
    if len(rows) < min_rows:
        raise ParseError(f"{fmt}: only {len(rows)} rows; a full day has over {min_rows}")
    df = pl.DataFrame(
        rows,
        schema={"symbol": pl.String, "series": pl.String, "traded_qty": pl.Int64,
                "deliv_qty": pl.Int64, "deliv_pct": pl.Float64},
        orient="row",
    ).with_columns(pl.lit(d).alias("trade_date"))  # fmt: skip
    dupes = df.group_by("symbol", "series").len().filter(pl.col("len") > 1)
    if dupes.height:
        raise ParseError(f"{fmt}: duplicate (symbol, series) rows, e.g. {dupes.head(3).rows()}")
    return Parsed("delivery", fmt, d, _canonical("delivery", df), content)


# --------------------------------------------------------------------------- detection


def parse_file(path: Path, min_rows: int = MIN_ROWS) -> Parsed | list[Parsed]:
    """Detect the format from the file's contents (never trust the name alone) and parse.

    The daily exchange files are checked first; then the Track B readers (NIFTY 500 index
    history, corporate actions, surveillance lists), each with its own `detect`. Exactly
    one reader may claim a file: two claims is an error, not a guess."""
    from pi.ingest import corp_actions, index_files, surveillance_files  # avoid import cycle

    content = read_bytes(path)
    head = _text(content[:4096])
    first = head.splitlines()[0] if head.strip() else ""
    if "TradDt" in first and "TckrSymb" in first:
        return parse_udiff(content, min_rows)
    if first.lstrip().startswith("SYMBOL") and "TIMESTAMP" in first:
        return parse_legacy(content, min_rows)
    if "Security Wise Delivery Position" in head or _MTO_HEADER_DATE.search(head):
        return parse_mto(content, min_rows)
    claims = [m for m in (index_files, corp_actions, surveillance_files) if m.detect(first, head)]
    if len(claims) > 1:
        names = [m.__name__.rsplit(".", 1)[-1] for m in claims]
        raise ParseError(f"file matches more than one format {names}; rename or check it")
    if claims:
        return claims[0].parse(content, path.name)
    raise ParseError(f"unrecognised file format (first line: {first[:120]!r})")
