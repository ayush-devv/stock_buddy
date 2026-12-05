"""WP 3.1: Kite backfill and lockbox sealing. A fake client; no network, tmp_path only."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from pi.config import load_one
from pi.refdata.calendar import expected_trading_days
from pi.research import backfill, harness, lockbox
from pi.research.loader import ResearchLoader
from pi.store.raw import RawStore

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
D0 = date(2026, 1, 5)


def inst(token: int, symbol: str, segment: str) -> dict:
    return {"instrument_token": token, "tradingsymbol": symbol, "segment": segment,
            "instrument_type": "EQ"}  # fmt: skip


class FakeKite:
    def __init__(self, data=None):
        self.data = data or {}
        self.fail: dict[int, int] = {}  # token -> number of failures left
        self.calls: list[tuple[int, date, date, str]] = []

    def instruments(self, exchange):
        assert exchange == "NSE"
        return [
            inst(1, "AAA", "NSE"),
            inst(2, "BBB", "NSE"),
            inst(3, "IDX", "INDICES"),
        ]

    def historical_data(self, instrument_token, from_date, to_date, interval):
        self.calls.append((instrument_token, from_date, to_date, interval))
        if self.fail.get(instrument_token, 0) > 0:
            self.fail[instrument_token] -= 1
            raise ConnectionError("boom")
        return self.data.get(instrument_token, [])


def candle(d: date, px: float = 100.0, **kw):
    row = {"date": datetime(d.year, d.month, d.day, tzinfo=UTC), "open": px, "high": px + 1,
           "low": px - 1, "close": px, "volume": 1000}  # fmt: skip
    return {**row, **kw}


def days(n: int = 3):
    return [D0 + timedelta(days=i) for i in range(n)]


def two_symbols(n: int = 3) -> FakeKite:
    return FakeKite({1: [candle(d) for d in days(n)], 2: [candle(d, 50.0) for d in days(n)]})


@pytest.fixture
def project(tmp_path: Path) -> Path:
    shutil.copytree(ROOT / "config", tmp_path / "config")
    return tmp_path


def run(project, client, symbols=("AAA", "BBB"), start=D0, end=D0 + timedelta(days=2), **kw):
    sleeps: list[float] = []
    kw.setdefault("sleep", sleeps.append)
    report = backfill.run_backfill(project, client, symbols, start, end, NOW, **kw)
    return report, sleeps


def test_chunking_4000_days_is_three_calls(project):
    client = FakeKite({1: [candle(D0)]})
    end = D0 + timedelta(days=3999)
    run(project, client, symbols=("AAA",), end=end)
    assert [(c[1], c[2], c[3]) for c in client.calls] == [
        (D0, D0 + timedelta(days=1899), "day"),
        (D0 + timedelta(days=1900), D0 + timedelta(days=3799), "day"),
        (D0 + timedelta(days=3800), end, "day"),
    ]


def test_rate_limit_spacing(project):
    client = two_symbols()
    _, sleeps = run(project, client, calls_per_sec=2.0)
    assert len(sleeps) == len(client.calls) + 1 == 3  # one throttle for instruments()
    assert all(s >= 0.5 for s in sleeps)


def test_retry_then_success(project):
    client = two_symbols()
    client.fail = {1: 2}
    report, sleeps = run(project, client)
    assert report.symbols_ok == ("AAA", "BBB") and report.symbols_failed == ()
    assert len([c for c in client.calls if c[0] == 1]) == 3
    assert len(sleeps) == len(client.calls) + 3  # instruments throttle + two backoffs


def test_retry_exhaustion_reports_failure(project):
    client = two_symbols()
    client.fail = {1: 99}
    report, _ = run(project, client)
    assert report.symbols_failed == ("AAA",) and report.symbols_ok == ("BBB",)
    assert len([c for c in client.calls if c[0] == 1]) == 4  # first try + 3 retries
    assert report.rows_written == 3


def test_unknown_symbol_is_reported_not_fatal(project):
    report, _ = run(project, two_symbols(), symbols=("AAA", "NOPE", "IDX"))
    assert report.symbols_unknown == ("NOPE", "IDX")  # IDX is not NSE EQ
    assert report.symbols_ok == ("AAA",)


def test_pivot_partitions_and_synthetic_known_at(project):
    report, _ = run(project, two_symbols())
    store = RawStore(project / "data" / "raw")
    assert store.partitions("kite_daily") == days()
    df = store.as_of("kite_daily", datetime(2100, 1, 1, tzinfo=UTC))
    assert df.height == 6 and report.rows_written == 6 and report.days_written == 3
    assert df.group_by("trade_date").len()["len"].to_list() == [2, 2, 2]
    assert df["known_at_synthetic"].all()
    assert report.survivorship_gap and "delisted" in report.survivorship_note


def test_bad_candles_dropped_and_counted(project):
    d = days()
    client = FakeKite(
        {
            1: [
                candle(d[0]),
                candle(d[1], high=90.0, low=99.0),  # high < low
                candle(d[2], open=0.0),  # non-positive price
                candle(d[0], px=101.0),  # duplicate (symbol, date)
            ],
            2: [candle(x, 50.0) for x in d],
        }
    )
    report, _ = run(project, client)
    assert report.bad_candles == 3 and report.rows_written == 4


def test_open_close_outside_range_is_bad(project):
    d = days()
    client = FakeKite({1: [candle(d[0], close=105.0), candle(d[1], open=98.0), candle(d[2])]})
    report, _ = run(project, client, symbols=("AAA",))
    assert report.bad_candles == 2 and report.rows_written == 1  # close > high; open < low


class TokenException(Exception):
    """Same class name as kiteconnect's, so the default predicate catches it."""


def test_auth_error_aborts_without_retry_and_blocks_seal(project):
    class Expired(FakeKite):
        def historical_data(self, instrument_token, from_date, to_date, interval):
            self.calls.append((instrument_token, from_date, to_date, interval))
            raise TokenException("token expired")

    client = Expired()
    with pytest.raises(backfill.BackfillAborted, match="authentication"):
        run(project, client)
    assert len(client.calls) == 1  # no retry, and BBB was never tried
    with pytest.raises(RuntimeError, match="failures"):
        backfill.seal_lockbox(project, NOW)


def test_instruments_gets_one_retry(project):
    class Flaky(FakeKite):
        n = 0

        def instruments(self, exchange):
            Flaky.n += 1
            if Flaky.n == 1:
                raise ConnectionError("blip")
            return super().instruments(exchange)

    client = Flaky(two_symbols().data)
    report, sleeps = run(project, client)
    assert report.symbols_ok == ("AAA", "BBB") and Flaky.n == 2
    assert all(s > 0 for s in sleeps)


def read_report(project: Path) -> dict:
    return json.loads((project / "data" / "backfill_report.json").read_text())


def test_failed_run_does_not_seal_and_rerun_fills_gap(project):
    client = two_symbols()
    client.fail = {1: 99}
    run(project, client)
    con = harness.open_research_db(project)
    assert lockbox.current_seal(con) is None  # run_backfill never seals
    con.close()
    rep = read_report(project)
    assert rep["symbols_failed"] == ["AAA"] and "delisted" in rep["survivorship_note"]
    with pytest.raises(RuntimeError, match="failures"):
        backfill.seal_lockbox(project, NOW)

    # Re-run for the failed symbol only: the day partitions keep BBB's rows (merged).
    client.fail = {}
    report, _ = run(project, client, symbols=("AAA",))
    assert report.complete and read_report(project)["symbols_failed"] == []
    store = RawStore(project / "data" / "raw")
    df = store.as_of("kite_daily", datetime(2100, 1, 1, tzinfo=UTC))
    assert df.group_by("trade_date").len()["len"].to_list() == [2, 2, 2]
    # Identical re-run is a no-op for the store.
    again, _ = run(project, client)
    assert again.days_written == 0


def test_force_seals_despite_failures(project):
    client = two_symbols()
    client.fail = {1: 99}
    run(project, client)
    seal = backfill.seal_lockbox(project, NOW, force=True)
    assert seal.start < D0 and read_report(project)["sealed"]["forced"] is True


def sealed_project(project):
    start, mid, end = date(2023, 1, 2), date(2025, 6, 2), date(2026, 1, 2)
    client = FakeKite({1: [candle(start), candle(mid), candle(end)]})
    run(project, client, symbols=("AAA",), start=start, end=end)
    return backfill.seal_lockbox(project, NOW), (start, end), client


def test_seal_files_hash_and_resealing_rules(project):
    seal, (start, end), client = sealed_project(project)
    years = load_one("gate_spec", project / "config").model.lockbox.years
    assert seal.start == date(end.year - years, end.month, end.day)
    box = lockbox.lockbox_dir(project / "data") / seal.start.isoformat() / "kite_daily"
    names = {p.name for p in box.iterdir()}
    assert f"{end}__v001.parquet" in names
    assert f"{start}__v001.parquet" not in names  # older than the lockbox start

    con = harness.open_research_db(project)
    current = lockbox.current_seal(con)
    assert current is not None and current.start == seal.start
    assert current.content_hash == seal.content_hash
    rep = read_report(project)
    assert rep["sealed"]["content_hash"] == seal.content_hash and rep["survivorship_gap"]

    # The hash is a pure function of the sealed files.
    pairs = [(p.name, hashlib.sha256(p.read_bytes()).hexdigest()) for p in box.iterdir()]
    assert backfill.content_hash_of(pairs) == seal.content_hash
    assert backfill.content_hash_of(pairs[::-1]) == seal.content_hash

    # An unburned seal can't be replaced; the backfill itself still runs (gap filling).
    with pytest.raises(RuntimeError, match="already sealed"):
        backfill.seal_lockbox(project, NOW)
    run(project, client, symbols=("AAA",), start=start, end=end)

    # Burned, but no new forward data: refused.
    con.execute("UPDATE lockbox_seal SET burned_at = ?", [NOW])
    with pytest.raises(RuntimeError, match="after the burned"):
        backfill.seal_lockbox(project, NOW + timedelta(days=1))

    # Fresh data far enough ahead: a new seal in its own new directory.
    later = date(end.year + years + 1, 1, 4)
    run(project, FakeKite({1: [candle(later)]}), symbols=("AAA",), start=later, end=later)
    new = backfill.seal_lockbox(project, NOW + timedelta(days=2))
    assert new.start > end and new.start != seal.start
    new_box = lockbox.lockbox_dir(project / "data") / new.start.isoformat() / "kite_daily"
    assert new_box != box and {p.name for p in box.iterdir()} == names  # old one untouched
    assert all(date.fromisoformat(p.name[:10]) >= new.start for p in new_box.iterdir())
    con.close()


def test_research_loader_refuses_lockbox_dates(project):
    seal, (start, end), _ = sealed_project(project)
    spec = load_one("gate_spec", project / "config").model
    trading = expected_trading_days(date(2023, 1, 1), date(2026, 3, 1), ())
    ld = ResearchLoader(RawStore(project / "data" / "raw"), trading, seal, spec)
    df = ld.frame("kite_daily", end=end)  # asks for the lockbox dates
    assert df.height > 0
    assert df["trade_date"].max() < seal.start
    assert (df["trade_date"] < seal.start).all() and end not in df["trade_date"].to_list()


def test_kiteconnect_not_imported_at_module_import():
    code = "import sys, pi.research.backfill; assert 'kiteconnect' not in sys.modules"
    subprocess.run([sys.executable, "-c", code], check=True, cwd=ROOT)
