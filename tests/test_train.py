"""WP C3: model fitting, time-aware Platt calibration and `evaluate`."""

from __future__ import annotations

from datetime import date

import numpy as np
import polars as pl
import pytest

from pi.model.metrics import evaluate
from pi.model.train import fit, predict_proba

FEATURES = ["f1", "f2", "f3"]
N_DATES, N_STOCKS = 36, 40


def make_panel(signal: float, seed: int = 0) -> pl.DataFrame:
    """36 dates (3 per month over 12 months) x 40 stocks; label = fwd_ret > 0."""
    rng = np.random.default_rng(seed)
    dates = [date(2023 + m // 12, m % 12 + 1, 1 + 7 * k) for m in range(12) for k in range(3)]
    n = N_DATES * N_STOCKS
    x = rng.normal(size=(n, 3))
    x[rng.random((n, 3)) < 0.05] = np.nan
    f1 = np.nan_to_num(x[:, 0])
    fwd = signal * f1 * 0.03 + rng.normal(0, 0.05, n)
    return pl.DataFrame(
        {
            "asof_date": pl.Series([d for d in dates for _ in range(N_STOCKS)], dtype=pl.Date),
            "security_id": np.tile(np.arange(N_STOCKS), N_DATES),
            "f1": x[:, 0],
            "f2": x[:, 1],
            "f3": x[:, 2],
            "label": (fwd > 0).astype(int),
            "fwd_ret": fwd,
            "universe_median": np.zeros(n),
        }
    )


def folds_for(panel: pl.DataFrame) -> list[tuple[list[date], list[date]]]:
    d = sorted(panel["asof_date"].unique().to_list())
    return [(d[:s], d[s : s + 6]) for s in (18, 24, 30)]


@pytest.mark.parametrize("kind", ["linear", "gbt"])
def test_planted_signal_and_noise(kind):
    got = evaluate(
        make_panel(1.0), folds_for(make_panel(1.0)), FEATURES, kind, 0.01, n_boot=100, horizon=10
    )
    assert got["auc"] > 0.6
    assert got["decile_spread"] > 0
    noise = make_panel(0.0, seed=3)
    got = evaluate(noise, folds_for(noise), FEATURES, kind, 0.01, n_boot=100, horizon=10)
    assert abs(got["auc"] - 0.5) < 0.06


def test_evaluate_keys_and_shapes():
    panel = make_panel(1.0)
    got = evaluate(panel, folds_for(panel), FEATURES, "linear", 0.02, n_boot=50, horizon=10)
    assert set(got) == {
        "auc",
        "auc_ci_lower",
        "brier_skill",
        "brier_skill_ci_lower",
        "decile_spread",
        "decile_spread_after_costs",
        "n_test",
        "n_months",
        "decile_edge_table",
        "ci_level",
        "block_months",
    }
    assert got["n_test"] == 18 * N_STOCKS
    assert got["n_months"] == 6
    assert got["ci_level"] == 0.95 and got["block_months"] == 4
    assert got["decile_spread_after_costs"] == pytest.approx(got["decile_spread"] - 0.02)
    assert got["auc_ci_lower"] <= got["auc"]
    assert isinstance(got["decile_edge_table"], list) and len(got["decile_edge_table"]) == 10
    # deterministic
    assert got == evaluate(panel, folds_for(panel), FEATURES, "linear", 0.02, n_boot=50, horizon=10)


@pytest.mark.parametrize("kind", ["linear", "gbt"])
def test_fit_uses_only_train_rows(kind):
    panel = make_panel(1.0)
    train_dates, test_dates = folds_for(panel)[0]
    train = panel.filter(pl.col("asof_date").is_in(train_dates))
    probe = panel.filter(pl.col("asof_date") == train_dates[0]).head(50)

    # Scramble every test row (features and labels): nothing fitted may change.
    scrambled = panel.with_columns(
        pl.when(pl.col("asof_date").is_in(test_dates))
        .then(1 - pl.col("label"))
        .otherwise(pl.col("label"))
        .alias("label"),
        pl.when(pl.col("asof_date").is_in(test_dates))
        .then(pl.col("f1") + 100.0)
        .otherwise(pl.col("f1"))
        .alias("f1"),
    )
    train2 = scrambled.filter(pl.col("asof_date").is_in(train_dates))

    m1, m2 = fit(train, FEATURES, kind, 10), fit(train2, FEATURES, kind, 10)
    assert m1.platt_fitted
    assert (m1.platt_a, m1.platt_b) == (m2.platt_a, m2.platt_b)
    np.testing.assert_array_equal(predict_proba(m1, probe), predict_proba(m2, probe))


def test_platt_uses_chronological_tail_only():
    """Flipping labels in the last 20% of train dates moves the Platt fit; flipping the
    first 80% does not change which rows calibrate (the tail alone does)."""
    panel = make_panel(1.0)
    dates = sorted(panel["asof_date"].unique().to_list())[:30]
    train = panel.filter(pl.col("asof_date").is_in(dates))
    tail = dates[-6:]  # round(30 * 0.2)
    flipped = train.with_columns(
        pl.when(pl.col("asof_date").is_in(tail))
        .then(1 - pl.col("label"))
        .otherwise(pl.col("label"))
        .alias("label")
    )
    a = fit(train, FEATURES, "linear", 10)
    b = fit(flipped, FEATURES, "linear", 10)
    assert a.platt_a > 0 > b.platt_a  # calibrator learned from the tail's labels


def test_probabilities_valid_and_nan_tolerated():
    panel = make_panel(1.0)
    train = panel.filter(pl.col("asof_date").is_in(sorted(panel["asof_date"].unique())[:24]))
    for kind in ("linear", "gbt"):
        p = predict_proba(fit(train, FEATURES, kind), panel)
        assert np.all((p > 0) & (p < 1)) and not np.isnan(p).any()


def test_single_class_and_unknown_kind_raise():
    panel = make_panel(1.0)
    with pytest.raises(ValueError, match="single class"):
        fit(panel.with_columns(label=pl.lit(1)), FEATURES, "linear")
    with pytest.raises(ValueError, match="unknown model kind"):
        fit(panel, FEATURES, "svm")  # type: ignore[arg-type]


def test_platt_purge_drops_dates_near_cut():
    panel = make_panel(1.0)
    dates = sorted(panel["asof_date"].unique().to_list())[:30]
    train = panel.filter(pl.col("asof_date").is_in(dates))
    assert fit(train, FEATURES, "linear", 10).platt_fitted
    # a horizon longer than the whole early slice purges it away: identity calibration
    huge = fit(train, FEATURES, "linear", 1000)
    assert not huge.platt_fitted and (huge.platt_a, huge.platt_b) == (1.0, 0.0)
