"""WP C2: features use only data up to the sample date; short history gives NaN."""

from __future__ import annotations

import math
from datetime import date, timedelta

import numpy as np
import polars as pl
import pytest

from pi.analytics.factors import FACTORS
from pi.model.features import features

approx = pytest.approx
N = 300
DAYS = [date(2022, 1, 3) + timedelta(days=i) for i in range(N)]


def frame(series: dict[int, list[float]]) -> pl.DataFrame:
    rows = [(DAYS[i], sid, c, c) for sid, cs in series.items() for i, c in enumerate(cs)]
    return pl.DataFrame(
        rows,
        schema={
            "trade_date": pl.Date,
            "security_id": pl.Int64,
            "open": pl.Float64,
            "close": pl.Float64,
        },
        orient="row",
    )


def walk(seed: int, n: int = N) -> list[float]:
    return list(100 * np.cumprod(1 + np.random.default_rng(seed).normal(0.0005, 0.01, n)))


def test_matches_factor_definitions_by_hand() -> None:
    p = walk(1)
    out = features(frame({1: p}), [DAYS[280]], DAYS)
    assert out.columns == ["asof_date", "security_id", *FACTORS]
    r = out.to_dicts()[0]
    c = np.array(p[:281])
    assert r["asof_date"] == DAYS[280] and r["security_id"] == 1
    assert r["momentum"] == approx(c[-1 - 21] / c[-1 - 252] - 1)
    assert r["high_52w"] == approx(c[-1] / c[-252:].max() - 1)
    assert r["trend"] == approx(c[-1] / c[-200:].mean() - 1)
    rets = c[-252:] / c[-253:-1] - 1
    assert r["low_vol"] == approx(-np.std(rets, ddof=1) * math.sqrt(252))


def test_no_future_data_is_used() -> None:
    base = {1: walk(1), 2: walk(2)}
    asof = DAYS[270]
    a = features(frame(base), [asof], DAYS)
    changed = {k: v[:271] + [v[-1] * 50 + i for i in range(N - 271)] for k, v in base.items()}
    assert a.equals(features(frame(changed), [asof], DAYS))
    # truncating the data at asof gives the same answer too
    assert a.equals(features(frame({k: v[:271] for k, v in base.items()}), [asof], DAYS))


def test_short_history_is_nan_not_error() -> None:
    out = features(frame({1: walk(1, 100)}), [DAYS[99]], DAYS)
    r = out.to_dicts()[0]
    assert all(math.isnan(r[f]) for f in FACTORS)  # 100 closes: below every window


def test_trend_available_before_full_year() -> None:
    r = features(frame({1: walk(1)}), [DAYS[210]], DAYS).to_dicts()[0]
    assert math.isfinite(r["trend"])
    assert math.isnan(r["momentum"]) and math.isnan(r["low_vol"]) and math.isnan(r["high_52w"])


def test_multiple_dates_and_stock_without_close_on_asof() -> None:
    p = frame({1: walk(1)})
    gap = p.filter(pl.col("trade_date") != DAYS[270])
    out = features(gap, [DAYS[260], DAYS[270], DAYS[271]], DAYS)
    assert out["asof_date"].to_list() == [DAYS[260], DAYS[271]]


def test_empty_when_no_rows() -> None:
    out = features(frame({1: walk(1, 10)}), [DAYS[200]], DAYS)
    assert out.height == 0 and out.columns == ["asof_date", "security_id", *FACTORS]
