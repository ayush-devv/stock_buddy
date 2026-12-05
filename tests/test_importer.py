"""WP B5: CSV import. Hand-worked rows, dates and errors."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from pi.config import load_all
from pi.ledger.book import Buy, Opening, Sell, build
from pi.ledger.importer import TradeImportError, load_holdings, load_opening, load_trades
from pi.ledger.reconcile import BrokerHolding

ROOT = Path(__file__).resolve().parents[1]
TAX = load_all(ROOT / "config").tax
INFY, RIL = "INE009A01021", "INE002A01018"
IDS = {INFY: 1, RIL: 2}
HDR = "trade_date,symbol,isin,side,qty,price,charges_ex_stt,stt,dp_charge,demat,credit_date\n"
NO_HOLIDAYS: frozenset[date] = frozenset()


def lookup(isin: str) -> int | None:
    return IDS.get(isin)


def trades(rows: str, holidays: frozenset[date] = NO_HOLIDAYS):
    return load_trades(HDR + rows, lookup, holidays)


def uncommented(path: Path) -> str:
    """The template with its example rows switched on."""
    return re.sub(r"^# (?=\d{4}-|INE)", "", path.read_text(), flags=re.M)


def test_trades_template_examples_parse():
    got = load_trades(uncommented(ROOT / "templates/trades_template.csv"), lookup, NO_HOLIDAYS)
    assert got == [
        Buy(
            1, "groww", date(2025, 3, 3), 10, D("1523.50"), D("7.46"), date(2025, 3, 4), D("15.24")
        ),
        Sell(1, "groww", date(2025, 3, 10), 4, D("1610.25"), D("6.93"), D("17.70"), D("6.44")),
    ]


def test_templates_as_shipped_are_empty():
    assert load_trades(str(ROOT / "templates/trades_template.csv"), lookup, NO_HOLIDAYS) == []
    assert load_holdings(ROOT / "templates/holdings_template.csv", lookup) == []


def test_holdings_template_examples_parse():
    got = load_holdings(uncommented(ROOT / "templates/holdings_template.csv"), lookup)
    d = date(2025, 3, 14)
    assert got == [BrokerHolding(1, "groww", 6, d), BrokerHolding(2, "groww", 3, d)]


def test_decimal_precision_is_preserved():
    (b,) = trades(f"2025-03-03,INFY,{INFY},BUY,3,1523.4567,7.123456,0.1,0,groww,\n")
    assert b.price == D("1523.4567") and isinstance(b.price, D)
    assert b.charges == D("7.123456") and b.stt == D("0.1")


def test_t_plus_1_default():
    (b,) = trades(f"2025-03-04,INFY,{INFY},BUY,1,100,0,0,0,groww,\n")  # Tuesday
    assert b.credit_date == date(2025, 3, 5)


def test_t_plus_1_skips_weekend():
    (b,) = trades(f"2025-03-07,INFY,{INFY},BUY,1,100,0,0,0,groww,\n")  # Friday
    assert b.credit_date == date(2025, 3, 10)


def test_t_plus_1_skips_holiday_and_weekend():
    hol = frozenset({date(2025, 3, 14)})  # Friday holiday after a Thursday buy
    (b,) = trades(f"2025-03-13,INFY,{INFY},BUY,1,100,0,0,0,groww,\n", hol)
    assert b.credit_date == date(2025, 3, 17)


def test_explicit_credit_date_wins():
    (b,) = trades(f"2025-03-04,INFY,{INFY},BUY,1,100,0,0,0,groww,2025-03-06\n")
    assert b.credit_date == date(2025, 3, 6)


def test_comments_blank_lines_and_crlf_ignored():
    text = (
        "# a comment\r\n\r\n"
        + HDR.replace("\n", "\r\n")
        + f"  # indented\r\n2025-03-04,INFY,{INFY},buy,1,100,0,0,0,groww,\r\n"
    )
    got = load_trades(text, lookup, NO_HOLIDAYS)
    assert len(got) == 1 and isinstance(got[0], Buy)


def bad(rows: str, line: int, match: str, header: str = HDR):
    with pytest.raises(TradeImportError, match=rf"line {line}\b.*{match}"):
        load_trades(header + rows, lookup, NO_HOLIDAYS)


def test_errors_name_their_line():
    good = f"2025-03-03,INFY,{INFY},BUY,1,100,0,0,0,groww,\n"
    bad(good + "2025-03-04,X,INE999Z01099,BUY,1,100,0,0,0,groww,\n", 3, "unknown ISIN")
    bad(f"2025-03-04,INFY,{INFY},HOLD,1,100,0,0,0,groww,\n", 2, "BUY or SELL")
    bad(good + f"2025-03-04,INFY,{INFY},BUY,0,100,0,0,0,groww,\n", 3, "qty")
    bad(f"2025-03-04,INFY,{INFY},BUY,-5,100,0,0,0,groww,\n", 2, "qty")
    bad(f"2025-03-04,INFY,{INFY},BUY,1.5,100,0,0,0,groww,\n", 2, "qty")
    bad(f"2025-03-04,INFY,{INFY},SELL,1,0,0,0,0,groww,\n", 2, "price")
    bad(f"2025-03-04,INFY,{INFY},SELL,1,abc,0,0,0,groww,\n", 2, "price")
    bad(f"2025-03-04,INFY,{INFY},SELL,1,NaN,0,0,0,groww,\n", 2, "price")
    bad(f"2025-03-04,INFY,{INFY},BUY,1,100,-1,0,0,groww,\n", 2, "charges_ex_stt")
    bad(f"04/03/2025,INFY,{INFY},BUY,1,100,0,0,0,groww,\n", 2, "trade_date")
    bad(f"2025-03-04,INFY,{INFY},BUY,1,100,0,0,0,groww,2025-03-03\n", 2, "before trade_date")
    bad(f"2025-03-04,INFY,{INFY},BUY,1,100,0,0,0,groww,soon\n", 2, "credit_date")
    bad(f"2025-03-04,INFY,{INFY},BUY,1,100,0,0,0,\n", 2, "expected 11 fields")
    bad(f"2025-03-04,INFY,{INFY},BUY,1,100,0,0,0,,\n", 2, "demat is empty")


def test_line_numbers_count_comments_and_blanks():
    text = f"# c\n\n{HDR}# x\n2025-03-04,INFY,{INFY},BUY,0,100,0,0,0,groww,\n"
    with pytest.raises(TradeImportError, match=r"line 5\b"):
        load_trades(text, lookup, NO_HOLIDAYS)


def test_missing_and_unknown_columns():
    with pytest.raises(TradeImportError, match="line 1.*missing required column.*isin"):
        load_trades("trade_date,symbol,side\n", lookup, NO_HOLIDAYS)
    with pytest.raises(TradeImportError, match="unknown column.*extra"):
        load_trades(HDR.strip() + ",extra\n", lookup, NO_HOLIDAYS)
    with pytest.raises(TradeImportError, match="no header"):
        load_trades("# only a comment\n", lookup, NO_HOLIDAYS)


def test_credit_date_column_is_optional():
    hdr = "trade_date,symbol,isin,side,qty,price,charges_ex_stt,stt,dp_charge,demat\n"
    (b,) = load_trades(hdr + f"2025-03-04,INFY,{INFY},BUY,1,100,0,0,0,groww\n", lookup, NO_HOLIDAYS)
    assert b.credit_date == date(2025, 3, 5)


def test_reads_a_file_path(tmp_path):
    p = tmp_path / "t.csv"
    p.write_text(HDR + f"2025-03-04,INFY,{INFY},BUY,1,100,0,0,0,groww,\n")
    assert len(load_trades(p, lookup, NO_HOLIDAYS)) == 1
    assert len(load_trades(str(p), lookup, NO_HOLIDAYS)) == 1


def test_imported_trades_build_the_expected_lots():
    got = trades(
        f"2025-03-03,INFY,{INFY},BUY,10,1523.50,7.46,15.24,0,groww,\n"
        f"2025-03-07,INFY,{INFY},BUY,5,1500.00,3.54,7.50,0,groww,\n"
        f"2025-03-12,INFY,{INFY},SELL,12,1610.00,9.00,19.32,17.70,groww,\n"
    )
    book = build(list(got), TAX)
    # FIFO: all 10 of lot 1 and 2 of lot 2 sold; 3 remain from the second buy.
    (lot,) = book.open_lots(1, "groww")
    assert lot.qty == 3
    assert lot.entered == date(2025, 3, 10)  # Friday buy credited Monday
    assert lot.acquired == date(2025, 3, 7)
    # Cost of the second buy: 5 x 1500 + 3.54 = 7503.54; 3/5 stays on the lot (STT excluded).
    assert lot.cost == D("4502.12")


def test_load_holdings_errors():
    hdr = "as_of,isin,symbol,qty,demat\n"
    with pytest.raises(TradeImportError, match=r"line 2\b.*unknown ISIN"):
        load_holdings(hdr + "2025-03-14,INE999Z01099,X,1,groww\n", lookup)
    with pytest.raises(TradeImportError, match=r"line 2\b.*qty"):
        load_holdings(hdr + f"2025-03-14,{INFY},INFY,0,groww\n", lookup)
    with pytest.raises(TradeImportError, match=r"line 3\b.*as_of"):
        load_holdings(hdr + f"2025-03-14,{INFY},INFY,1,groww\n14-03,{INFY},INFY,1,groww\n", lookup)
    with pytest.raises(TradeImportError, match="missing required column.*demat"):
        load_holdings("as_of,isin,symbol,qty\n", lookup)


def test_load_opening():
    hdr = "isin,demat,qty,cost,acquired,entered\n"
    got = load_opening(hdr + f"{INFY},groww,7,10500.55,2023-01-02,2023-01-03\n", lookup)
    assert got == [Opening(1, "groww", 7, D("10500.55"), date(2023, 1, 2), date(2023, 1, 3))]
    with pytest.raises(TradeImportError, match=r"line 2\b.*before acquired"):
        load_opening(hdr + f"{INFY},groww,7,10500.55,2023-01-03,2023-01-02\n", lookup)
    with pytest.raises(TradeImportError, match=r"line 2\b.*cost"):
        load_opening(hdr + f"{INFY},groww,7,-1,2023-01-02,2023-01-03\n", lookup)
    with pytest.raises(TradeImportError, match=r"line 2\b.*unknown ISIN"):
        load_opening(hdr + "INE999Z01099,groww,7,1,2023-01-02,2023-01-03\n", lookup)


def test_t_plus_2_before_27_jan_2023_and_t_plus_1_from_it():
    row = f"{{}},INFY,{INFY},BUY,1,100,0,0,0,groww,\n"
    (a,) = trades(row.format("2023-01-25"))  # Wednesday, T+2
    assert a.credit_date == date(2023, 1, 27)
    (b,) = trades(row.format("2023-01-26"))  # Thursday, last T+2 day: Friday is T+1 away
    assert b.credit_date == date(2023, 1, 30)  # Fri, Mon
    (c,) = trades(row.format("2023-01-27"))  # Friday, first T+1 day
    assert c.credit_date == date(2023, 1, 30)
    (d,) = trades(row.format("2023-01-30"))
    assert d.credit_date == date(2023, 1, 31)


def test_t_plus_2_skips_holiday():
    hol = frozenset({date(2022, 8, 11)})
    (b,) = trades(f"2022-08-10,INFY,{INFY},BUY,1,100,0,0,0,groww,\n", hol)  # Wed, Thu off
    assert b.credit_date == date(2022, 8, 15)  # Fri 12, Mon 15


def test_stt_is_required_and_not_blank():
    bad(f"2025-03-04,INFY,{INFY},BUY,1,100,0,,0,groww,\n", 2, "stt")
    bad(f"2025-03-04,INFY,{INFY},BUY,1,100,,0,0,groww,\n", 2, "charges_ex_stt")
    with pytest.raises(TradeImportError, match="missing required column.*stt"):
        load_trades(
            "trade_date,symbol,isin,side,qty,price,charges,dp_charge,demat\n", lookup, NO_HOLIDAYS
        )
    with pytest.raises(TradeImportError, match="missing required column.*charges_ex_stt"):
        load_trades(HDR.replace("charges_ex_stt", "charges"), lookup, NO_HOLIDAYS)


def test_no_silent_data_loss():
    bad(f"2025-03-04,INFY,{INFY},BUY,1,100,0,0,5,groww,\n", 2, "dp_charge")
    bad(f"2025-03-04,INFY,{INFY},SELL,1,100,0,0,0,groww,2025-03-05\n", 2, "credit_date")


def test_long_holiday_run_raises_with_line():
    hol = frozenset(date(2025, 3, 5) + __import__("datetime").timedelta(days=i) for i in range(70))
    with pytest.raises(TradeImportError, match=r"line 2\b.*no trading day"):
        trades(f"2025-03-04,INFY,{INFY},BUY,1,100,0,0,0,groww,\n", hol)


def test_opening_template_examples_parse():
    got = load_opening(uncommented(ROOT / "templates/opening_template.csv"), lookup)
    assert got[0] == Opening(1, "groww", 7, D("10500.55"), date(2023, 1, 2), date(2023, 1, 3))
    assert len(got) == 2
    assert load_opening(ROOT / "templates/opening_template.csv", lookup) == []
