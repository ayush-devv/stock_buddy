"""WP C2: forward labels on a made-up 3-5 stock panel, worked by hand."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import polars as pl
import pytest

from pi.model.labels import labels

approx = pytest.approx
D0 = date(2024, 1, 1)
DAYS = [D0 + timedelta(days=i) for i in range(10)]  # d0..d9 are the trading days
H = 3


def d(i: int) -> date:
    return DAYS[i]


def px(rows: list[tuple[int, int, float, float]]) -> pl.DataFrame:
    """rows are (security_id, day index, open, close)."""
    return pl.DataFrame(
        [(d(i), s, o, c) for s, i, o, c in rows],
        schema={
            "trade_date": pl.Date,
            "security_id": pl.Int64,
            "open": pl.Float64,
            "close": pl.Float64,
        },
        orient="row",
    )


def flat(sid: int, opens: dict[int, float]) -> list[tuple[int, int, float, float]]:
    return [(sid, i, o, o) for i, o in opens.items()]


def divs(rows: list[tuple[int, int, float]]) -> pl.DataFrame:
    return pl.DataFrame(
        [(s, d(i), a) for s, i, a in rows],
        schema={"security_id": pl.Int64, "ex_date": pl.Date, "amount": pl.Float64},
        orient="row",
    )


def members(rows: list[tuple[int, int, int | None]]) -> pl.DataFrame:
    return pl.DataFrame(
        [(s, d(a), None if b is None else d(b)) for s, a, b in rows],
        schema={"security_id": pl.Int64, "valid_from": pl.Date, "valid_to": pl.Date},
        orient="row",
    )


def delist(rows: list[tuple[int, int, bool]]) -> pl.DataFrame:
    return pl.DataFrame(
        [(s, d(i), f) for s, i, f in rows],
        schema={"security_id": pl.Int64, "last_date": pl.Date, "forced": pl.Boolean},
        orient="row",
    )


NO_DIV = divs([])
ALL = members([(1, 0, None), (2, 0, None), (3, 0, None)])


def panel() -> pl.DataFrame:
    # asof d0 -> entry d1, exit d4. opens at d1 / d4:
    # s1 100 -> 110, s2 50 -> 50, s3 20 -> 19
    rows: list[tuple[int, int, float, float]] = []
    for sid, o1, o4 in [(1, 100.0, 110.0), (2, 50.0, 50.0), (3, 20.0, 19.0)]:
        rows += flat(sid, {i: o1 for i in range(0, 4)} | {i: o4 for i in range(4, 10)})
    return px(rows)


def get(df: pl.DataFrame, asof: int, sid: int) -> dict[str, Any]:
    r = df.filter((pl.col("asof_date") == d(asof)) & (pl.col("security_id") == sid))
    assert r.height == 1
    return r.to_dicts()[0]


def test_entry_exit_median_label_by_hand() -> None:
    out = labels(panel(), NO_DIV, ALL, [d(0)], DAYS, H)
    assert out.schema["label"] == pl.Int8
    assert out.height == 3
    assert get(out, 0, 1)["fwd_ret"] == approx(0.10)
    assert get(out, 0, 2)["fwd_ret"] == approx(0.0)
    assert get(out, 0, 3)["fwd_ret"] == approx(-0.05)
    assert all(r["universe_median"] == approx(0.0) for r in out.to_dicts())
    assert [get(out, 0, s)["label"] for s in (1, 2, 3)] == [1, 0, 0]  # tie with median -> 0
    assert not out["delisted"].any()


def test_dividend_window() -> None:
    # s1: ex on entry day d1 (no), d2 (yes, 2.0), d4 = exit day (yes, 1.0), d5 (no, 9.0)
    dv = divs([(1, 1, 7.0), (1, 2, 2.0), (1, 4, 1.0), (1, 5, 9.0)])
    out = labels(panel(), dv, ALL, [d(0)], DAYS, H)
    assert get(out, 0, 1)["fwd_ret"] == approx((110 + 3) / 100 - 1)
    assert get(out, 0, 2)["fwd_ret"] == approx(0.0)


def test_universe_membership_by_date() -> None:
    m = members([(1, 0, None), (2, 0, None), (3, 1, None)])  # s3 joins after asof d0
    out = labels(panel(), NO_DIV, m, [d(0)], DAYS, H)
    assert sorted(out["security_id"].to_list()) == [1, 2]
    assert out["universe_median"][0] == approx(0.05)  # median of 0.10 and 0.0
    assert [get(out, 0, s)["label"] for s in (1, 2)] == [1, 0]
    # valid_to is exclusive: s2 leaves on d3, so it is in on d2 but out on d3
    m2 = members([(1, 0, None), (2, 0, 3), (3, 0, None)])
    assert 2 in labels(panel(), NO_DIV, m2, [d(2)], DAYS, 1)["security_id"].to_list()
    assert 2 not in labels(panel(), NO_DIV, m2, [d(3)], DAYS, 1)["security_id"].to_list()


def test_forced_delisting_is_minus_one() -> None:
    p = px(
        flat(1, {i: 100.0 for i in range(10)})
        + flat(2, {i: 50.0 for i in range(10)})
        + flat(3, {i: 20.0 for i in range(0, 3)})  # s3 stops trading after d2
    )
    out = labels(p, NO_DIV, ALL, [d(0)], DAYS, H, delist([(3, 2, True)]))
    r = get(out, 0, 3)
    assert r["fwd_ret"] == -1.0
    assert r["delisted"] is True
    assert r["universe_median"] == approx(0.0)
    assert r["label"] == 0


def test_voluntary_delisting_uses_last_close_and_dividends() -> None:
    p = px(
        flat(1, {i: 100.0 for i in range(10)})
        + flat(2, {i: 50.0 for i in range(10)})
        + [(3, 1, 20.0, 20.0), (3, 2, 21.0, 22.0)]  # last close 22 on d2
    )
    dv = divs([(3, 2, 1.0), (3, 3, 5.0)])  # d3 is after last_date: ignored
    out = labels(p, dv, ALL, [d(0)], DAYS, H, delist([(3, 2, False)]))
    r = get(out, 0, 3)
    assert r["fwd_ret"] == approx((22 + 1) / 20 - 1)
    assert r["delisted"] is True
    assert r["label"] == 1  # 0.15 > median 0.0


def test_missing_exit_open_slips_to_next_open() -> None:
    # s3 suspended on exit day d4 and d5; first open after is d6 (18.0), a loser
    p = px(flat(1, {i: 100.0 for i in range(10)}) + flat(2, {i: 50.0 for i in range(10)}))
    p = p.vstack(px(flat(3, {1: 20.0, 2: 20.0, 3: 20.0, 6: 18.0, 7: 18.0})))
    dv = divs([(3, 6, 1.0), (3, 7, 5.0)])  # only the d6 dividend is inside (entry, d6]
    out = labels(p, dv, ALL, [d(0)], DAYS, H)
    assert sorted(out["security_id"].to_list()) == [1, 2, 3]
    r = get(out, 0, 3)
    assert r["fwd_ret"] == approx((18 + 1) / 20 - 1)
    assert r["exit_slipped"] is True and r["delisted"] is False
    assert not get(out, 0, 1)["exit_slipped"]
    # no open within max_exit_slip trading days -> excluded
    out = labels(p, dv, ALL, [d(0)], DAYS, H, max_exit_slip=1)
    assert sorted(out["security_id"].to_list()) == [1, 2]
    q = px(flat(1, {i: 100.0 for i in range(10)}) + flat(3, {i: 20.0 for i in range(4)}))
    assert labels(q, NO_DIV, ALL, [d(0)], DAYS, H)["security_id"].to_list() == [1]
    # a delisting record whose last_date is not before the exit day does not change that
    out = labels(q, NO_DIV, ALL, [d(0)], DAYS, H, delist([(3, 4, True)]))
    assert out["security_id"].to_list() == [1]


def test_missing_entry_open_is_excluded_even_if_delisted() -> None:
    p = px(flat(1, {i: 100.0 for i in range(10)}) + flat(3, {i: 20.0 for i in range(2, 10)}))
    out = labels(p, NO_DIV, ALL, [d(0)], DAYS, H, delist([(3, 2, True)]))
    assert out["security_id"].to_list() == [1]


def test_exit_beyond_calendar_is_excluded() -> None:
    # asof d5 -> entry d6, exit d9 (last day, kept); asof d6 -> exit index 10 (dropped)
    out = labels(panel(), NO_DIV, ALL, [d(5), d(6), d(9)], DAYS, H)
    assert set(out["asof_date"].to_list()) == {d(5)}
    assert get(out, 5, 1)["fwd_ret"] == approx(0.0)


def test_non_trading_asof_enters_next_trading_day() -> None:
    days = [x for x in DAYS if x != d(1)]  # d1 is a holiday
    rows = [(s, i, s * o, s * o) for s in (1, 2) for i, o in [(2, 100.0), (3, 1.0), (4, 1.0)]]
    rows += [(s, 5, s * 120.0, s * 120.0) for s in (1, 2)]
    out = labels(px(rows), NO_DIV, members([(1, 0, None), (2, 0, None)]), [d(1)], days, 3)
    # entry = d2 (first trading day after the holiday), exit = d5
    assert get(out, 1, 1)["fwd_ret"] == approx(0.2)


def split_panel() -> pl.DataFrame:
    # asof d0, entry d1, exit d4. s1 trades raw 100 before a 2:1 split on d3, 52 raw after.
    # Adjusted (as of the fetch date) pre-split prices are halved: entry 50, exit 52.
    rows = flat(1, {0: 50.0, 1: 50.0, 2: 50.0, 3: 51.0, 4: 52.0, 5: 52.0})
    rows += flat(2, {i: 10.0 for i in range(10)}) + flat(3, {i: 10.0 for i in range(10)})
    return px(rows)


def test_split_in_window_with_prior_dividend() -> None:
    sf = pl.DataFrame(
        {"security_id": [1], "ex_date": [d(3)], "factor": [2.0]},
        schema={"security_id": pl.Int64, "ex_date": pl.Date, "factor": pl.Float64},
    )
    # raw dividend 4.0 on d2 (before the split) is 2.0 on the adjusted basis;
    # one of 1.0 on d4 (after the split) is unchanged. (52 + 2 + 1) / 50 - 1
    dv = divs([(1, 2, 4.0), (1, 4, 1.0)])
    out = labels(split_panel(), dv, ALL, [d(0)], DAYS, H, split_factors=sf)
    assert get(out, 0, 1)["fwd_ret"] == approx(55 / 50 - 1)
    # without split factors the pre-split dividend is wrongly counted in full
    wrong = labels(split_panel(), dv, ALL, [d(0)], DAYS, H)
    assert get(wrong, 0, 1)["fwd_ret"] == approx(57 / 50 - 1)
    # raw basis takes dividends as given and refuses split factors
    raw = labels(split_panel(), dv, ALL, [d(0)], DAYS, H, price_basis="raw")
    assert get(raw, 0, 1)["fwd_ret"] == approx(57 / 50 - 1)
    with pytest.raises(ValueError, match="split_factors"):
        labels(split_panel(), dv, ALL, [d(0)], DAYS, H, split_factors=sf, price_basis="raw")
    with pytest.raises(ValueError, match="price_basis"):
        labels(split_panel(), dv, ALL, [d(0)], DAYS, H, price_basis="x")
