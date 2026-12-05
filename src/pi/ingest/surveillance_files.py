"""Readers for the exchange surveillance lists: ASM, GSM and ESM (WP B4 / 1.12).

**Provisional:** NSE's real layouts were not available when this was written. The reader
accepts a CSV with a symbol column, usually an ISIN column, and one or more stage columns
(aliases in `_STAGE_COLUMNS`), optionally preceded by title lines. Anything it cannot map
raises `ParseError`, so the inbox quarantines the file instead of storing a guess.

Each file is a full snapshot of one list, dated by `list_date`. Stage labels are mapped onto
the guard's canonical spelling (GSM-n, ESM-n, ASM-LT-n, ASM-ST-n).

Layering: pi.ingest must not import pi.guard, so the canonical pattern is repeated here;
tests/test_surveillance_files.py asserts it equals pi.guard.rules.STAGE.
"""

from __future__ import annotations

import csv
import re
from datetime import date
from pathlib import Path

import polars as pl

from pi.ingest.parsers import Parsed, ParseError, _text
from pi.store.raw import SOURCES

FMT = "surveillance_list"
CANONICAL_STAGE = r"^(GSM-[0-6]|ESM-[1-2]|ASM-LT-[1-4]|ASM-ST-[1-2])$"
_CANON = re.compile(CANONICAL_STAGE)
_ISIN = re.compile(r"^IN[A-Z0-9]{10}$")
_ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6}
_BLANK = {"", "-", "--", "NA", "N/A", "NIL", "NULL"}
_HEADER_SCAN_LINES = 30

# Normalised header (lower case, punctuation to single spaces) -> (list kind, ASM term).
_STAGE_COLUMNS: dict[str, tuple[str | None, str | None]] = {
    "stage": (None, None),
    "gsm stage": ("gsm", None),
    "esm stage": ("esm", None),
    "asm stage": ("asm", None),
    "long term asm stage": ("asm", "LT"),
    "lt asm stage": ("asm", "LT"),
    "ltasm stage": ("asm", "LT"),
    "long term asm": ("asm", "LT"),
    "short term asm stage": ("asm", "ST"),
    "st asm stage": ("asm", "ST"),
    "stasm stage": ("asm", "ST"),
    "short term asm": ("asm", "ST"),
}
_SYMBOL_COLUMNS = {"symbol", "security symbol", "scrip symbol", "nse symbol", "security"}
_ISIN_COLUMNS = {"isin", "isin no", "isin number", "isin code"}
_DATE_COLUMNS = {"date", "list date", "as on date"}

_MONTHS = {
    m: i
    for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1
    )
}
_DATE_RES = [
    (re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)"), lambda a, b, c: (a, b, c)),
    (re.compile(r"(?<!\d)(\d{2})[-/.](\d{2})[-/.](\d{4})(?!\d)"), lambda a, b, c: (c, b, a)),
    (
        re.compile(r"(?<!\d)(\d{1,2})[- ]([A-Za-z]{3})[a-z]*[- ](\d{4})(?!\d)"),
        lambda a, b, c: (c, _MONTHS.get(b.lower(), 0), a),
    ),
]
_COMPACT_DATE = re.compile(r"(?<!\d)(\d{2})(\d{2})(\d{4})(?!\d)")


def _norm(cell: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", cell.lower()).strip()


def _dates_in(text: str, compact: bool = False) -> set[date]:
    """Every date written in dd-mm-yyyy, yyyy-mm-dd or dd-Mon-yyyy form (and ddmmyyyy if
    `compact`). An explicit but impossible date (31-02-2026) raises."""
    found: set[date] = set()
    for rx, order in _DATE_RES:
        for m in rx.finditer(text):
            y, mo, d = order(*m.groups())
            try:
                found.add(date(int(y), int(mo), int(d)))
            except ValueError:
                raise ParseError(f"impossible date {m.group(0)!r}") from None
    if compact:
        for m in _COMPACT_DATE.finditer(text):
            try:
                found.add(date(int(m[3]), int(m[2]), int(m[1])))
            except ValueError:
                continue  # an 8-digit run that isn't a date, e.g. yyyymmdd
    return found


# --------------------------------------------------------------------------- layout


def _rows(text: str) -> list[list[str]]:
    return [[c.strip() for c in r] for r in csv.reader(text.splitlines())]


def _find_header(rows: list[list[str]]) -> int | None:
    for i, row in enumerate(rows[:_HEADER_SCAN_LINES]):
        names = {_norm(c) for c in row}
        if names & _SYMBOL_COLUMNS and names & _STAGE_COLUMNS.keys():
            return i
    return None


def detect(first_line: str, head: str) -> bool:
    """True if the leading lines hold a header with a symbol column and a stage column."""
    text = head if first_line in head else first_line + "\n" + head
    return _find_header(_rows(text)) is not None


# --------------------------------------------------------------------------- labels


def _scan_label(label: str) -> tuple[set[str], str | None, list[str]]:
    """(list kinds named, ASM term named, leftover tokens) for an exchange stage label."""
    tokens = re.sub(r"[^A-Z0-9]+", " ", label.upper()).split()
    kinds: set[str] = set()
    term: str | None = None
    rest: list[str] = []
    i = 0
    while i < len(tokens):
        t = tokens[i]
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        if t in ("LONG", "SHORT") and nxt == "TERM":
            term, i = ("LT" if t == "LONG" else "ST"), i + 1
        elif t in ("LONGTERM", "SHORTTERM", "LT", "ST", "LTASM", "STASM"):
            term = "LT" if t.startswith(("LONG", "LT")) else "ST"
            if t.endswith("ASM"):
                kinds.add("asm")
        elif t in ("ASM", "GSM", "ESM"):
            kinds.add(t.lower())
        elif t != "STAGE":
            rest.append(t.removeprefix("STAGE"))
        i += 1
    return kinds, term, rest


def _canonical_stage(
    label: str, kind: str, col_term: str | None, fallback_term: str | None = None
) -> str:
    kinds, label_term, rest = _scan_label(label)
    if kinds - {kind}:
        raise ParseError(f"stage label {label!r} names {sorted(kinds)}, but this is a {kind} list")
    if col_term and label_term and col_term != label_term:
        raise ParseError(f"stage label {label!r} contradicts its {col_term} column")
    term = col_term or label_term or (fallback_term if kind == "asm" else None)
    if len(rest) != 1:
        raise ParseError(f"unmappable stage label {label!r}")
    if rest[0] in _ROMAN:
        n = _ROMAN[rest[0]]
    elif rest[0].isdigit():
        n = int(rest[0])
    else:
        raise ParseError(f"unmappable stage label {label!r}")
    if kind == "asm":
        if term is None:
            raise ParseError(f"ASM stage label {label!r} does not say long-term or short-term")
        stage = f"ASM-{term}-{n}"
    elif term is not None:
        raise ParseError(f"stage label {label!r} has a term but this is a {kind} list")
    else:
        stage = f"{kind.upper()}-{n}"
    if not _CANON.match(stage):
        raise ParseError(f"unmappable stage label {label!r} (would be {stage!r})")
    return stage


def _name_tokens(filename: str) -> set[str]:
    """Whole alphabetic tokens of the filename ('GSM20112026.csv' -> gsm, csv)."""
    return set(re.findall(r"[a-z]+", Path(filename).name.lower()))


def _file_term(title: str, filename: str) -> str | None:
    """ASM term from the title lines or the filename; raises if they conflict."""
    from_title = _scan_label(title)[1]
    from_name = _scan_label(" ".join(re.findall(r"[a-z]+", Path(filename).name.lower())))[1]
    if from_title and from_name and from_title != from_name:
        raise ParseError(f"title says {from_title} ASM but filename {filename!r} says {from_name}")
    return from_title or from_name


def _list_kind(evidence: set[str], filename: str) -> str:
    named = {k for k in ("asm", "gsm", "esm") if k in _name_tokens(filename)}
    if len(evidence) > 1:
        raise ParseError(f"ambiguous surveillance list: header/labels name {sorted(evidence)}")
    if evidence:
        kind = next(iter(evidence))
        if named and named != {kind}:
            raise ParseError(f"file says {kind} but filename {filename!r} says {sorted(named)}")
        return kind
    if len(named) != 1:
        raise ParseError(
            f"cannot tell which surveillance list this is (filename {filename!r} names "
            f"{sorted(named) or 'none'}, header and labels name none)"
        )
    return next(iter(named))


# --------------------------------------------------------------------------- parse


def _list_date(
    rows: list[list[str]], header: int, col: int | None, data: list[list[str]], filename: str
) -> date:
    if col is not None:
        found: set[date] = set()
        for r in data:
            if col < len(r) and r[col]:
                found |= _dates_in(r[col], compact=True)
        if len(found) == 1:
            return next(iter(found))
        # none or several (e.g. per-row inclusion dates): not the list date; fall back
    pre = _dates_in("\n".join(",".join(r) for r in rows[:header]))
    if len(pre) > 1:
        raise ParseError(f"several dates in the file header: {sorted(pre)}")
    if pre:
        return next(iter(pre))
    name = _dates_in(Path(filename).name, compact=True)
    if len(name) != 1:
        raise ParseError(
            f"no list date: none in the file or its header, and filename {filename!r} "
            f"holds {len(name)} (expected dd-mm-yyyy, ddmmyyyy or yyyy-mm-dd)"
        )
    return next(iter(name))


def parse(content: bytes, filename: str) -> Parsed | list[Parsed]:
    """One `Parsed`, or one per source when an ASM file holds both long- and short-term rows."""
    rows = _rows(_text(content))
    h = _find_header(rows)
    if h is None:
        raise ParseError("surveillance list: no header with a symbol column and a stage column")
    names = [_norm(c) for c in rows[h]]

    def one(options: set[str], what: str) -> int | None:
        idx = [i for i, n in enumerate(names) if n in options]
        if len(idx) > 1:
            raise ParseError(f"surveillance list: several {what} columns {rows[h]}")
        return idx[0] if idx else None

    sym_i = one(_SYMBOL_COLUMNS, "symbol")
    isin_i = one(_ISIN_COLUMNS, "ISIN")
    date_i = one(_DATE_COLUMNS, "date")
    stage_cols = [(i, _STAGE_COLUMNS[n]) for i, n in enumerate(names) if n in _STAGE_COLUMNS]
    if sym_i is None:  # unreachable: _find_header guarantees one
        raise ParseError("surveillance list: missing symbol column")
    data = [r for r in rows[h + 1 :] if any(r)]

    def cell(r: list[str], i: int) -> str:
        return r[i] if i < len(r) else ""

    evidence = {k for _, (k, _) in stage_cols if k}
    for r in data:
        for i, _ in stage_cols:
            if cell(r, i).upper() not in _BLANK:
                evidence |= _scan_label(cell(r, i))[0]
    kind = _list_kind(evidence, filename)
    list_date = _list_date(rows, h, date_i, data, filename)
    fallback = (
        _file_term("\n".join(" ".join(r) for r in rows[:h]), filename) if kind == "asm" else None
    )

    out: dict[tuple[str, str], str | None] = {}
    for r in data:
        symbol = cell(r, sym_i).upper()
        if symbol in _BLANK:
            raise ParseError(f"surveillance list: row without a symbol: {r}")
        isin = cell(r, isin_i).upper() if isin_i is not None else ""
        if isin in _BLANK:
            isin = ""
        elif not _ISIN.match(isin):
            raise ParseError(f"surveillance list: bad ISIN {isin!r} for {symbol}")
        labels = [(cell(r, i), t) for i, (_, t) in stage_cols if cell(r, i).upper() not in _BLANK]
        if not labels:
            raise ParseError(f"surveillance list: {symbol} has no stage")
        for label, term in labels:
            stage = _canonical_stage(label, kind, term, fallback)
            if (symbol, stage) in out:
                raise ParseError(f"surveillance list: duplicate ({symbol}, {stage})")
            out[(symbol, stage)] = isin or None
    if not out:
        raise ParseError("surveillance list: no data rows")

    def build(source: str, keys: list[tuple[str, str]]) -> Parsed:
        frame = pl.DataFrame(
            {
                "list_date": [list_date] * len(keys),
                "symbol": [sym for sym, _ in keys],
                "isin": [out[k] for k in keys],
                "stage": [st for _, st in keys],
            },
            schema=SOURCES[source].columns,
        )
        return Parsed(source, FMT, list_date, frame, content)

    keys = sorted(out)
    if kind != "asm":
        return build(f"surveillance_{kind}", keys)
    parts = [
        build(f"surveillance_asm_{t.lower()}", [k for k in keys if k[1].startswith(f"ASM-{t}-")])
        for t in ("LT", "ST")
        if any(k[1].startswith(f"ASM-{t}-") for k in keys)
    ]
    return parts[0] if len(parts) == 1 else parts
