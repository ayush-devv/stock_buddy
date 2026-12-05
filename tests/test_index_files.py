"""WP B2: NIFTY 500 price and TRI file readers, on synthetic files in the published layouts."""

from __future__ import annotations

import zipfile
from datetime import date
from pathlib import Path

import pytest

from pi.ingest import index_files as ix
from pi.ingest import parsers as p
from tests import nse_samples as s

PR_NAME = "NIFTY 500_Historical_PR_01112026to05112026.csv"
TR_NAME = "NIFTY 500_Historical_TR_01112026to05112026.csv"

PRICE = (
    "Date,Open,High,Low,Close,Shares Traded,Turnover (Rs. Cr)\n"
    "03-Nov-2026,22000.50,22100.00,21950.25,22050.75,250000000,25000.5\n"
    "04-Nov-2026,22050.75,22200.00,22000.00,22150.10,260000000,26000.5\n"
    "05-Nov-2026,22150.10,22150.10,21900.00,21950.00,270000000,27000.5\n"
)
TRI = "Date,Total Returns Index\n03-Nov-2026,34000.10\n04-Nov-2026,34150.20\n05-Nov-2026,33990.30\n"


def test_price_file_gives_one_parsed_per_date() -> None:
    out = ix.parse(PRICE.encode(), PR_NAME)
    assert [x.trade_date for x in out] == [date(2026, 11, d) for d in (3, 4, 5)]
    assert {(x.source, x.fmt) for x in out} == {("nifty500_price", "nifty500_price")}
    header, *days = PRICE.splitlines()
    assert [x.content for x in out] == [f"{header}\n{d}\n".encode() for d in days]
    assert out[1].frame.row(0, named=True) == {
        "trade_date": date(2026, 11, 4),
        "open": 22050.75,
        "high": 22200.0,
        "low": 22000.0,
        "close": 22150.10,
    }
    assert out[2].frame["close"].to_list() == [21950.0]


def test_tri_file() -> None:
    out = ix.parse(TRI.encode(), TR_NAME)
    assert [(x.source, x.fmt) for x in out] == [("nifty500_tri",) * 2] * 3
    assert out[0].frame.row(0, named=True) == {"trade_date": date(2026, 11, 3), "tri": 34000.10}
    assert out[2].frame["tri"].to_list() == [33990.30]


def test_both_date_formats_and_any_case() -> None:
    text = "Date,Close\n03-NOV-2026,10\n04 nov 2026,11\n05 Nov 2026,12\n"
    out = ix.parse(text.encode(), PR_NAME)
    assert [x.trade_date.day for x in out] == [3, 4, 5]


def test_header_aliases_with_odd_spacing_and_case() -> None:
    text = "  DATE ,open Index Value, HIGH,lo w ,CLOSE_index_value\n03-Nov-2026,100,110,90,105\n"
    (x,) = ix.parse(text.encode(), PR_NAME)
    assert x.frame.row(0) == (date(2026, 11, 3), 100.0, 110.0, 90.0, 105.0)
    (t,) = ix.parse(b" Date , TotalReturnsIndex \n03-Nov-2026,5\n", TR_NAME)
    assert t.frame["tri"].to_list() == [5.0]


def test_index_name_from_column_overrides_filename() -> None:
    text = "Index Name,Date,Close\nNifty 500,03-Nov-2026,10\nNIFTY500,04-Nov-2026,11\n"
    assert len(ix.parse(text.encode(), "whatever.csv")) == 2
    other = "Index Name,Date,Close\nNIFTY 50,03-Nov-2026,10\n"
    with pytest.raises(p.ParseError, match="unsupported index"):
        ix.parse(other.encode(), PR_NAME)
    mixed = "Index Name,Date,Close\nNIFTY 500,03-Nov-2026,10\nNIFTY 50,04-Nov-2026,11\n"
    with pytest.raises(p.ParseError, match="unsupported index"):
        ix.parse(mixed.encode(), PR_NAME)


def test_index_name_from_filename() -> None:
    assert len(ix.parse(PRICE.encode(), PR_NAME)) == 3
    assert len(ix.parse(TRI.encode(), "/tmp/in/" + TR_NAME)) == 3


def test_other_index_raises() -> None:
    with pytest.raises(p.ParseError, match="unsupported index"):
        ix.parse(PRICE.encode(), "NIFTY 50_Historical_PR_01112026to05112026.csv")
    with pytest.raises(p.ParseError, match="unsupported index"):
        ix.parse(PRICE.encode(), "NIFTY 500 VALUE 50_Historical_PR_x.csv")


def test_missing_index_name_raises() -> None:
    with pytest.raises(p.ParseError, match="no index name"):
        ix.parse(PRICE.encode(), "")


def test_duplicate_date_raises() -> None:
    text = "Date,Close\n03-Nov-2026,10\n03 Nov 2026,11\n"
    with pytest.raises(p.ParseError, match="duplicate date"):
        ix.parse(text.encode(), PR_NAME)


@pytest.mark.parametrize(
    "row",
    [
        "03-Nov-2026,100,90,110,105",  # high < low
        "03-Nov-2026,100,110,90,0",  # close not > 0
        "03-Nov-2026,100,110,90,120",  # close above high
        "03-Nov-2026,80,110,90,100",  # open below low
        "03-Nov-2026,100,110,90,abc",  # not a number
        "03-Nov-2026,100,110,90,nan",  # not finite
        "31-Feb-2026,100,110,90,100",  # not a date
    ],
)
def test_impossible_price_raises(row: str) -> None:
    with pytest.raises(p.ParseError):
        ix.parse(f"Date,Open,High,Low,Close\n{row}\n".encode(), PR_NAME)


def test_bad_tri_and_empty_files_raise() -> None:
    with pytest.raises(p.ParseError, match="must be > 0"):
        ix.parse(b"Date,TRI\n03-Nov-2026,-1\n", TR_NAME)
    with pytest.raises(p.ParseError, match="no data rows"):
        ix.parse(b"Date,Close\n", PR_NAME)
    with pytest.raises(p.ParseError, match="no close or total-returns"):
        ix.parse(b"Date,Open\n03-Nov-2026,1\n", PR_NAME)


def test_dash_placeholders_in_open_high_low_are_tolerated() -> None:
    (x,) = ix.parse(b"Date,Open,High,Low,Close\n03-Nov-2026,-,-,-,100\n", PR_NAME)
    assert x.frame.row(0) == (date(2026, 11, 3), None, None, None, 100.0)


def _first(text: str) -> str:
    return text.splitlines()[0]


def test_detect() -> None:
    assert ix.detect(_first(PRICE), PRICE)
    assert ix.detect(_first(TRI), TRI)
    assert ix.detect("Index Name,Date,Open,High,Low,Close", "")
    udiff = s.udiff(date(2026, 11, 20)).decode()
    assert not ix.detect(_first(udiff), udiff)
    legacy = s.legacy(date(2026, 11, 20)).decode()
    assert not ix.detect(_first(legacy), legacy)
    mto = "10,MTO,20112026,1,0\nSecurity Wise Delivery Position - Compulsory Rolling Settlement\n"
    assert not ix.detect(_first(mto), mto)


def test_zipped_file_through_read_bytes(tmp_path: Path) -> None:
    z = tmp_path / "n500.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr(PR_NAME, PRICE)
    content = p.read_bytes(z)
    assert content == PRICE.encode()
    assert len(ix.parse(content, PR_NAME)) == 3


def test_holiday_rows_are_skipped_but_missing_close_raises() -> None:
    text = (
        "Date,Open,High,Low,Close\n03-Nov-2026,-,-,-,-\n04-Nov-2026,10,12,9,11\n05-Nov-2026,,,,\n"
    )
    (x,) = ix.parse(text.encode(), PR_NAME)
    assert x.trade_date == date(2026, 11, 4)
    (t,) = ix.parse(b"Date,TRI\n03-Nov-2026,-\n04-Nov-2026,7\n", TR_NAME)
    assert t.frame["tri"].to_list() == [7.0]
    with pytest.raises(p.ParseError, match="close"):
        ix.parse(b"Date,Open,High,Low,Close\n03-Nov-2026,10,12,9,-\n", PR_NAME)
    with pytest.raises(p.ParseError, match="no data rows"):
        ix.parse(b"Date,Close\n03-Nov-2026,-\n", PR_NAME)


def test_zero_open_high_low_is_missing_but_zero_close_raises() -> None:
    (x,) = ix.parse(b"Date,Open,High,Low,Close\n03-Nov-2026,0,0,0,100\n", PR_NAME)
    assert x.frame.row(0) == (date(2026, 11, 3), None, None, None, 100.0)
    with pytest.raises(p.ParseError, match="close"):
        ix.parse(b"Date,Open,High,Low,Close\n03-Nov-2026,0,0,0,0\n", PR_NAME)


def test_blank_trailing_rows_with_index_name_column() -> None:
    text = "Index Name,Date,Close\nNIFTY 500,03-Nov-2026,10\n,,\n,,\n"
    (x,) = ix.parse(text.encode(), "x.csv")
    assert x.trade_date == date(2026, 11, 3)
    with pytest.raises(p.ParseError, match="no index name"):
        ix.parse(b"Index Name,Date,Close\n,03-Nov-2026,10\n", PR_NAME)


def test_overlapping_downloads_give_identical_day_content() -> None:
    a = {x.trade_date: x.content for x in ix.parse(PRICE.encode(), PR_NAME)}
    lines = PRICE.splitlines()
    b = {x.trade_date: x.content for x in ix.parse("\n".join(lines[:3]).encode(), PR_NAME)}
    assert b and all(a[d] == c for d, c in b.items())
