"""Evaluation metrics for the go/no-go gate (WP C3, architecture §11.1 and §14.1).

Pure numpy/polars/scipy. `evaluate` runs the walk-forward folds and reports the metrics
named in the pre-registered gate spec.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from typing import Protocol

import numpy as np
import polars as pl
from scipy.stats import norm
from sklearn.metrics import roc_auc_score

from pi.model.train import Kind, fit, predict_proba

_EULER_GAMMA = 0.5772156649015329


def auc(y: np.ndarray, p: np.ndarray) -> float:
    """ROC AUC; NaN if `y` has a single class."""
    y = np.asarray(y)
    if len(np.unique(y)) < 2:
        return float("nan")
    return float(roc_auc_score(y, p))


def brier_skill(y: np.ndarray, p: np.ndarray, base_rate: float | np.ndarray) -> float:
    """1 - Brier / Brier_ref, with the reference predicting the constant train base rate."""
    y, p = np.asarray(y, dtype=float), np.asarray(p, dtype=float)
    ref = np.mean((np.asarray(base_rate, dtype=float) - y) ** 2)
    if ref == 0:
        return float("nan")
    return float(1.0 - np.mean((p - y) ** 2) / ref)


def block_bootstrap_ci(
    values_by_month: Mapping[object, np.ndarray],
    stat: Callable[[np.ndarray], float],
    n: int = 1000,
    level: float = 0.95,
    seed: int = 0,
    block_months: int = 4,
) -> tuple[float, float]:
    """Two-sided percentile CI of `stat` from a circular block bootstrap over months.

    `values_by_month` maps month -> array of rows (axis 0 = observations). Months are put in
    order; each replicate draws block start months uniformly, takes `block_months`
    consecutive months from each (wrapping around), and concatenates blocks until the
    original month count is reached. Labels span about 60 trading days, so neighbouring
    months overlap; resampling whole blocks keeps that dependence (`block_months` = 1 is
    the plain month bootstrap and gives too-narrow intervals). NaN replicates are ignored."""
    blocks = [np.asarray(v) for _, v in sorted(values_by_month.items(), key=lambda kv: kv[0])]
    m = len(blocks)
    if not m:
        raise ValueError("no months to resample")
    if block_months < 1:
        raise ValueError("block_months must be >= 1")
    b = min(block_months, m)
    n_blocks = -(-m // b)
    rng = np.random.default_rng(seed)
    reps = np.empty(n)
    for i in range(n):
        starts = rng.integers(0, m, n_blocks)
        idx = [(s0 + k) % m for s0 in starts for k in range(b)][:m]
        reps[i] = stat(np.concatenate([blocks[j] for j in idx]))
    alpha = (1 - level) / 2
    lo, hi = np.nanquantile(reps, [alpha, 1 - alpha])
    return float(lo), float(hi)


def _with_deciles(df: pl.DataFrame) -> pl.DataFrame:
    """Add `decile` (0 = lowest p .. 9) and `excess` per asof date; dates with < 10 stocks drop."""
    r = pl.col("p").rank("average").over("asof_date")
    return (
        df.drop_nulls(["p", "fwd_ret", "universe_median"])
        .with_columns(
            decile=((r - 0.5) * 10 / pl.len().over("asof_date")).floor().cast(pl.Int64),
            excess=pl.col("fwd_ret") - pl.col("universe_median"),
            n_d=pl.len().over("asof_date"),
        )
        .filter(pl.col("n_d") >= 10)
    )


def decile_spread(df_with_p: pl.DataFrame) -> float:
    """Mean over dates of (top-decile - bottom-decile) mean excess return."""
    d = _with_deciles(df_with_p)
    if d.is_empty():
        return float("nan")
    per = d.group_by("asof_date", maintain_order=True).agg(
        top=pl.col("excess").filter(pl.col("decile") == 9).mean(),
        bot=pl.col("excess").filter(pl.col("decile") == 0).mean(),
    )
    diff = (per["top"] - per["bot"]).drop_nulls()  # a date with tied p has no top/bottom
    return float(diff.mean()) if len(diff) else float("nan")


def decile_edge_table(df_with_p: pl.DataFrame) -> list[dict[str, float]]:
    """Mean excess return (vs universe median) per prediction decile, pooled over dates."""
    d = _with_deciles(df_with_p)
    t = (
        d.group_by("decile", maintain_order=True)
        .agg(mean_excess=pl.col("excess").mean(), n=pl.len())
        .sort("decile")
    )
    return [
        {"decile": int(r["decile"]), "mean_excess": float(r["mean_excess"]), "n": int(r["n"])}
        for r in t.iter_rows(named=True)
    ]


def deflated_sharpe(
    sr: float, n_trials: int, n_obs: int, skew: float, kurt: float, sr_var: float
) -> float:
    """Deflated Sharpe ratio: P(true Sharpe > 0) after picking the best of `n_trials`.

    Bailey and Lopez de Prado (2014), "The Deflated Sharpe Ratio", eq. (2) and the
    expected-maximum threshold of Appendix A.2:

        SR0 = sqrt(sr_var) * ((1 - g) * Z^-1[1 - 1/N] + g * Z^-1[1 - 1/(N e)])   (g = Euler)
        DSR = Z[ (sr - SR0) sqrt(T - 1) / sqrt(1 - skew*sr + (kurt - 1)/4 * sr^2) ]

    `sr` is the per-period (not annualised) Sharpe of the selected strategy over `n_obs`
    periods, `kurt` is raw (non-excess; 3 for normal) and `sr_var` is the variance of the
    Sharpe estimates across the trials. With `n_trials` = 1 the threshold is 0 and this is
    the probabilistic Sharpe ratio."""
    if n_obs < 2:
        raise ValueError("n_obs must be >= 2")
    if n_trials < 1:
        raise ValueError("n_trials must be >= 1")
    if n_trials == 1:
        sr0 = 0.0
    else:
        sr0 = math.sqrt(max(sr_var, 0.0)) * (
            (1 - _EULER_GAMMA) * norm.ppf(1 - 1 / n_trials)
            + _EULER_GAMMA * norm.ppf(1 - 1 / (n_trials * math.e))
        )
    denom = 1 - skew * sr + (kurt - 1) / 4 * sr**2
    if denom <= 0:
        return float("nan")
    return float(norm.cdf((sr - sr0) * math.sqrt(n_obs - 1) / math.sqrt(denom)))


def pbo(perf: np.ndarray, n_splits: int = 16) -> float:
    """Probability of backtest overfitting by CSCV (Bailey, Borwein, Lopez de Prado, Zhu 2017).

    `perf` is T x N (time x configurations). Rows are cut into `n_splits` equal contiguous
    blocks (any remainder rows at the end are dropped). For each of the C(S, S/2) ways to
    pick half the blocks as in-sample, the configuration with the best in-sample mean is
    ranked out of sample; with relative rank w = rank/(N+1) (1 = worst) and logit
    lambda = ln(w/(1-w)), PBO is the share of combinations with lambda <= 0, i.e. where the
    in-sample winner lands at or below the out-of-sample median."""
    perf = np.asarray(perf, dtype=float)
    if perf.ndim != 2 or perf.shape[1] < 2:
        raise ValueError("perf must be T x N with N >= 2")
    if n_splits < 2 or n_splits % 2:
        raise ValueError("n_splits must be even and >= 2")
    t, n = perf.shape
    if t < n_splits:
        raise ValueError("need at least n_splits rows")
    size = t // n_splits
    blocks = perf[: size * n_splits].reshape(n_splits, size, n).mean(axis=1)  # S x N
    total = blocks.sum(axis=0)
    below = 0
    count = 0
    for comb in itertools.combinations(range(n_splits), n_splits // 2):
        is_sum = blocks[list(comb)].sum(axis=0)
        best = int(np.argmax(is_sum))  # ties: first
        oos = total - is_sum
        # rank of the winner among N configs OOS (1 = worst); ties share the average rank
        rank = (oos < oos[best]).sum() + ((oos == oos[best]).sum() + 1) / 2
        w = rank / (n + 1)
        below += math.log(w / (1 - w)) <= 0
        count += 1
    return below / count


class _PositionFold(Protocol):
    # structural match for pi.research.splits.Fold (pi.model may not import pi.research)
    train: Sequence[int]
    test: Sequence[int]


def folds_to_dates(
    folds: Sequence[_PositionFold], samples: Sequence[date]
) -> list[tuple[list[date], list[date]]]:
    """Map harness `Fold`s (positions into `samples`) to (train_dates, test_dates) pairs."""
    n = len(samples)
    out = []
    for f in folds:
        if any(not 0 <= i < n for i in (*f.train, *f.test)):
            raise ValueError("fold position outside samples")
        out.append(([samples[i] for i in f.train], [samples[i] for i in f.test]))
    return out


def evaluate(
    panel: pl.DataFrame,
    folds: Sequence[tuple[Sequence[date], Sequence[date]]],
    features: list[str],
    kind: Kind,
    round_trip_cost: float,
    n_boot: int = 1000,
    level: float = 0.95,
    seed: int = 0,
    block_months: int = 4,
    horizon: int = 60,
) -> dict:
    """Walk-forward evaluation on concatenated out-of-fold test predictions.

    Each fold fits on its train dates only; the Brier reference is that fold's train base
    rate. CIs are a circular block bootstrap (`block_months` consecutive months) over test
    months, reporting the lower end of the two-sided `level` interval. `horizon` is passed
    to `fit` for the Platt purge."""
    if not folds:
        raise ValueError("no folds")
    parts = []
    for train_dates, test_dates in folds:
        tr = panel.filter(pl.col("asof_date").is_in(list(train_dates)))
        te = panel.filter(pl.col("asof_date").is_in(list(test_dates)))
        if te.is_empty():
            continue
        model = fit(tr, features, kind, horizon)
        parts.append(
            te.select("asof_date", "label", "fwd_ret", "universe_median").with_columns(
                p=pl.Series(predict_proba(model, te)),
                base_rate=pl.lit(float(tr["label"].mean())),
            )
        )
    if not parts:
        raise ValueError("no test rows")
    oof = pl.concat(parts)
    y = oof["label"].to_numpy().astype(float)
    p = oof["p"].to_numpy()
    base = oof["base_rate"].to_numpy()

    mat = np.column_stack([y, p, base])
    ym = np.array([d.year * 100 + d.month for d in oof["asof_date"].to_list()])
    by_month = {int(m): mat[ym == m] for m in np.unique(ym)}
    lo_auc, _ = block_bootstrap_ci(
        by_month, lambda m: auc(m[:, 0], m[:, 1]), n_boot, level, seed, block_months
    )
    lo_bs, _ = block_bootstrap_ci(
        by_month,
        lambda m: brier_skill(m[:, 0], m[:, 1], m[:, 2]),
        n_boot,
        level,
        seed,
        block_months,
    )
    spread = decile_spread(oof)
    return {
        "auc": auc(y, p),
        "auc_ci_lower": lo_auc,
        "brier_skill": brier_skill(y, p, base),
        "brier_skill_ci_lower": lo_bs,
        "decile_spread": spread,
        "decile_spread_after_costs": spread - round_trip_cost,
        "n_test": int(oof.height),
        "n_months": len(by_month),
        "decile_edge_table": decile_edge_table(oof),
        "ci_level": level,
        "block_months": block_months,
    }
