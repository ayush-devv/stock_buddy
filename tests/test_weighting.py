"""WP A2: risk-based weighting on made-up covariances, hand-checked."""

from __future__ import annotations

import numpy as np
import pytest

from pi.analytics import weighting as wt
from pi.analytics.series import InsufficientHistory
from pi.config import WeightingRules

approx = pytest.approx
RULES = WeightingRules(max_weight=0.40, min_history_days=120)


def _random_cov(n: int = 5, seed: int = 11) -> np.ndarray:
    a = np.random.default_rng(seed).normal(size=(n, n))
    return a @ a.T + 0.5 * np.eye(n)


def test_inverse_vol_hand_worked() -> None:
    cov = np.diag([0.1**2, 0.2**2])  # 1/0.1 = 10, 1/0.2 = 5 -> 2/3, 1/3
    assert wt.inverse_vol(cov) == approx([2 / 3, 1 / 3])


def test_erc_on_diagonal_equals_inverse_vol() -> None:
    cov = np.diag([0.1**2, 0.2**2])
    assert wt.equal_risk_contribution(cov) == approx([2 / 3, 1 / 3], abs=1e-8)
    cov3 = np.diag([0.01, 0.04, 0.09])  # sigma 0.1, 0.2, 0.3 -> 6:3:2 over 11
    assert wt.equal_risk_contribution(cov3) == approx([6 / 11, 3 / 11, 2 / 11], abs=1e-8)


def test_identical_covariance_gives_equal_weights() -> None:
    cov = 0.01 * np.eye(4) + 0.01  # equal weights are the unique optimum
    for w in (wt.inverse_vol(cov), wt.equal_risk_contribution(cov), wt.min_variance(cov, 0.5)):
        assert w == approx([0.25] * 4, abs=1e-6)


def test_two_asset_min_variance_closed_form() -> None:
    # var 0.04 and 0.09, cov 0.01: w1 = (0.09 - 0.01) / (0.04 + 0.09 - 0.02) = 8/11
    cov = np.array([[0.04, 0.01], [0.01, 0.09]])
    assert wt.min_variance(cov, 1.0) == approx([8 / 11, 3 / 11], abs=1e-6)


def test_cap_binds_and_is_respected() -> None:
    cov = np.diag([0.01, 0.04, 0.09])  # unconstrained: 100:25:11.1 -> w1 = 0.73
    assert wt.min_variance(cov, 1.0)[0] > 0.7
    w = wt.min_variance(cov, 0.4)  # two assets at the cap, the third takes the 0.2 left
    assert w == approx([0.4, 0.4, 0.2], abs=1e-6)
    assert w.max() <= 0.4 + 1e-8


def test_infeasible_cap_raises() -> None:
    with pytest.raises(wt.CapInfeasible, match="at least ceil.1/max_weight. = 3 holdings") as e:
        wt.min_variance(np.eye(2), 0.4)  # 2 x 0.4 < 1
    assert "max_weight 0.40; use 'erc' or 'inverse_vol'" in str(e.value)


def test_cap_exactly_feasible() -> None:
    cov = 0.01 * np.eye(4) + 0.01
    assert wt.min_variance(cov, 0.25) == approx([0.25] * 4, abs=1e-8)


def test_single_holding() -> None:
    cov = np.array([[0.04]])
    assert wt.inverse_vol(cov) == approx([1.0])
    assert wt.equal_risk_contribution(cov) == approx([1.0])
    with pytest.raises(wt.CapInfeasible):
        wt.min_variance(cov, 0.4)


def test_exceeds_cap_flag() -> None:
    rets = np.random.default_rng(2).normal(0, 0.01, (200, 3))
    rets[:, 0] *= 0.2  # a very quiet stock: inverse-vol puts well over 40% on it
    vals = {1: 1.0, 2: 1.0, 3: 1.0}
    iv = wt.suggest([1, 2, 3], vals, rets, "inverse_vol", RULES, 1.0)
    assert iv.holdings[0].target_weight > 0.4 and iv.holdings[0].exceeds_cap
    assert not iv.holdings[1].exceeds_cap
    mv = wt.suggest([1, 2, 3], vals, rets, "min_variance", RULES, 1.0)
    assert not any(h.exceeds_cap for h in mv.holdings)


def test_erc_risk_contributions_equal() -> None:
    cov = _random_cov()
    w = wt.equal_risk_contribution(cov)
    rc = w * (cov @ w)
    assert rc / rc.sum() == approx([0.2] * 5, abs=1e-6)
    assert not np.allclose(w, 0.2)  # the covariance is not trivial


def test_erc_raises_when_not_converged() -> None:
    with pytest.raises(RuntimeError, match="converge"):
        wt.equal_risk_contribution(_random_cov(), max_iter=1)


@pytest.mark.parametrize("method", ["inverse_vol", "erc", "min_variance"])
def test_weights_non_negative_and_sum_to_one(method: wt.Method) -> None:
    w = wt.target_weights(_random_cov(6, seed=3), method, 0.4)
    assert np.all(w >= 0)
    assert w.sum() == approx(1.0, abs=1e-9)


def test_bad_covariance_rejected() -> None:
    with pytest.raises(ValueError, match="positive variances"):
        wt.inverse_vol(np.diag([0.01, 0.0]))
    with pytest.raises(ValueError, match="square"):
        wt.inverse_vol(np.ones((2, 3)))


def _rets(days: int, cols: int = 2) -> np.ndarray:
    base = np.random.default_rng(5).normal(0, 0.01, days)
    return np.column_stack([base] * cols)  # identical columns -> identical covariance


def test_suggest_refuses_short_history() -> None:
    with pytest.raises(InsufficientHistory):
        wt.suggest([1, 2], {1: 500.0, 2: 500.0}, _rets(119), "erc", RULES, 5000.0)


def test_suggest_rupee_differences_and_actionable() -> None:
    # Identical columns -> equal target weights 0.5 / 0.5 on 1000 total
    vals = {1: 700.0, 2: 300.0}
    rep = wt.suggest([1, 2], vals, _rets(150), "inverse_vol", RULES, 150.0)
    a, b = rep.holdings
    assert (a.current_weight, a.target_weight) == approx((0.7, 0.5))
    assert a.diff_inr == approx(-200.0) and a.actionable
    assert b.diff_inr == approx(200.0) and b.actionable
    small = wt.suggest([1, 2], vals, _rets(150), "inverse_vol", RULES, 250.0)
    assert not any(h.actionable for h in small.holdings)
    assert sum(h.diff_inr for h in small.holdings) == approx(0.0, abs=1e-9)
    assert small.target_contribution == approx({1: 0.5, 2: 0.5})
    assert small.target_vol <= small.current_vol  # 50/50 is the lowest-vol split here
    assert small.cap_applied is None


def test_suggest_cap_applies_to_min_variance_only() -> None:
    rets = np.random.default_rng(2).normal(0, 0.01, (200, 3))
    rets[:, 2] *= 3  # a noisy third stock
    vals = {1: 1.0, 2: 1.0, 3: 1.0}
    mv = wt.suggest([1, 2, 3], vals, rets, "min_variance", RULES, 1.0)
    assert mv.cap_applied == 0.40
    assert max(h.target_weight for h in mv.holdings) <= 0.40 + 1e-8
    iv = wt.suggest([1, 2, 3], vals, rets, "inverse_vol", RULES, 1.0)
    assert iv.cap_applied is None


def test_method_name_validated() -> None:
    with pytest.raises(ValueError, match="unknown method"):
        wt.suggest([1, 2], {1: 1.0, 2: 1.0}, _rets(150), "magic", RULES, 1.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unknown method"):
        wt.target_weights(np.eye(2), "magic")  # type: ignore[arg-type]
