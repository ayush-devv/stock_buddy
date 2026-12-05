"""Track A1: factor exposure on made-up price series, hand-checked."""

from __future__ import annotations

import math

import numpy as np
import pytest

from pi.analytics import factors as f
from pi.config import FactorRules

approx = pytest.approx
RULES = FactorRules(winsor_z=3.0, min_coverage=0.6)
A = 1 / 1.4826  # one robust-z unit when MAD is 0.02 and the deviation is 0.02


def flat_then(last: float, n: int = 300) -> list[float]:
    """100 for n-1 days, then `last`. Its 52-week-high distance is last/100 - 1 (last <= 100)."""
    return [100.0] * (n - 1) + [last]


# Five stocks whose high_52w values are 0, -0.02, -0.04, -0.06, -0.20.
UNIVERSE = {
    1: flat_then(100),
    2: flat_then(98),
    3: flat_then(96),
    4: flat_then(94),
    5: flat_then(80),
}
# Hand-worked z for that column: median -0.04, |dev| = .04 .02 0 .02 .16, MAD = .02,
# scale = 1.4826 * .02, so z = (x + .04) / (1.4826 * .02):
#   stock 1: .04 -> 2A, stock 2: .02 -> A, stock 3: 0, stock 4: -A,
#   stock 5: -.16 -> -5.39, clipped to -3.
Z = {1: 2 * A, 2: A, 3: 0.0, 4: -A, 5: -3.0}


# ------------------------------------------------------------------------------ robust_z


def test_robust_z_hand_worked() -> None:
    # {1, 2, 3, 4, 10}: median 3; |dev| = 2 1 0 1 7, sorted 0 1 1 2 7, MAD = 1.
    z = f.robust_z({1: 1.0, 2: 2.0, 3: 3.0, 4: 4.0, 5: 10.0}, 3.0)
    assert z[1] == approx(-2 / 1.4826)  # -1.3490
    assert z[2] == approx(-1 / 1.4826)  # -0.6745
    assert z[3] == approx(0.0)
    assert z[4] == approx(1 / 1.4826)
    assert z[5] == approx(3.0)  # 7 / 1.4826 = 4.72, clipped to winsor 3


def test_robust_z_clips_both_tails() -> None:
    z = f.robust_z({1: -10.0, 2: 2.0, 3: 3.0, 4: 4.0, 5: 10.0}, 2.0)
    assert z[1] == -2.0
    assert z[5] == 2.0
    assert z[3] == approx(0.0)


def test_robust_z_zero_mad_falls_back_to_mean_deviation() -> None:
    # [5, 5, 5, 5, 9]: median 5, |dev| = 0 0 0 0 4, MAD = 0. Fallback scale =
    # 1.2533 * mean|dev| = 1.2533 * 0.8 = 1.00264, so the 9 has z = 4 / 1.00264 = 3.989.
    vals = {1: 5.0, 2: 5.0, 3: 5.0, 4: 5.0, 5: 9.0}
    z = f.robust_z(vals, 10.0)
    assert z[5] == approx(4 / 1.00264)
    assert [z[i] for i in (1, 2, 3, 4)] == [0.0] * 4
    assert f.robust_z(vals, 3.0)[5] == 3.0  # clipped at winsor 3


def test_robust_z_all_identical_gives_zero() -> None:
    assert f.robust_z({1: 5.0, 2: 5.0, 3: 5.0, 4: 5.0}, 3.0) == dict.fromkeys((1, 2, 3, 4), 0.0)


def test_invalid_price_series_is_unavailable_not_fatal() -> None:
    bad = flat_then(97)
    bad[10] = math.nan
    r = f.factor_report({**UNIVERSE, 8: bad}, {1: 0.5, 2: 0.5}, RULES)
    assert r.insufficient == (8,)
    assert all(math.isnan(v) for v in f.raw_factors(bad).values())
    assert r.factors["high_52w"].portfolio == approx(0.5 * Z[1] + 0.5 * Z[2])


def test_robust_z_needs_three_values() -> None:
    z = f.robust_z({1: 1.0, 2: 2.0, 3: math.nan}, 3.0)
    assert all(math.isnan(v) for v in z.values())
    assert set(z) == {1, 2, 3}


def test_robust_z_excludes_nan_from_median_and_mad() -> None:
    z = f.robust_z({1: 1.0, 2: 2.0, 3: 3.0, 4: 4.0, 5: 10.0, 6: math.nan}, 3.0)
    assert math.isnan(z[6])
    # Same statistics as without the NaN (median 3, MAD 1).
    assert z[1] == approx(-2 / 1.4826)
    assert z[5] == approx(3.0)


# ---------------------------------------------------------------------------- factor_report


def test_portfolio_exposure_is_weighted_mean_of_z() -> None:
    w = {1: 0.5, 2: 0.3, 5: 0.2}
    r = f.factor_report(UNIVERSE, w, RULES).factors["high_52w"]
    assert r.holdings == approx({1: Z[1], 2: Z[2], 5: Z[5]})
    # .5 * 2A + .3 * A + .2 * (-3) = 1.3A - .6
    assert r.portfolio == approx(1.3 * A - 0.6)
    assert r.coverage == approx(1.0)
    assert not r.flagged


def test_benchmark_is_equal_weighted_universe_mean_and_active_is_difference() -> None:
    r = f.factor_report(UNIVERSE, {1: 0.5, 2: 0.3, 5: 0.2}, RULES).factors["high_52w"]
    # (2A + A + 0 - A - 3) / 5 = (2A - 3) / 5
    assert r.benchmark == approx((2 * A - 3) / 5)
    assert r.active == approx((1.3 * A - 0.6) - (2 * A - 3) / 5)


def test_weights_need_not_sum_to_one() -> None:
    r = f.factor_report(UNIVERSE, {1: 50.0, 2: 30.0, 5: 20.0}, RULES).factors["high_52w"]
    assert r.portfolio == approx(1.3 * A - 0.6)
    assert r.coverage == approx(1.0)


def test_missing_history_renormalises_and_lowers_coverage() -> None:
    universe = {**UNIVERSE, 6: flat_then(50, n=100)}  # 100 days: no 52-week window
    r = f.factor_report(universe, {1: 0.7, 6: 0.3}, RULES)
    h = r.factors["high_52w"]
    assert math.isnan(h.holdings[6])
    assert h.portfolio == approx(Z[1])  # 0.7 * 2A / 0.7: stock 6 dropped, weights renormalised
    assert h.coverage == approx(0.7)
    assert not h.flagged  # 0.7 >= 0.6
    assert r.insufficient == (6,)
    # The NaN stock is out of the universe statistics too: benchmark unchanged.
    assert h.benchmark == approx((2 * A - 3) / 5)


def test_coverage_below_minimum_is_flagged() -> None:
    universe = {**UNIVERSE, 6: flat_then(50, n=100)}
    h = f.factor_report(universe, {1: 0.5, 6: 0.5}, RULES).factors["high_52w"]
    assert h.coverage == approx(0.5)  # 0.5 < 0.6
    assert h.flagged
    assert h.portfolio == approx(Z[1])


def test_no_holding_has_data_gives_nan_and_flag() -> None:
    universe = {**UNIVERSE, 6: flat_then(50, n=100)}
    h = f.factor_report(universe, {6: 1.0}, RULES).factors["high_52w"]
    assert math.isnan(h.portfolio)
    assert math.isnan(h.active)
    assert h.coverage == 0.0
    assert h.flagged
    assert not math.isnan(h.benchmark)


def test_short_series_never_raises_and_is_reported() -> None:
    universe = {**UNIVERSE, 7: [100.0, 101.0]}
    r = f.factor_report(universe, {1: 1.0}, RULES)
    assert r.insufficient == (7,)
    assert set(r.factors) == set(f.FACTORS)


def test_holdings_outside_universe_raise() -> None:
    with pytest.raises(ValueError, match="not in the universe"):
        f.factor_report(UNIVERSE, {1: 0.5, 99: 0.5}, RULES)


def test_bad_weights_raise() -> None:
    with pytest.raises(ValueError, match="weights"):
        f.factor_report(UNIVERSE, {}, RULES)
    with pytest.raises(ValueError, match="weights"):
        f.factor_report(UNIVERSE, {1: -0.5, 2: 1.0}, RULES)


# ------------------------------------------------------------------------- series factors


def noisy_universe(seed: int = 11, n: int = 320) -> dict[int, np.ndarray]:
    """Same standard-normal shocks scaled by different daily sigmas, so volatility is
    strictly ordered: stock 1 calmest, stock 5 wildest."""
    shocks = np.random.default_rng(seed).standard_normal(n - 1)
    sigmas = {1: 0.005, 2: 0.01, 3: 0.015, 4: 0.02, 5: 0.03}
    return {
        i: 100 * np.exp(np.concatenate([[0.0], np.cumsum(s * shocks)])) for i, s in sigmas.items()
    }


def test_low_vol_is_negative_vol_so_calmer_scores_higher() -> None:
    u = noisy_universe()
    calm, wild = f.raw_factors(u[1])["low_vol"], f.raw_factors(u[5])["low_vol"]
    assert calm < 0 and wild < 0  # minus an annualised vol
    assert calm > wild
    assert calm / wild == approx(0.005 / 0.03, rel=0.02)  # ~ sigma ratio (simple vs log)
    h = f.factor_report(u, {1: 0.5, 5: 0.5}, RULES).factors["low_vol"].holdings
    assert h[1] > h[5]


def test_raw_factors_match_definitions() -> None:
    p = [100.0 + i for i in range(300)]  # straight line up
    r = f.raw_factors(p)
    assert r["momentum"] == approx(p[-22] / p[-253] - 1)
    assert r["high_52w"] == approx(0.0)  # last close is the high
    assert r["trend"] == approx(p[-1] / np.mean(p[-200:]) - 1)
    assert r["low_vol"] < 0


def test_no_look_ahead() -> None:
    u = noisy_universe()
    d = 290
    # Honest scope: the API only takes prices up to D, so this shows the scores are a
    # deterministic function of the truncated slice, not that the code defends against
    # look-ahead. Keeping future data out is the caller's job (store.as_of).
    altered = {i: p.copy() for i, p in u.items()}
    for p in altered.values():
        p[d:] *= 3.0  # rewrite everything after D
    w = {1: 0.4, 3: 0.4, 5: 0.2}
    at_d = f.factor_report({i: p[:d] for i, p in u.items()}, w, RULES)
    at_d_altered = f.factor_report({i: p[:d] for i, p in altered.items()}, w, RULES)
    assert at_d == at_d_altered
    # The alteration is not vacuous: with the tail included, the scores do move.
    assert f.factor_report(u, w, RULES) != f.factor_report(altered, w, RULES)
