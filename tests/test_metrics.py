"""WP C3: evaluation metrics (AUC, Brier skill, bootstrap, deciles, DSR, PBO)."""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import polars as pl
import pytest

from pi.model.metrics import (
    auc,
    block_bootstrap_ci,
    brier_skill,
    decile_edge_table,
    decile_spread,
    deflated_sharpe,
    folds_to_dates,
    pbo,
)
from pi.research.splits import Fold


def test_auc_hand_worked():
    # positives 0.35 and 0.8 vs negatives 0.1 and 0.4: 3 of 4 pairs ordered correctly
    assert auc(np.array([0, 0, 1, 1]), np.array([0.1, 0.4, 0.35, 0.8])) == pytest.approx(0.75)
    assert np.isnan(auc(np.array([1, 1]), np.array([0.2, 0.3])))


def test_brier_skill_anchors():
    y = np.array([1, 0, 1, 0, 0, 0, 1, 0])
    base = 0.4
    assert brier_skill(y, y.astype(float), base) == pytest.approx(1.0)
    assert brier_skill(y, np.full(len(y), base), base) == pytest.approx(0.0)
    assert brier_skill(y, 1.0 - y, base) < 0


def _months(n_months: int = 24, per: int = 40, seed: int = 1) -> dict[int, np.ndarray]:
    rng = np.random.default_rng(seed)
    out = {}
    for m in range(n_months):
        y = rng.integers(0, 2, per)
        p = np.clip(0.5 + 0.3 * (y - 0.5) + rng.normal(0, 0.25, per), 0.01, 0.99)
        out[m] = np.column_stack([y, p])
    return out


def test_bootstrap_seeded_and_contains_point_estimate():
    months = _months()
    stat = lambda m: auc(m[:, 0], m[:, 1])  # noqa: E731
    a = block_bootstrap_ci(months, stat, n=200, seed=7)
    assert a == block_bootstrap_ci(months, stat, n=200, seed=7)
    assert a != block_bootstrap_ci(months, stat, n=200, seed=8)
    point = stat(np.concatenate(list(months.values())))
    assert a[0] < point < a[1]


def _ranked_panel(perfect: bool) -> pl.DataFrame:
    rows = []
    for d in range(3):
        for i in range(20):
            excess = float(i) / 100  # 0.00 .. 0.19, universe median 0.1 -> fwd_ret = excess + .1
            rows.append(
                {
                    "asof_date": date(2024, 1, 1) + timedelta(days=d),
                    "security_id": i,
                    "p": (i + 1) / 21 if perfect else 1 - (i + 1) / 21,
                    "fwd_ret": 0.1 + excess,
                    "universe_median": 0.1,
                }
            )
    return pl.DataFrame(rows)


def test_decile_spread_known_value():
    # 20 stocks -> 2 per decile. Top decile excess = mean(.18,.19), bottom = mean(0,.01)
    top, bot = (0.18 + 0.19) / 2, (0.0 + 0.01) / 2
    assert decile_spread(_ranked_panel(True)) == pytest.approx(top - bot)
    assert decile_spread(_ranked_panel(False)) == pytest.approx(bot - top)
    table = decile_edge_table(_ranked_panel(True))
    assert [r["decile"] for r in table] == list(range(10))
    assert table[0]["mean_excess"] == pytest.approx(bot)
    assert table[9]["mean_excess"] == pytest.approx(top)
    assert all(r["n"] == 6 for r in table)


def test_decile_spread_skips_thin_dates():
    df = _ranked_panel(True).filter(pl.col("security_id") < 5)
    assert np.isnan(decile_spread(df))
    assert decile_edge_table(df) == []


def test_deflated_sharpe_reduces_to_psr_and_deflates():
    # PSR: z = sr*sqrt(T-1)/sqrt(1 + 0.5*sr^2) = 1/sqrt(1.005); Phi(z) = 0.84074...
    one = deflated_sharpe(0.1, 1, 101, 0.0, 3.0, 0.01)
    assert one == pytest.approx(0.8407413278, abs=1e-9)
    vals = [deflated_sharpe(0.1, n, 101, 0.0, 3.0, 0.01) for n in (1, 5, 50, 500)]
    assert all(a > b for a, b in zip(vals, vals[1:], strict=False))
    with pytest.raises(ValueError):
        deflated_sharpe(0.1, 0, 101, 0.0, 3.0, 0.01)


def test_pbo_bounds_and_dominance():
    rng = np.random.default_rng(0)
    noise = rng.normal(0, 1, (320, 8))
    assert 0.0 <= pbo(noise) <= 1.0
    dominant = noise.copy()
    dominant[:, 3] += 5.0
    assert pbo(dominant) == 0.0
    # pure noise: the in-sample winner is a coin flip out of sample
    assert 0.2 < pbo(noise) < 0.8
    with pytest.raises(ValueError):
        pbo(noise, n_splits=5)


def test_block_bootstrap_widens_on_autocorrelated_data():
    rng = np.random.default_rng(5)
    level = 0.0
    months = {}
    for m in range(48):
        level = 0.9 * level + rng.normal()  # slowly drifting monthly mean
        months[m] = (level + rng.normal(0, 0.3, 10)).reshape(-1, 1)
    stat = lambda a: float(a.mean())  # noqa: E731
    lo1, hi1 = block_bootstrap_ci(months, stat, n=400, seed=2, block_months=1)
    lo4, hi4 = block_bootstrap_ci(months, stat, n=400, seed=2, block_months=4)
    assert hi4 - lo4 > 1.2 * (hi1 - lo1)
    assert (lo4, hi4) == block_bootstrap_ci(months, stat, n=400, seed=2, block_months=4)
    # block longer than the history is clipped, not an error
    block_bootstrap_ci({0: months[0], 1: months[1]}, stat, n=10, block_months=4)


def test_decile_spread_all_tied_is_nan():
    df = _ranked_panel(True).with_columns(p=pl.lit(0.5))
    assert np.isnan(decile_spread(df))
    assert len(decile_edge_table(df)) == 1  # every stock in one decile


def test_folds_to_dates_maps_positions():
    samples = [date(2024, 1, d) for d in (1, 2, 3, 4, 5)]
    out = folds_to_dates([Fold((0, 1), (3, 4)), Fold((0, 1, 2), (4,))], samples)
    assert out[0] == ([samples[0], samples[1]], [samples[3], samples[4]])
    assert out[1][1] == [samples[4]]
    with pytest.raises(ValueError):
        folds_to_dates([Fold((0,), (9,))], samples)
