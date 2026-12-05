"""WP 3.1: the one-off Kite Connect history backfill, then the lockbox seal (§14).

`run_backfill` pulls daily candles for the given symbols through an injected client, writes
one `kite_daily` partition per trade date (`known_at_synthetic=True`: Kite gives no
knowledge time), and then seals the lockbox: the most recent `gate_spec.lockbox.years` years
are copied to data/lockbox/, hashed, and recorded with `lockbox.record_seal`.

Survivorship: Kite lists only current instruments, so delisted stocks are missing and any
backtest on this data is an upper bound. The report says so.

The real `kiteconnect` package is imported only inside `make_client`; tests use a fake.
"""

from __future__ import annotations

import hashlib
import math
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import polars as pl

from pi.config import GateSpec, load_one
from pi.research import harness, lockbox
from pi.store.raw import RawStore

SOURCE = "kite_daily"
RETRIES = 3
BACKOFF_SECONDS = 1.0
SURVIVORSHIP_NOTE = (
    "Kite lists only current instruments, so delisted stocks are missing from this history. "
    "Backtest results on it are an upper bound."
)
_COLUMNS = ("trade_date", "symbol", "open", "high", "low", "close", "volume")
_SCHEMA = dict(zip(_COLUMNS, [pl.Date, pl.String, *[pl.Float64] * 4, pl.Int64], strict=True))


class KiteLike(Protocol):
    def instruments(self, exchange: str) -> list[dict]: ...

    def historical_data(
        self, instrument_token: int, from_date: date, to_date: date, interval: str
    ) -> list[dict]: ...


def make_client(api_key: str, access_token: str) -> KiteLike:
    """The real client. Imported here so nothing else touches kiteconnect."""
    from kiteconnect import KiteConnect  # noqa: PLC0415

    kite = KiteConnect(api_key=api_key)
    kite.set_access_token(access_token)
    return kite  # type: ignore[return-value]


@dataclass(frozen=True)
class BackfillReport:
    symbols_ok: tuple[str, ...]
    symbols_failed: tuple[str, ...]
    symbols_unknown: tuple[str, ...]
    rows_written: int
    bad_candles: int
    days_written: int
    lockbox_start: date
    content_hash: str
    survivorship_gap: bool = True
    survivorship_note: str = SURVIVORSHIP_NOTE


def _chunks(start: date, end: date, chunk_days: int) -> list[tuple[date, date]]:
    out = []
    lo = start
    while lo <= end:
        hi = min(lo + timedelta(days=chunk_days - 1), end)
        out.append((lo, hi))
        lo = hi + timedelta(days=1)
    return out


def _resolve(client: KiteLike, symbols: Sequence[str]) -> dict[str, int]:
    tokens = {
        str(i["tradingsymbol"]): int(i["instrument_token"])
        for i in client.instruments("NSE")
        if i.get("segment") == "NSE" and i.get("instrument_type") == "EQ"
    }
    return {s: tokens[s] for s in symbols if s in tokens}


def _fetch(
    client: KiteLike,
    token: int,
    window: tuple[date, date],
    sleep: Callable[[float], None],
    gap: float,
) -> list[dict]:
    for attempt in range(RETRIES + 1):
        sleep(gap)
        try:
            return list(client.historical_data(token, window[0], window[1], "day"))
        except Exception:
            if attempt == RETRIES:
                raise
            sleep(BACKOFF_SECONDS * 2**attempt)
    raise AssertionError("unreachable")


def _as_date(v: Any) -> date:
    return v.date() if isinstance(v, datetime) else v


def _valid(sym: str, row: dict, seen: set[tuple[str, date]]) -> tuple | None:
    """A cleaned row tuple, or None for a bad candle (the first of a duplicate is kept)."""
    try:
        d = _as_date(row["date"])
        o, h, lo, c = (float(row[k]) for k in ("open", "high", "low", "close"))
        v = int(row["volume"])
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(p) and p > 0 for p in (o, h, lo, c)):
        return None
    if h < lo or v < 0 or (sym, d) in seen:
        return None
    seen.add((sym, d))
    return d, sym, o, h, lo, c, v


def _years_before(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year - years)
    except ValueError:  # 29 Feb
        return d.replace(year=d.year - years, day=28)


def _seal(root: Path, last: date, now: datetime) -> tuple[date, str]:
    spec = load_one("gate_spec", root / "config").model
    assert isinstance(spec, GateSpec)
    start = _years_before(last, spec.lockbox.years)
    data_dir = root / "data"
    dest = lockbox.lockbox_dir(data_dir) / SOURCE
    dest.mkdir(parents=True, exist_ok=True)
    pairs = []
    for p in sorted((data_dir / "raw" / SOURCE).glob("year=*/*.parquet")):
        if date.fromisoformat(p.name[:10]) < start:
            continue
        shutil.copy2(p, dest / p.name)
        pairs.append((p.name, hashlib.sha256(p.read_bytes()).hexdigest()))
    content_hash = content_hash_of(pairs)
    con = harness.open_research_db(root)
    try:
        lockbox.record_seal(con, start, content_hash, now)
    finally:
        con.close()
    return start, content_hash


def content_hash_of(pairs: Sequence[tuple[str, str]]) -> str:
    """SHA-256 over the sorted (file name, file sha256) pairs."""
    text = "\n".join(f"{name}:{sha}" for name, sha in sorted(pairs))
    return hashlib.sha256(text.encode()).hexdigest()


def run_backfill(
    root: Path,
    client: KiteLike,
    symbols: Sequence[str],
    start: date,
    end: date,
    now: datetime,
    sleep: Callable[[float], None] = time.sleep,
    chunk_days: int = 1900,
    calls_per_sec: float = 3.0,
) -> BackfillReport:
    # Fail before spending API calls if the lockbox can't be sealed again.
    con = harness.open_research_db(root)
    try:
        existing = lockbox.current_seal(con)
    finally:
        con.close()
    if existing is not None and not existing.burned:
        raise RuntimeError("a lockbox is already sealed and unused; it can't be replaced")

    tokens = _resolve(client, symbols)
    unknown = tuple(s for s in symbols if s not in tokens)
    gap = 1.0 / calls_per_sec
    ok: list[str] = []
    failed: list[str] = []
    rows: list[tuple] = []
    bad = 0
    seen: set[tuple[str, date]] = set()
    for sym, token in tokens.items():
        try:
            fetched = [
                r
                for window in _chunks(start, end, chunk_days)
                for r in _fetch(client, token, window, sleep, gap)
            ]
        except Exception:
            failed.append(sym)  # partial data for a failed symbol is discarded
            continue
        ok.append(sym)
        for r in fetched:
            cleaned = _valid(sym, r, seen)
            if cleaned is None:
                bad += 1
            else:
                rows.append(cleaned)
    if not rows:
        raise RuntimeError("backfill produced no valid candles; nothing to write or seal")

    frame = pl.DataFrame(rows, schema=_SCHEMA, orient="row").sort("trade_date", "symbol")
    store = RawStore(root / "data" / "raw")
    days_written = 0
    for (d,), part in frame.partition_by("trade_date", as_dict=True, maintain_order=True).items():
        assert isinstance(d, date)
        sha = hashlib.sha256(part.write_csv().encode()).hexdigest()
        written = store.write(
            SOURCE, d, part, source_file_sha=sha, ingested_at=now, known_at_synthetic=True
        )
        days_written += written is not None
    last = frame["trade_date"].max()
    assert isinstance(last, date)
    lockbox_start, content_hash = _seal(root, last, now)
    return BackfillReport(
        symbols_ok=tuple(ok),
        symbols_failed=tuple(failed),
        symbols_unknown=unknown,
        rows_written=frame.height,
        bad_candles=bad,
        days_written=days_written,
        lockbox_start=lockbox_start,
        content_hash=content_hash,
    )
