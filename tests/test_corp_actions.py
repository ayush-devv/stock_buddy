"""WP B3: corporate-actions reader and PURPOSE classifier, on synthetic files."""

from __future__ import annotations

from datetime import date

import pytest

from pi.ingest import corp_actions as ca
from pi.ingest.parsers import ParseError
from pi.store.raw import SOURCES

FV_SPLIT = "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share"

HEADER = "SYMBOL,COMPANY NAME,SERIES,PURPOSE,FACE VALUE,EX-DATE,RECORD DATE,BOOK CLOSURE START DATE"
CSV = (
    HEADER
    + "\n"
    + f'AAA,Aaa Ltd,EQ,"{FV_SPLIT}",2,22-Nov-2026,23-Nov-2026,-\n'
    + "BBB,Bbb Ltd,EQ,Bonus 1:1,10,25-Nov-2026,26-Nov-2026,-\n"
    + "CCC,Ccc Ltd,EQ,Interim Dividend - Rs 2.50 Per Share,10,-,,-\n"
    + 'DDD,Ddd Ltd,EQ,"Dividend - Rs 2 Per Share And Bonus 2:1",1,30-Nov-2026,01-Dec-2026,-\n'
).encode()


def one(purpose: str) -> ca.ActionPart:
    (part,) = ca.classify(purpose)
    return part


def test_bonus_ratios() -> None:
    assert one("Bonus 1:1") == ca.ActionPart("bonus", 1, 1)
    assert one("BONUS  2 : 1") == ca.ActionPart("bonus", 2, 1)
    assert one("bonus issue 1:2") == ca.ActionPart("bonus", 1, 2)


def test_face_value_split_is_reduced_ratio() -> None:
    assert one(FV_SPLIT) == ca.ActionPart("split", 5, 1)
    assert one("Face Value Split - From Rs 10/- To Rs 5/-") == ca.ActionPart("split", 2, 1)
    assert one("SUB-DIVISION from rs 5 per share to rs 1 per share") == ca.ActionPart("split", 5, 1)


def test_irregular_split_is_reduced_fraction_not_an_error() -> None:
    assert one("Face Value Split From Rs 10/- To Rs 4/- Per Share") == ca.ActionPart("split", 5, 2)


def test_consolidation_is_a_fractional_split() -> None:
    assert one("Consolidation of Shares - From Rs 1/- To Rs 10/-") == ca.ActionPart("split", 1, 10)


def test_unit_ratio_split_is_other() -> None:
    assert one("Face Value Split From Rs 10/- To Rs 10/- Per Share") == ca.ActionPart("other")


def test_dividend_amount_with_dash() -> None:
    assert one("Dividend - Rs - 11 Per Share") == ca.ActionPart("dividend", amount=11.0)


def test_range_filename_uses_later_date() -> None:
    name = "CF-CA-equities-06-09-2026-to-06-12-2026.csv"
    assert ca.parse(CSV, name).trade_date == date(2026, 12, 6)


def test_two_dates_without_to_raise() -> None:
    with pytest.raises(ParseError, match="ambiguous"):
        ca.parse(CSV, "CF-CA-06-09-2026-06-12-2026.csv")


def test_split_without_face_values_is_other_not_guessed() -> None:
    assert one("Stock Split") == ca.ActionPart("other")


@pytest.mark.parametrize(
    ("purpose", "amount"),
    [
        ("Dividend - Rs 5 Per Share", 5.0),
        ("Interim Dividend - Rs 2.50 Per Share", 2.5),
        ("Final Dividend - Re 1 Per Share", 1.0),
        ("Special Dividend - Rs 10 Per Share", 10.0),
        ("DIVIDEND-RS  7.5 PER SHARE", 7.5),
    ],
)
def test_dividends(purpose: str, amount: float) -> None:
    assert one(purpose) == ca.ActionPart("dividend", amount=amount)


def test_ratio_free_types() -> None:
    assert one("Rights 1:5 at Premium Rs 100") == ca.ActionPart("rights")
    assert one("Buy Back") == ca.ActionPart("buyback")
    assert one("Buyback of Shares") == ca.ActionPart("buyback")
    assert one("Demerger") == ca.ActionPart("demerger")


def test_combined_purposes_become_several_parts() -> None:
    expected = [ca.ActionPart("dividend", amount=2.0), ca.ActionPart("bonus", 1, 1)]
    assert ca.classify("Dividend - Rs 2 Per Share And Bonus 1:1") == expected
    assert ca.classify("Dividend - Rs 2 Per Share / Bonus 1:1") == expected


def test_slash_in_face_value_is_not_a_separator() -> None:
    assert ca.classify(FV_SPLIT) == [ca.ActionPart("split", 5, 1)]


def test_unknown_is_other() -> None:
    assert one("Annual General Meeting") == ca.ActionPart("other")
    assert ca.classify("") == [ca.ActionPart("other")]


# ----------------------------------------------------------------------------- reader


def test_detect() -> None:
    assert ca.detect(HEADER, "")
    assert not ca.detect("SYMBOL,SERIES,OPEN,HIGH", "")


def test_parse_four_row_file() -> None:
    out = ca.parse(CSV, "CF-CA-equities-22-11-2026.csv")
    assert (out.source, out.trade_date) == ("corp_actions", date(2026, 11, 22))
    assert out.frame.schema == SOURCES["corp_actions"].columns
    assert out.content == CSV
    rows = out.frame.rows(named=True)
    assert len(rows) == 5  # DDD's combined purpose gives two rows
    a, b, c, d1, d2 = rows
    assert (a["symbol"], a["action_type"], a["ratio_new"], a["ratio_old"]) == ("AAA", "split", 5, 1)
    assert a["ex_date"] == date(2026, 11, 22) and a["record_date"] == date(2026, 11, 23)
    assert a["purpose"] == FV_SPLIT and a["list_date"] == date(2026, 11, 22)
    assert (b["action_type"], b["ratio_new"], b["ratio_old"]) == ("bonus", 1, 1)
    assert (c["action_type"], c["amount"], c["ex_date"], c["record_date"]) == (
        "dividend", 2.5, None, None,
    )  # fmt: skip
    assert (d1["action_type"], d1["amount"], d1["ratio_new"]) == ("dividend", 2.0, None)
    assert (d2["action_type"], d2["ratio_new"], d2["ratio_old"]) == ("bonus", 2, 1)
    assert d1["purpose"] == d2["purpose"] == "Dividend - Rs 2 Per Share And Bonus 2:1"


def test_list_date_from_any_dd_mm_yyyy_in_filename() -> None:
    assert ca.parse(CSV, "export 05-12-2026 (1).csv").trade_date == date(2026, 12, 5)


@pytest.mark.parametrize("name", ["corporate_actions.csv", "CF-CA-31-02-2026.csv"])
def test_missing_or_invalid_list_date_raises(name: str) -> None:
    with pytest.raises(ParseError):
        ca.parse(CSV, name)


def test_missing_column_and_bad_date_raise() -> None:
    with pytest.raises(ParseError, match="missing columns"):
        ca.parse(b"SYMBOL,PURPOSE\nAAA,Bonus 1:1\n", "x-22-11-2026.csv")
    bad = CSV.replace(b"22-Nov-2026,23", b"2026-11-22,23")
    with pytest.raises(ParseError, match="EX-DATE"):
        ca.parse(bad, "x-22-11-2026.csv")
