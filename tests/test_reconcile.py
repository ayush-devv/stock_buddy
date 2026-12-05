"""WP B5 / 1.14: reconciliation against broker holdings, credited-quantity aware."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D
from fractions import Fraction
from pathlib import Path

import pytest

from pi.config import load_all
from pi.ledger.book import Bonus, Buy, Sell, build
from pi.ledger.reconcile import BrokerHolding, Mismatch, reconcile

TAX = load_all(Path(__file__).resolve().parents[1] / "config").tax
A, B = 1, 2
DM = "groww"
D1, D2, D3, D4 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5), date(2025, 3, 6)


def buy(d, credit, qty=10, sec=A):
    return Buy(sec, DM, d, qty, D("100"), D("0"), credit)


def h(sec, qty, as_of):
    return BrokerHolding(sec, DM, qty, as_of)


def test_exact_match_has_no_mismatch():
    book = build([buy(D1, D2), buy(D1, D2, 5, B)], TAX)
    assert reconcile(book, [h(A, 10, D3), h(B, 5, D3)], D3) == []


def test_extra_broker_share_is_a_mismatch():
    book = build([buy(D1, D2)], TAX)
    assert reconcile(book, [h(A, 11, D3)], D3) == [Mismatch(A, DM, 10, 11, 0)]


def test_missing_at_broker_and_unknown_to_ledger():
    book = build([buy(D1, D2)], TAX)
    got = reconcile(book, [h(B, 4, D3)], D3)
    assert got == [Mismatch(A, DM, 10, 0, 0), Mismatch(B, DM, 0, 4, 0)]


def test_buy_credited_next_day_is_not_a_mismatch():
    book = build([buy(D1, D2), buy(D3, D4)], TAX)  # second buy on as_of, credited tomorrow
    assert reconcile(book, [h(A, 10, D3)], D3) == []
    # a broker already showing the new shares is a mismatch (credited early or ledger wrong)
    assert reconcile(book, [h(A, 20, D3)], D3) == [Mismatch(A, DM, 20, 20, 10)]
    # next day all 20 are credited
    assert reconcile(book, [h(A, 20, D4)], D4) == []


def test_only_pending_buy_with_broker_zero_is_not_a_mismatch():
    book = build([buy(D3, D4)], TAX)
    assert reconcile(book, [], D3) == []


def test_pending_qty_reported_when_also_mismatched():
    book = build([buy(D1, D2), buy(D3, D4, 3)], TAX)
    assert reconcile(book, [h(A, 9, D3)], D3) == [Mismatch(A, DM, 13, 9, 3)]


def test_bonus_credited_after_as_of_is_not_a_mismatch():
    bonus = Bonus(A, date(2025, 3, 4), Fraction(1), date(2025, 3, 4), date(2025, 3, 7))
    book = build([buy(D1, D2), bonus], TAX)
    assert book.quantity(A) == 20
    assert reconcile(book, [h(A, 10, D3)], D3) == []
    assert reconcile(book, [h(A, 20, date(2025, 3, 7))], date(2025, 3, 7)) == []
    assert reconcile(book, [h(A, 10, date(2025, 3, 7))], date(2025, 3, 7)) == [
        Mismatch(A, DM, 20, 10, 0)
    ]


def test_fully_sold_security_is_not_a_mismatch():
    book = build([buy(D1, D2), Sell(A, DM, D3, 10, D("110"), D("0"))], TAX)
    assert reconcile(book, [], D4) == []


def test_duplicate_holding_rows_are_summed():
    book = build([buy(D1, D2)], TAX)
    assert reconcile(book, [h(A, 4, D3), h(A, 6, D3)], D3) == []


def test_mixed_as_of_raises():
    book = build([buy(D1, D2)], TAX)
    with pytest.raises(ValueError, match="as of"):
        reconcile(book, [h(A, 10, D3), h(B, 1, D4)], D3)


def test_book_with_trade_after_as_of_raises():
    book = build([buy(D1, D2), buy(D4, date(2025, 3, 7))], TAX)
    with pytest.raises(ValueError, match="after"):
        reconcile(book, [h(A, 10, D3)], D3)
