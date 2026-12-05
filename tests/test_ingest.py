"""WP 1.2: NSE file parsers and the inbox, on synthetic files in the published layouts."""

from __future__ import annotations

import os
import shutil
from datetime import date, datetime
from pathlib import Path

import pytest

from pi import pipeline
from pi.ingest import parsers as p
from pi.ingest.inbox import process_inbox
from pi.store import db
from pi.store.clock import IST
from pi.store.raw import RawStore
from tests import nse_samples as s

ROOT = Path(__file__).resolve().parents[1]
D = date(2026, 11, 20)
NOW = datetime(2026, 11, 20, 19, tzinfo=IST)


def write(path: Path, content: bytes, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


# --------------------------------------------------------------------------- parsers


def test_udiff_maps_onto_the_canonical_schema(tmp_path: Path) -> None:
    out = p.parse_file(write(tmp_path / "BhavCopy_NSE_CM_0_0_0_20261120_F_0000.csv", s.udiff(D)), 1)
    assert (out.fmt, out.source, out.trade_date) == ("udiff_bhavcopy", "bhavcopy", D)
    row = out.frame.filter(out.frame["symbol"] == "AAA").row(0, named=True)
    assert row == {
        "trade_date": D, "isin": "INE000A01011", "symbol": "AAA", "series": "EQ",
        "open": 100.0, "high": 105.0, "low": 99.0, "close": 104.0, "prev_close": 100.0,
        "volume": 1000, "value": 104000.0, "trades": 100,
    }  # fmt: skip
    assert out.frame.height == 4


def test_udiff_keeps_only_the_cm_segment(tmp_path: Path) -> None:
    fo = (
        f"{D:%Y-%m-%d},{D:%Y-%m-%d},FO,NSE,IDF,1,,NIFTY,,,,,,NIFTY FUT,"
        "1,1,1,1,1,1,,1,1,1,1,1,1,F1,1,,,,,"
    )
    out = p.parse_udiff(s.udiff(D, extra_rows=[fo]), 1)
    assert "NIFTY" not in out.frame["symbol"].to_list()


def test_legacy_bhavcopy(tmp_path: Path) -> None:
    out = p.parse_file(write(tmp_path / "cm20NOV2023bhav.csv", s.legacy(date(2023, 11, 20))), 1)
    assert (out.fmt, out.trade_date, out.frame.height) == ("legacy_bhavcopy", date(2023, 11, 20), 4)
    assert out.frame.filter(out.frame["symbol"] == "BBB")["close"].to_list() == [49.0]


def test_mto_delivery(tmp_path: Path) -> None:
    out = p.parse_file(write(tmp_path / "MTO_20112026.DAT", s.mto(D)), 1)
    assert (out.fmt, out.source, out.trade_date) == ("mto_delivery", "delivery", D)
    row = out.frame.filter(out.frame["symbol"] == "BBB").row(0, named=True)
    assert row == {"trade_date": D, "symbol": "BBB", "series": "EQ", "traded_qty": 2000,
                   "deliv_qty": 1000, "deliv_pct": 50.0}  # fmt: skip


def test_zipped_and_plain_copies_are_the_same_file(tmp_path: Path) -> None:
    plain = p.parse_file(write(tmp_path / "a.csv", s.udiff(D)), 1)
    zipped = p.parse_file(write(tmp_path / "a.csv.zip", s.zipped("a.csv", s.udiff(D))), 1)
    assert plain.content == zipped.content


@pytest.mark.parametrize(
    ("content", "match"),
    [
        (s.udiff(D).replace(b"TtlTradgVol", b"Volume"), "missing columns"),
        (s.udiff(D) + s.udiff(date(2026, 11, 21)).split(b"\n", 1)[1], "one trade date"),
        (
            s.udiff(D, [("INE000A01011", "AAA", "EQ", 100.0, 99.0, 101.0, 100.0, 100.0, 10)]),
            "impossible",
        ),
        (s.udiff(D, s.STOCKS + s.STOCKS[:1]), "duplicate"),
        (s.udiff(D).replace(b"104.0,104.0", b"abc,abc", 1), "bad value"),
        (b"hello,world\n1,2\n", "unrecognised"),
    ],
)
def test_bad_files_raise_with_a_reason(tmp_path: Path, content: bytes, match: str) -> None:
    with pytest.raises(p.ParseError, match=match):
        p.parse_file(write(tmp_path / "f.csv", content), 1)


def test_a_short_file_is_treated_as_truncated(tmp_path: Path) -> None:
    with pytest.raises(p.ParseError, match="only 4 rows"):
        p.parse_file(write(tmp_path / "f.csv", s.udiff(D)))  # real floor: 1,000 rows


def test_mto_with_a_wrong_field_count_or_impossible_delivery_raises() -> None:
    with pytest.raises(p.ParseError, match="7"):
        p.parse_mto(s.mto(D) + b"20,9,ZZZ,EQ,100\n", 1)
    with pytest.raises(p.ParseError, match="deliverable"):
        p.parse_mto(s.mto(D) + b"20,9,ZZZ,EQ,100,150,150.00\n", 1)


def test_mto_header_dates_must_agree() -> None:
    bad = s.mto(D).replace(b"10,MTO,20112026", b"10,MTO,19112026")
    with pytest.raises(p.ParseError, match="one trade date"):
        p.parse_mto(bad, 1)


def test_zip_with_two_files_is_refused(tmp_path: Path) -> None:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.csv", s.udiff(D))
        zf.writestr("b.csv", s.udiff(D))
    with pytest.raises(p.ParseError, match="exactly one"):
        p.parse_file(write(tmp_path / "two.zip", buf.getvalue()), 1)


# --------------------------------------------------------------------------- inbox


def test_inbox_stores_moves_and_quarantines(tmp_path: Path) -> None:
    data = tmp_path / "data"
    write(data / "inbox" / "bhav.csv", s.udiff(D), mtime=1)
    write(data / "inbox" / "MTO_20112026.DAT", s.mto(D), mtime=2)
    write(data / "inbox" / "junk.csv", b"hello,world\n1,2\n", mtime=3)
    write(data / "inbox" / ".DS_Store", b"\x00", mtime=4)
    store = RawStore(data / "raw")

    results = process_inbox(data, store, NOW, min_rows=1)
    assert [(r.name, r.status) for r in results] == [
        ("bhav.csv", "stored"), ("MTO_20112026.DAT", "stored"), ("junk.csv", "quarantined"),
    ]  # fmt: skip
    assert (data / "processed" / "2026" / "11" / "bhav.csv").exists()
    assert (data / "quarantine" / "junk.csv").exists()
    assert "unrecognised" in (data / "quarantine" / "junk.csv.reason.txt").read_text()
    assert [f.name for f in (data / "inbox").iterdir()] == [".DS_Store"]
    assert store.partitions("bhavcopy") == [D] and store.partitions("delivery") == [D]


def test_the_same_file_again_is_a_duplicate_and_never_overwrites(tmp_path: Path) -> None:
    data = tmp_path / "data"
    store = RawStore(data / "raw")
    write(data / "inbox" / "bhav.csv", s.udiff(D))
    process_inbox(data, store, NOW, min_rows=1)
    write(data / "inbox" / "bhav.csv.zip", s.zipped("bhav.csv", s.udiff(D)))
    write(data / "inbox" / "bhav.csv", s.udiff(D))
    results = process_inbox(data, store, NOW, min_rows=1)
    assert {r.status for r in results} == {"duplicate"}
    assert len(store.versions("bhavcopy", D)) == 1
    names = sorted(f.name for f in (data / "processed" / "2026" / "11").iterdir())
    assert names == ["bhav.csv", "bhav.csv.zip", "bhav__1.csv"]


def test_a_file_dated_in_the_future_is_quarantined(tmp_path: Path) -> None:
    data = tmp_path / "data"
    write(data / "inbox" / "bhav.csv", s.udiff(date(2026, 11, 23)))  # NOW is 20 Nov
    [r] = process_inbox(data, RawStore(data / "raw"), NOW, min_rows=1)
    assert r.status == "quarantined" and "future" in r.detail


def test_a_corrected_file_becomes_a_new_version(tmp_path: Path) -> None:
    data = tmp_path / "data"
    store = RawStore(data / "raw")
    write(data / "inbox" / "bhav.csv", s.udiff(D))
    process_inbox(data, store, NOW, min_rows=1)
    fixed = s.udiff(D).replace(b",104.0,104.0,", b",104.5,104.5,", 1)
    write(data / "inbox" / "bhav.csv", fixed)
    [r] = process_inbox(data, store, NOW, min_rows=1)
    assert r.status == "stored" and "1/1 day(s) new" in r.detail
    assert len(store.versions("bhavcopy", D)) == 2


# --------------------------------------------------------------------------- evening run


def test_the_evening_run_ingests_dropped_files_end_to_end(tmp_path: Path) -> None:
    shutil.copytree(ROOT / "config", tmp_path / "config")
    for d in (date(2026, 11, 19), D):
        write(tmp_path / "data" / "inbox" / f"bhav_{d:%Y%m%d}.csv", s.udiff(d))
        write(tmp_path / "data" / "inbox" / f"MTO_{d:%d%m%Y}.DAT", s.mto(d))
    result = pipeline.run(tmp_path, now=NOW, min_rows=1)
    assert result.status == "ok"
    assert result.processed == [date(2026, 11, 19), D]
    assert len(result.ingested) == 4 and result.quarantined == []
    con = db.connect(tmp_path / "data" / "pi_read.duckdb", read_only=True)
    # SM (SME) and BE rows get IDs too; refdata decides what is equity-like.
    assert con.execute("SELECT count(*) FROM securities").fetchone()[0] == 4
    con.close()


def test_a_quarantined_file_alerts(tmp_path: Path) -> None:
    shutil.copytree(ROOT / "config", tmp_path / "config")
    write(tmp_path / "data" / "inbox" / "junk.csv", b"hello\n1\n")

    class Rec:
        sent: list[str] = []

        def send(self, m):
            self.sent.append(m.text())

    n = Rec()
    result = pipeline.run(tmp_path, now=NOW, notifier=n, min_rows=1)
    assert result.quarantined and "junk.csv" in result.quarantined[0]
    assert "🔴 DATA_INVALID" in n.sent
