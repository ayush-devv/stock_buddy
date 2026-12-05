"""Coordinator wiring: parse_file routes each file kind to exactly one reader."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from pi.ingest.parsers import ParseError, parse_file
from tests import nse_samples as s

INDEX_PRICE = (
    "Index Name,Date,Open,High,Low,Close\n"
    "NIFTY 500,20-Nov-2026,21000,21100,20900,21050\n"
    "NIFTY 500,21-Nov-2026,21050,21200,21000,21150\n"
)
CORP_ACTIONS = (
    "SYMBOL,COMPANY NAME,SERIES,PURPOSE,FACE VALUE,EX-DATE,RECORD DATE\n"
    "AAA,AAA LTD,EQ,Bonus 1:1,10,25-Nov-2026,25-Nov-2026\n"
)
GSM = "Symbol,ISIN,Stage\nAAA,INE000A01011,Stage II\n"


def write(tmp: Path, name: str, text: str | bytes) -> Path:
    path = tmp / name
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    return path


def test_each_kind_reaches_its_reader(tmp_path: Path) -> None:
    bhav = parse_file(write(tmp_path, "bhav.csv", s.udiff(date(2026, 11, 20))), 1)
    assert bhav.source == "bhavcopy"
    index = parse_file(write(tmp_path, "NIFTY 500_Historical_PR.csv", INDEX_PRICE))
    assert isinstance(index, list) and {p.source for p in index} == {"nifty500_price"}
    ca = parse_file(write(tmp_path, "CF-CA-equities-22-11-2026.csv", CORP_ACTIONS))
    assert ca.source == "corp_actions"
    gsm = parse_file(write(tmp_path, "gsm_22-11-2026.csv", GSM))
    assert gsm.source == "surveillance_gsm"


def test_unknown_files_are_still_refused(tmp_path: Path) -> None:
    with pytest.raises(ParseError, match="unrecognised"):
        parse_file(write(tmp_path, "x.csv", "hello,world\n1,2\n"))
