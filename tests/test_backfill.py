"""WP 3.1: Kite backfill and lockbox sealing. A fake client; no network, tmp_path only."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from pi.config import load_one
from pi.research import backfill, harness, lockbox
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
    assert len(sleeps) == len(client.calls) == 2
    assert all(s >= 0.5 for s in sleeps)


def test_retry_then_success(project):
    client = two_symbols()
    client.fail = {1: 2}
    report, sleeps = run(project, client)
    assert report.symbols_ok == ("AAA", "BBB") and report.symbols_failed == ()
    assert len([c for c in client.calls if c[0] == 1]) == 3
    assert len(sleeps) == len(client.calls) + 2  # two backoffs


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


def test_seal_files_hash_and_second_backfill_raises(project):
    start, mid, end = date(2023, 1, 2), date(2025, 6, 2), date(2026, 1, 2)
    client = FakeKite({1: [candle(start), candle(mid), candle(end)]})
    report, _ = run(project, client, symbols=("AAA",), start=start, end=end)

    years = load_one("gate_spec", project / "config").model.lockbox.years
    assert report.lockbox_start == date(end.year - years, end.month, end.day)
    box = lockbox.lockbox_dir(project / "data") / "kite_daily"
    names = {p.name for p in box.iterdir()}
    assert f"{end}__v001.parquet" in names
    assert f"{start}__v001.parquet" not in names  # older than the lockbox start

    con = harness.open_research_db(project)
    seal = lockbox.current_seal(con)
    con.close()
    assert seal is not None and seal.start == report.lockbox_start
    assert seal.content_hash == report.content_hash

    # The hash is a pure function of the sealed files: recomputing it gives the same value.
    pairs = [(p.name, hashlib.sha256(p.read_bytes()).hexdigest()) for p in box.iterdir()]
    assert backfill.content_hash_of(pairs) == report.content_hash
    assert backfill.content_hash_of(pairs[::-1]) == report.content_hash

    with pytest.raises(RuntimeError, match="already sealed"):
        run(project, client, symbols=("AAA",), start=start, end=end)


def test_kiteconnect_not_imported_at_module_import():
    code = "import sys, pi.research.backfill; assert 'kiteconnect' not in sys.modules"
    subprocess.run([sys.executable, "-c", code], check=True, cwd=ROOT)
