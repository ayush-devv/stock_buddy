"""Golden files: every real NSE file you put in tests/fixtures/ is parsed here.

Drop real files (bhavcopies, MTO delivery files, zipped or not) into tests/fixtures/ and run
`uv run pytest tests/test_golden_files.py -v`. Each file must parse with the real 1,000-row
floor and produce sane values. A failure message names exactly what differs from the
published layout the parsers were written against. With no files present, this is skipped.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pi.ingest.parsers import parse_file

FIXTURES = Path(__file__).resolve().parent / "fixtures"
NSE_FILES = sorted(
    f
    for f in FIXTURES.glob("*")
    if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in {".csv", ".zip", ".dat"}
)


@pytest.mark.skipif(not NSE_FILES, reason="no real NSE files in tests/fixtures/ yet")
@pytest.mark.parametrize("path", NSE_FILES, ids=[f.name for f in NSE_FILES])
def test_real_nse_file_parses(path: Path) -> None:
    result = parse_file(path)  # real 1,000-row floor for daily exchange files
    parts = result if isinstance(result, list) else [result]
    assert parts, "no rows parsed"
    for parsed in parts:
        df = parsed.frame
        if parsed.source == "bhavcopy":
            assert df.height >= 1000
            assert df["isin"].str.len_chars().eq(12).all(), "ISINs should be 12 characters"
            assert df["series"].is_in(["EQ"]).any(), "a full bhavcopy has EQ rows"
            assert (df.filter(df["volume"] > 0)["close"] > 0).all()
        elif parsed.source == "delivery":
            assert df.height >= 1000
            assert (df["deliv_qty"] <= df["traded_qty"]).all()
        else:  # index history, corporate actions, surveillance lists
            assert df.height >= 1
