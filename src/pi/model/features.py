"""Model features (WP C2, architecture §8): the four factor values as of each sample date.

`prices` must already be adjusted for splits and bonuses (one consistent adjustment date);
ratios such as momentum are meaningless across an unadjusted split.

Reuses `pi.analytics.factors.raw_factors` on the closes up to and including the sample date,
so a row after the date can never leak in. A stock needs a close on the sample date to get a
row (a suspended or delisted stock cannot be bought that day); too little history gives NaN.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Sequence
from datetime import date

import numpy as np
import polars as pl

from pi.analytics.factors import FACTORS, raw_factors
from pi.analytics.series import TRADING_DAYS

SCHEMA: dict[str, pl.DataType | type[pl.DataType]] = {
    "asof_date": pl.Date,
    "security_id": pl.Int64,
    **{name: pl.Float64 for name in FACTORS},
}
_NEED = TRADING_DAYS + 1  # the longest lookback any factor uses


def features(
    prices: pl.DataFrame,
    sample_dates: Sequence[date],
    trading_days: Sequence[date],  # noqa: ARG001  (kept for a uniform signature with labels)
) -> pl.DataFrame:
    """[asof_date, security_id, momentum, high_52w, low_vol, trend] per sample date."""
    rows: list[tuple[object, ...]] = []
    for sid, g in prices.sort("trade_date").group_by("security_id", maintain_order=True):
        dates = g["trade_date"].to_list()
        closes = g["close"].to_numpy().astype(np.float64)
        for asof in sample_dates:
            n = bisect_right(dates, asof)
            if n == 0 or dates[n - 1] != asof:
                continue
            f = raw_factors(closes[max(0, n - _NEED) : n])
            rows.append((asof, sid[0], *(f[name] for name in FACTORS)))
    if not rows:
        return pl.DataFrame(schema=SCHEMA)
    return pl.DataFrame(rows, schema=SCHEMA, orient="row").sort("asof_date", "security_id")
