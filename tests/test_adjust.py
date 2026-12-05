"""WP B3: read-time split/bonus adjustment, hand-worked."""

from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from pi.store.adjust import adjust_prices, latest_actions

D = date


def prices(rows: list[tuple[date, int, float, int]]) -> pl.DataFrame:
    return pl.DataFrame(
        [
            {"trade_date": d, "security_id": s, "open": c, "high": c, "low": c, "close": c,
             "volume": v}
            for d, s, c, v in rows
        ],
        schema={
            "trade_date": pl.Date, "security_id": pl.Int64, "open": pl.Float64,
            "high": pl.Float64, "low": pl.Float64, "close": pl.Float64, "volume": pl.Int64,
        },
    )  # fmt: skip


def actions(*rows: tuple[int, date, str, int | None, int | None]) -> pl.DataFrame:
    return pl.DataFrame(
        list(rows),
        schema={
            "security_id": pl.Int64, "ex_date": pl.Date, "action_type": pl.String,
            "ratio_new": pl.Int64, "ratio_old": pl.Int64,
        },
        orient="row",
    )  # fmt: skip


P = prices([(D(2026, 11, 20), 1, 1000.0, 100), (D(2026, 11, 23), 1, 200.0, 500)])
EX = D(2026, 11, 23)


def closes(df: pl.DataFrame, sec: int = 1) -> list[float]:
    return df.filter(pl.col("security_id") == sec).sort("trade_date")["close"].to_list()


def test_split_makes_prices_continuous_across_ex_date() -> None:
    out = adjust_prices(P, actions((1, EX, "split", 5, 1)), D(2026, 11, 30))
    assert closes(out) == [200.0, 200.0]
    assert out["volume"].to_list() == [500, 500]  # 100 * 5; the ex-date row is unchanged
    assert out.schema == P.schema


def test_bonus_one_to_one_halves_earlier_prices_and_doubles_volume() -> None:
    out = adjust_prices(P, actions((1, EX, "bonus", 1, 1)), D(2026, 11, 30))
    assert closes(out) == [500.0, 200.0]
    assert out["volume"].to_list() == [200, 500]
    assert out["open"].to_list() == [500.0, 200.0] and out["high"][0] == 500.0


def test_bonus_two_to_one_factor_is_three() -> None:
    out = adjust_prices(P, actions((1, EX, "bonus", 2, 1)), D(2026, 11, 30))
    assert closes(out)[0] == pytest.approx(1000 / 3)


def test_action_on_ex_date_is_applied_as_of_that_day() -> None:
    out = adjust_prices(P, actions((1, EX, "split", 5, 1)), EX)
    assert closes(out) == [200.0, 200.0]


def test_two_actions_compound() -> None:
    p = prices(
        [
            (D(2026, 1, 5), 1, 1200.0, 10),
            (D(2026, 6, 1), 1, 600.0, 20),
            (D(2026, 9, 1), 1, 200.0, 40),
        ]
    )
    a = actions((1, D(2026, 3, 1), "bonus", 1, 1), (1, D(2026, 8, 1), "split", 3, 1))
    out = adjust_prices(p, a, D(2026, 12, 1)).sort("trade_date")
    # Jan: /2 /3 = 200; Jun: /3 = 200; Sep: untouched.
    assert out["close"].to_list() == [200.0, 200.0, 200.0]
    assert out["volume"].to_list() == [60, 60, 40]


def test_action_after_as_of_has_no_effect() -> None:
    out = adjust_prices(P, actions((1, EX, "split", 5, 1)), D(2026, 11, 22))
    assert out.equals(P)


def test_only_applicable_actions_among_several() -> None:
    a = actions((1, EX, "split", 5, 1), (1, D(2027, 1, 1), "bonus", 1, 1))
    assert closes(adjust_prices(P, a, D(2026, 12, 1))) == [200.0, 200.0]


def test_other_securities_untouched() -> None:
    p = prices([(D(2026, 11, 20), 1, 1000.0, 100), (D(2026, 11, 20), 2, 50.0, 7)])
    out = adjust_prices(p, actions((1, EX, "split", 5, 1)), D(2026, 11, 30))
    assert closes(out, 1) == [200.0]
    assert closes(out, 2) == [50.0]
    assert out.filter(pl.col("security_id") == 2)["volume"].to_list() == [7]


def test_dividends_and_other_types_are_ignored() -> None:
    a = actions((1, EX, "dividend", None, None), (1, EX, "rights", None, None))
    assert adjust_prices(P, a, D(2026, 12, 1)).equals(P)


@pytest.mark.parametrize("kind", ["split", "bonus"])
@pytest.mark.parametrize("ratio", [(None, 1), (1, None), (0, 1), (1, 0)])
def test_missing_or_zero_ratio_raises(kind: str, ratio: tuple[int | None, int | None]) -> None:
    with pytest.raises(ValueError, match="ratio"):
        adjust_prices(P, actions((1, EX, kind, *ratio)), D(2026, 12, 1))


def test_invalid_ratio_after_as_of_is_not_checked() -> None:
    adjust_prices(P, actions((1, EX, "split", None, None)), D(2026, 11, 22))


def test_duplicate_split_rows_raise() -> None:
    a = actions((1, EX, "split", 2, 1), (1, EX, "split", 2, 1))
    with pytest.raises(ValueError, match="duplicate"):
        adjust_prices(P, a, D(2026, 12, 1))


def test_latest_actions_dedupes_snapshots_so_factor_is_two_not_four() -> None:
    def row(ld: date, purpose: str, typ: str) -> dict[str, object]:
        split = typ == "split"
        return {
            "list_date": ld, "symbol": "AAA", "series": "EQ", "purpose": purpose,
            "action_type": typ, "ex_date": EX, "security_id": 1,
            "ratio_new": 2 if split else None, "ratio_old": 1 if split else None,
        }  # fmt: skip

    snaps = pl.DataFrame(
        [
            row(D(2026, 11, 1), "Split 2:1", "split"),
            row(D(2026, 11, 10), "Split 2:1", "split"),
            row(D(2026, 11, 10), "Interim Rs 5", "dividend"),
            row(D(2026, 11, 10), "Special Rs 5", "dividend"),
        ],
        schema_overrides={"ratio_new": pl.Int64, "ratio_old": pl.Int64},
    )
    latest = latest_actions(snaps)
    assert latest.height == 3 and latest.filter(pl.col("action_type") == "split").height == 1
    assert closes(adjust_prices(P, latest, D(2026, 12, 1))) == [500.0, 200.0]
    with pytest.raises(ValueError, match="duplicate"):
        adjust_prices(P, snaps, D(2026, 12, 1))


def test_fractional_ratios() -> None:
    out = adjust_prices(P, actions((1, EX, "split", 1, 10)), D(2026, 12, 1))
    assert closes(out)[0] == pytest.approx(10000.0)
