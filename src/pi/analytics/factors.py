"""Portfolio factor exposure (Track A1, architecture §5).

Four factors per stock, each from one adjusted-close series ending at the as-of date D:
momentum (12-1), closeness to the 52-week high, low volatility (minus the 252-day realised
volatility, so higher means calmer) and trend (price against the 200-day average). Each raw
value is turned into a robust cross-sectional z-score over the universe,
(x - median) / (1.4826 * MAD), clipped to +/- winsor_z. The portfolio's exposure is the
weighted mean of its holdings' z-scores.

This describes what the portfolio is tilted towards today. It does not predict returns, and
a high exposure is not a reason to buy or hold.

Conventions: a stock with too little or invalid (NaN, inf, non-positive) history gets NaN
for every factor it cannot compute, is left out of that factor's median/MAD, and is listed
in `FactorReport.insufficient`. Holdings
without a value are dropped and the remaining weights renormalised; `coverage` says how much
of the portfolio that left. The benchmark is the equal-weighted mean z-score of the universe,
a stand-in until index weights exist (WP 2.1). Only the series passed in is used, so nothing
after D can leak in.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import numpy as np
from numpy.typing import ArrayLike, NDArray

from pi.analytics.series import (
    TRADING_DAYS,
    InsufficientHistory,
    distance_from_high,
    momentum_12_1,
    realised_vol,
    returns,
    trend,
)
from pi.config import FactorRules

FACTORS = ("momentum", "high_52w", "low_vol", "trend")

MAD_SCALE = 1.4826  # makes MAD comparable to a standard deviation for normal data
MIN_Z_SAMPLE = 3
MEANAD_SCALE = 1.2533  # sqrt(pi/2): makes mean absolute deviation comparable to a std dev


def _low_vol(p: NDArray[np.float64]) -> float:
    return -realised_vol(returns(p), window=TRADING_DAYS)


_RAW: dict[str, Callable[[NDArray[np.float64]], float]] = {
    "momentum": momentum_12_1,
    "high_52w": distance_from_high,
    "low_vol": _low_vol,
    "trend": lambda p: trend(p, 200),
}


def raw_factors(prices: ArrayLike) -> dict[str, float]:
    """Raw factor values for one series; NaN for any factor with too little history."""
    p = np.asarray(prices, dtype=np.float64)
    out: dict[str, float] = {}
    for name in FACTORS:
        try:
            out[name] = _RAW[name](p)
        except (InsufficientHistory, ValueError):  # too short, or NaN/inf/non-positive prices
            out[name] = math.nan
    return out


def robust_z(values: Mapping[int, float], winsor: float) -> dict[int, float]:
    """Median/MAD z-scores clipped to +/- winsor. NaN stays NaN and is ignored for the
    median and MAD. If MAD == 0 (over half the values tie, e.g. many stocks at their 52-week
    high) the scale falls back to 1.2533 * mean|x - median|; only when that is also 0 does
    every non-NaN value get 0.0. Fewer than 3 non-NaN values give all NaN."""
    ok = {k: v for k, v in values.items() if not math.isnan(v)}
    if len(ok) < MIN_Z_SAMPLE:
        return {k: math.nan for k in values}
    x = np.array(list(ok.values()), dtype=np.float64)
    med = float(np.median(x))
    mad = float(np.median(np.abs(x - med)))
    scale = MAD_SCALE * mad if mad > 0 else MEANAD_SCALE * float(np.mean(np.abs(x - med)))
    out = {k: math.nan for k in values}
    for k, v in ok.items():
        out[k] = 0.0 if scale == 0 else float(np.clip((v - med) / scale, -winsor, winsor))
    return out


@dataclass(frozen=True)
class FactorExposure:
    portfolio: float  # weighted z over holdings with a value; NaN if none
    benchmark: float  # equal-weighted universe mean z (stand-in until WP 2.1)
    active: float  # portfolio - benchmark
    coverage: float  # share of portfolio weight that had a value
    flagged: bool  # coverage < rules.min_coverage
    holdings: dict[int, float]  # each holding's z (NaN when missing)


@dataclass(frozen=True)
class FactorReport:
    factors: dict[str, FactorExposure]
    insufficient: tuple[
        int, ...
    ]  # universe securities with insufficient or invalid history (any factor NaN)


def factor_report(
    universe_prices: Mapping[int, ArrayLike],
    weights: Mapping[int, float],
    rules: FactorRules,
) -> FactorReport:
    """Exposure of the holdings (keys of `weights`, a subset of the universe) on each factor."""
    missing = sorted(set(weights) - set(universe_prices))
    if missing:
        raise ValueError(f"holdings not in the universe: {missing}")
    total = sum(weights.values())
    if not weights or total <= 0 or any(w < 0 for w in weights.values()):
        raise ValueError("weights must be non-negative with a positive total")

    raw = {sid: raw_factors(p) for sid, p in universe_prices.items()}
    insufficient = tuple(
        sorted(sid for sid, f in raw.items() if any(math.isnan(v) for v in f.values()))
    )

    result: dict[str, FactorExposure] = {}
    for name in FACTORS:
        z = robust_z({sid: f[name] for sid, f in raw.items()}, rules.winsor_z)
        have = {sid: w for sid, w in weights.items() if not math.isnan(z[sid])}
        covered = sum(have.values())
        zs = [v for v in z.values() if not math.isnan(v)]
        bench = float(np.mean(zs)) if zs else math.nan
        port = sum(w * z[sid] for sid, w in have.items()) / covered if covered > 0 else math.nan
        coverage = covered / total
        result[name] = FactorExposure(
            portfolio=port,
            benchmark=bench,
            active=port - bench,
            coverage=coverage,
            flagged=coverage < rules.min_coverage,
            holdings={sid: z[sid] for sid in weights},
        )
    return FactorReport(factors=result, insufficient=insufficient)
