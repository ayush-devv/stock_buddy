"""Risk-based weighting suggestions (WP A2, architecture §5).

- Three long-only weightings built from risk alone: inverse volatility, equal risk
  contribution (ERC) and minimum variance. The covariance is the Ledoit-Wolf one from
  `portfolio.shrunk_covariance`.
- ERC uses cyclical coordinate descent (Griveau-Billion, Richard and Roncalli 2013) on
  0.5 w'Sw - (1/n) sum(log w). Minimum variance uses SLSQP and is the only method that
  applies the `max_weight` cap; inverse-vol and ERC are left as the maths gives them.
- Advisory only: this module never produces orders. No return forecasts are used. Cost,
  tax and the guard are applied later by `decide`; a rupee difference under
  `min_sell_inr` is only marked as too small to act on.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, get_args

import numpy as np
from numpy.typing import ArrayLike, NDArray
from scipy.optimize import minimize

from pi.analytics.portfolio import shrunk_covariance, weights
from pi.analytics.series import TRADING_DAYS, InsufficientHistory
from pi.config import WeightingRules

Method = Literal["inverse_vol", "erc", "min_variance"]
_BOUND_TOL = 1e-8


class CapInfeasible(ValueError):
    """n x max_weight < 1: no long-only fully-invested portfolio respects the cap."""


def _check_cov(cov: ArrayLike) -> NDArray[np.float64]:
    c = np.asarray(cov, dtype=np.float64)
    if c.ndim != 2 or c.shape[0] != c.shape[1] or c.shape[0] == 0:
        raise ValueError("covariance must be a non-empty square matrix")
    if not np.all(np.isfinite(c)):
        raise ValueError("covariance contains NaN or inf")
    if np.any(np.diag(c) <= 0):
        raise ValueError("covariance needs positive variances")
    return c


def inverse_vol(cov: ArrayLike) -> NDArray[np.float64]:
    """Weights proportional to 1 / sigma_i; correlations are ignored."""
    inv = 1.0 / np.sqrt(np.diag(_check_cov(cov)))
    return inv / inv.sum()


def equal_risk_contribution(
    cov: ArrayLike, tol: float = 1e-10, max_iter: int = 10_000
) -> NDArray[np.float64]:
    """Long-only weights, sum 1, with w_i (Sw)_i equal for all i.

    Stops when every risk contribution is within `tol` (relative) of the mean; raises
    RuntimeError if that is not reached in `max_iter` sweeps."""
    c = _check_cov(cov)
    n = c.shape[0]
    x = inverse_vol(c)
    budget = 1.0 / n
    for _ in range(max_iter):
        for i in range(n):
            b = float(c[i] @ x - c[i, i] * x[i])  # sum over j != i
            x[i] = (-b + math.sqrt(b * b + 4.0 * c[i, i] * budget)) / (2.0 * c[i, i])
        w = x / x.sum()
        rc = w * (c @ w)
        if np.max(np.abs(rc - rc.mean())) <= tol * rc.mean():
            return w
    raise RuntimeError(f"ERC did not converge in {max_iter} sweeps")


def min_variance(cov: ArrayLike, max_weight: float) -> NDArray[np.float64]:
    """Long-only minimum variance, sum 1, 0 <= w_i <= max_weight (SLSQP)."""
    c = _check_cov(cov)
    n = c.shape[0]
    if n * max_weight < 1.0 - 1e-12:
        need = math.ceil(1.0 / max_weight - 1e-12)
        raise CapInfeasible(
            f"min-variance needs at least ceil(1/max_weight) = {need} holdings at max_weight "
            f"{max_weight:.2f}; use 'erc' or 'inverse_vol'"
        )
    scaled = c / np.mean(np.diag(c))  # daily covariances are ~1e-4; keep SLSQP well scaled
    res = minimize(
        lambda w: float(w @ scaled @ w),
        np.full(n, 1.0 / n),
        jac=lambda w: 2.0 * scaled @ w,
        bounds=[(0.0, max_weight)] * n,
        constraints=[{"type": "eq", "fun": lambda w: w.sum() - 1.0, "jac": lambda w: np.ones(n)}],
        method="SLSQP",
        options={"ftol": 1e-15, "maxiter": 1000},
    )
    if not res.success:
        raise RuntimeError(f"minimum-variance optimiser failed: {res.message}")
    w = np.clip(res.x, 0.0, None)
    w = w / w.sum()
    if np.any(w > max_weight + _BOUND_TOL):
        raise RuntimeError("minimum-variance weights violate the cap")
    return w


def target_weights(
    cov: ArrayLike, method: Method, max_weight: float | None = None
) -> NDArray[np.float64]:
    """Dispatch on method name. `max_weight` is used by min_variance only."""
    if method == "inverse_vol":
        return inverse_vol(cov)
    if method == "erc":
        return equal_risk_contribution(cov)
    if method == "min_variance":
        if max_weight is None:
            raise ValueError("min_variance needs max_weight")
        return min_variance(cov, max_weight)
    raise ValueError(f"unknown method {method!r}; use one of {get_args(Method)}")


@dataclass(frozen=True)
class HoldingSuggestion:
    security_id: int
    current_weight: float
    target_weight: float
    diff_inr: float  # target_weight x total - current value; positive means add
    actionable: bool  # False: too small to act on (under decide.min_sell_inr)
    exceeds_cap: bool  # target_weight > max_weight (only inverse_vol/erc can)


@dataclass(frozen=True)
class WeightingReport:
    method: str
    holdings: tuple[HoldingSuggestion, ...]
    current_vol: float  # annualised
    target_vol: float  # annualised
    target_contribution: dict[int, float]  # share of the target's risk, sums to 1
    shrinkage: float
    cap_applied: float | None  # max_weight, for min_variance only


def suggest(
    ids: list[int],
    current_values: Mapping[int, float],
    rets: ArrayLike,
    method: Method,
    rules: WeightingRules,
    min_sell_inr: float,
) -> WeightingReport:
    """Current holdings -> risk-based target weights and the rupee gap per holding.

    `rets` is days x stocks, columns in the order of `ids`. The `max_weight` cap applies to
    min_variance only."""
    if method not in get_args(Method):
        raise ValueError(f"unknown method {method!r}; use one of {get_args(Method)}")
    x = np.asarray(rets, dtype=np.float64)
    if x.ndim != 2 or x.shape[1] != len(ids):
        raise ValueError("rets must be days x len(ids)")
    if set(ids) != set(current_values) or len(set(ids)) != len(ids):
        raise ValueError("ids must match the holdings in current_values, without repeats")
    if x.shape[0] < rules.min_history_days:
        raise InsufficientHistory(
            f"{x.shape[0]} days of aligned history; need {rules.min_history_days}"
        )
    cov, shrink = shrunk_covariance(x)
    cap = rules.max_weight if method == "min_variance" else None
    target = target_weights(cov, method, cap)
    cur_w = weights(current_values)
    tgt_w = {i: float(t) for i, t in zip(ids, target, strict=True)}
    total = sum(current_values.values())
    rows = []
    for i in ids:
        diff = tgt_w[i] * total - current_values[i]
        over = tgt_w[i] > rules.max_weight + _BOUND_TOL
        rows.append(HoldingSuggestion(i, cur_w[i], tgt_w[i], diff, abs(diff) >= min_sell_inr, over))
    cur_vec = np.array([cur_w[i] for i in ids])
    cur_var = float(cur_vec @ cov @ cur_vec)
    tgt_var = float(target @ cov @ target)
    cur_vol = math.sqrt(cur_var * TRADING_DAYS)
    tgt_vol = math.sqrt(tgt_var * TRADING_DAYS)
    share = target * (cov @ target) / tgt_var
    return WeightingReport(
        method=method,
        holdings=tuple(rows),
        current_vol=cur_vol,
        target_vol=tgt_vol,
        target_contribution={i: float(c) for i, c in zip(ids, share, strict=True)},
        shrinkage=shrink,
        cap_applied=cap,
    )
