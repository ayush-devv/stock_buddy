"""WP B3 (1.6): read-time price adjustment for splits and bonuses. Pure; no I/O.

Raw prices are never rewritten. As of D, only actions with ex_date <= D are applied, so a
backtest on day D sees exactly what was knowable then (architecture.md section 8).
"""

from __future__ import annotations

from datetime import date

import polars as pl


def _factor(action_type: str, new: int | None, old: int | None, ex_date: date) -> float:
    if new is None or old is None or new <= 0 or old <= 0:
        raise ValueError(f"{action_type} on {ex_date} has a missing or zero ratio: {new}:{old}")
    return new / old if action_type == "split" else (new + old) / old


def adjust_prices(prices: pl.DataFrame, actions: pl.DataFrame, as_of: date) -> pl.DataFrame:
    """Prices divided (volume multiplied) by every split/bonus factor with ex_date <= as_of
    whose ex_date is after the row's trade_date. Dividends and other types are ignored."""
    applicable = actions.filter(
        pl.col("action_type").is_in(["split", "bonus"]) & (pl.col("ex_date") <= as_of)
    )
    if applicable.height == 0:
        return prices
    factor = pl.lit(1.0)
    for a in applicable.iter_rows(named=True):
        f = _factor(a["action_type"], a["ratio_new"], a["ratio_old"], a["ex_date"])
        hit = (pl.col("security_id") == a["security_id"]) & (pl.col("trade_date") < a["ex_date"])
        factor = factor * pl.when(hit).then(f).otherwise(1.0)
    schema = prices.schema
    vol = pl.col("volume") * pl.col("_f")
    if schema["volume"].is_integer():
        vol = vol.round().cast(schema["volume"])
    return (
        prices.with_columns(factor.alias("_f"))
        .with_columns(
            *[(pl.col(c) / pl.col("_f")).cast(schema[c]) for c in ("open", "high", "low", "close")],
            vol,
        )
        .drop("_f")
    )
