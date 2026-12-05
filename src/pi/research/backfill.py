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

import functools
import hashlib
import json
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
from pi.research.lockbox import Seal
from pi.store.raw import RawStore

SOURCE = "kite_daily"
RETRIES = 3
BACKOFF_SECONDS = 1.0
REPORT_FILE = "backfill_report.json"
AUTH_ERRORS = frozenset({"TokenException", "PermissionException"})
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
    last_date: date
    survivorship_gap: bool = True
    survivorship_note: str = SURVIVORSHIP_NOTE

    @property
    def complete(self) -> bool:
        return not self.symbols_failed


def _chunks(start: date, end: date, chunk_days: int) -> list[tuple[date, date]]:
    out = []
    lo = start
    while lo <= end:
        hi = min(lo + timedelta(days=chunk_days - 1), end)
        out.append((lo, hi))
        lo = hi + timedelta(days=1)
    return out


class BackfillAborted(RuntimeError):
    """An authentication or permission error: retrying can't help, so the run stops."""


def is_auth_error(exc: Exception) -> bool:
    """kiteconnect's TokenException / PermissionException, matched by class name."""
    return any(c.__name__ in AUTH_ERRORS for c in type(exc).__mro__)


def _call(
    fn: Callable[[], Any],
    retries: int,
    sleep: Callable[[float], None],
    gap: float,
    auth: Callable[[Exception], bool],
) -> Any:
    for attempt in range(retries + 1):
        sleep(gap)
        try:
            return fn()
        except Exception as exc:
            if auth(exc):
                raise BackfillAborted(
                    f"authentication/permission error, stopping the backfill: {exc!r}. "
                    "Refresh the access token and re-run; completed days are skipped."
                ) from exc
            if attempt == retries:
                raise
            sleep(BACKOFF_SECONDS * 2**attempt)
    raise AssertionError("unreachable")


def _resolve(
    client: KiteLike,
    symbols: Sequence[str],
    sleep: Callable[[float], None],
    gap: float,
    auth: Callable[[Exception], bool],
) -> dict[str, int]:
    listing = _call(lambda: client.instruments("NSE"), 1, sleep, gap, auth)
    tokens = {
        str(i["tradingsymbol"]): int(i["instrument_token"])
        for i in listing
        if i.get("segment") == "NSE" and i.get("instrument_type") == "EQ"
    }
    return {s: tokens[s] for s in symbols if s in tokens}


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
    if h < lo or not (lo <= o <= h) or not (lo <= c <= h) or v < 0 or (sym, d) in seen:
        return None
    seen.add((sym, d))
    return d, sym, o, h, lo, c, v


def _write_report(root: Path, data: dict[str, Any]) -> None:
    path = root / "data" / REPORT_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True, default=str))


def _read_report(root: Path) -> dict[str, Any]:
    path = root / "data" / REPORT_FILE
    if not path.is_file():
        raise RuntimeError("no backfill report found; run the backfill before sealing")
    return json.loads(path.read_text())


def _merge_day(store: RawStore, d: date, part: pl.DataFrame, now: datetime) -> pl.DataFrame:
    """Re-runs add symbols to a day; the new version must keep the old symbols' rows."""
    old = store.as_of(SOURCE, now, d, d).select(list(_COLUMNS))
    if old.height == 0:
        return part
    return (
        pl.concat([old, part.select(list(_COLUMNS))])
        .unique(subset=["symbol"], keep="last", maintain_order=True)
        .sort("symbol")
    )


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
    auth_error: Callable[[Exception], bool] = is_auth_error,
) -> BackfillReport:
    """Download and write only; it never seals. Safe to re-run: identical days are skipped
    and new symbols are merged into existing days. An auth error stops the run
    (`BackfillAborted`) and is recorded in the report, which blocks `seal_lockbox`."""
    gap = 1.0 / calls_per_sec
    ok: list[str] = []
    failed: list[str] = []
    rows: list[tuple] = []
    bad = 0
    seen: set[tuple[str, date]] = set()
    unknown: tuple[str, ...] = ()
    try:
        tokens = _resolve(client, symbols, sleep, gap, auth_error)
        unknown = tuple(s for s in symbols if s not in tokens)
        for sym, token in tokens.items():
            try:
                fetched = []
                for lo, hi in _chunks(start, end, chunk_days):
                    fetch = functools.partial(client.historical_data, token, lo, hi, "day")
                    fetched += _call(fetch, RETRIES, sleep, gap, auth_error)
            except BackfillAborted:
                raise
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
    except BackfillAborted as exc:
        _write_report(
            root,
            {"complete": False, "aborted": str(exc), "symbols_failed": failed,
             "survivorship_gap": True, "survivorship_note": SURVIVORSHIP_NOTE,
             "written_at": now.isoformat()},
        )  # fmt: skip
        raise
    if not rows:
        raise RuntimeError("backfill produced no valid candles; nothing to write")

    frame = pl.DataFrame(rows, schema=_SCHEMA, orient="row").sort("trade_date", "symbol")
    store = RawStore(root / "data" / "raw")
    days_written = 0
    for (d,), part in frame.partition_by("trade_date", as_dict=True, maintain_order=True).items():
        assert isinstance(d, date)
        merged = _merge_day(store, d, part, now)
        sha = hashlib.sha256(merged.write_csv().encode()).hexdigest()
        written = store.write(
            SOURCE, d, merged, source_file_sha=sha, ingested_at=now, known_at_synthetic=True
        )
        days_written += written is not None
    last = frame["trade_date"].max()
    assert isinstance(last, date)
    report = BackfillReport(
        symbols_ok=tuple(ok),
        symbols_failed=tuple(failed),
        symbols_unknown=unknown,
        rows_written=frame.height,
        bad_candles=bad,
        days_written=days_written,
        last_date=last,
    )
    _write_report(
        root,
        {
            "complete": report.complete,
            "aborted": None,
            "symbols_ok": ok,
            "symbols_failed": failed,
            "symbols_unknown": list(unknown),
            "rows_written": report.rows_written,
            "bad_candles": bad,
            "days_written": days_written,
            "last_date": last.isoformat(),
            "survivorship_gap": True,
            "survivorship_note": SURVIVORSHIP_NOTE,
            "written_at": now.isoformat(),
        },
    )
    return report


def _years_before(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year - years)
    except ValueError:  # 29 Feb
        return d.replace(year=d.year - years, day=28)


def content_hash_of(pairs: Sequence[tuple[str, str]]) -> str:
    """SHA-256 over the sorted (file name, file sha256) pairs."""
    text = "\n".join(f"{name}:{sha}" for name, sha in sorted(pairs))
    return hashlib.sha256(text.encode()).hexdigest()


def _last_data_day(seal_dir: Path, fallback: date) -> date:
    days = [date.fromisoformat(p.name[:10]) for p in seal_dir.rglob("*.parquet")]
    return max(days, default=fallback)


def seal_lockbox(root: Path, now: datetime, force: bool = False) -> Seal:
    """Seal the last `gate_spec.lockbox.years` of kite_daily. Run it once, by hand, after
    reading the backfill report. Each seal gets its own new directory
    (data/lockbox/<start>/kite_daily/) which is hashed whole."""
    report = _read_report(root)
    if (report.get("symbols_failed") or report.get("aborted")) and not force:
        raise RuntimeError(
            f"the last backfill had failures (failed={report.get('symbols_failed')}, "
            f"aborted={report.get('aborted')}); fix and re-run it, or pass force=True"
        )
    spec = load_one("gate_spec", root / "config").model
    assert isinstance(spec, GateSpec)
    data_dir = root / "data"
    partitions = RawStore(data_dir / "raw").partitions(SOURCE)
    if not partitions:
        raise RuntimeError("no kite_daily data to seal")
    start = _years_before(partitions[-1], spec.lockbox.years)

    con = harness.open_research_db(root)
    try:
        previous = lockbox.current_seal(con)
        if previous is not None:
            if not previous.burned:
                raise RuntimeError("a lockbox is already sealed and unused; it can't be replaced")
            prev_dir = lockbox.lockbox_dir(data_dir) / previous.start.isoformat()
            last_seen = _last_data_day(prev_dir, previous.start)
            if start <= last_seen:
                raise RuntimeError(
                    f"a new lockbox must start after the burned one's last data day "
                    f"({last_seen}); got {start}. Wait for fresh data."
                )
        dest = lockbox.lockbox_dir(data_dir) / start.isoformat() / SOURCE
        if dest.exists() and any(dest.iterdir()):
            raise RuntimeError(f"{dest} is not empty; a seal directory is never reused")
        dest.mkdir(parents=True, exist_ok=True)
        for p in sorted((data_dir / "raw" / SOURCE).glob("year=*/*.parquet")):
            if date.fromisoformat(p.name[:10]) >= start:
                shutil.copy2(p, dest / p.name)
        content_hash = content_hash_of(
            [(p.name, hashlib.sha256(p.read_bytes()).hexdigest()) for p in dest.iterdir()]
        )
        seal = lockbox.record_seal(con, start, content_hash, now)
    finally:
        con.close()
    sealed = {"start": start.isoformat(), "content_hash": content_hash, "forced": force}
    _write_report(root, {**report, "sealed": sealed})
    return seal
