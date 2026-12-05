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


def latest_actions(actions: pl.DataFrame) -> pl.DataFrame:
    """corp_actions is a full snapshot per list_date, so one action recurs across partitions.
    Keep, per (symbol, series, ex_date, purpose), only the rows of the latest list_date.
    Two real rows with the same type and amount (different purpose text) are both kept."""
    key = ["symbol", "series", "ex_date", "purpose"]
    return actions.filter(pl.col("list_date") == pl.col("list_date").max().over(key))


def adjust_prices(prices: pl.DataFrame, actions: pl.DataFrame, as_of: date) -> pl.DataFrame:
    """Prices divided (volume multiplied) by every split/bonus factor with ex_date <= as_of
    whose ex_date is after the row's trade_date. Dividends and other types are ignored.
    Duplicate split/bonus rows for one (security_id, action_type, ex_date) raise: dedupe the
    snapshots first (latest_actions)."""
    applicable = actions.filter(
        pl.col("action_type").is_in(["split", "bonus"]) & (pl.col("ex_date") <= as_of)
    )
    if applicable.height == 0:
        return prices
    dups = applicable.group_by("security_id", "action_type", "ex_date").len()
    dups = dups.filter(pl.col("len") > 1)
    if dups.height:
        raise ValueError(f"duplicate split/bonus actions: {dups.drop('len').rows()[:3]}")
    factors = [
        _factor(a["action_type"], a["ratio_new"], a["ratio_old"], a["ex_date"])
        for a in applicable.iter_rows(named=True)
    ]
    # Per security, a suffix product over ex_dates: a row at trade_date t takes the product of
    # all factors with ex_date > t, found with one asof join (first ex_date strictly after t).
    fa = (
        applicable.select("security_id", "ex_date")
        .with_columns(pl.Series("_f", factors, dtype=pl.Float64))
        .sort("security_id", "ex_date")
        .group_by("security_id", maintain_order=True)
        .agg(pl.col("ex_date"), pl.col("_f").reverse().cum_prod().reverse())
        .explode("ex_date", "_f")
        .sort("ex_date")
    )
    schema = prices.schema
    joined = (
        prices.with_row_index("_i")
        .sort("trade_date")
        .join_asof(
            fa,
            left_on="trade_date",
            right_on="ex_date",
            by="security_id",
            strategy="forward",
            allow_exact_matches=False,
            check_sortedness=False,  # both sides are sorted by their date column above
        )
        .sort("_i")
        .with_columns(pl.col("_f").fill_null(1.0))
    )
    vol = pl.col("volume") * pl.col("_f")
    if schema["volume"].is_integer():
        vol = vol.round().cast(schema["volume"])
    return joined.with_columns(
        *[(pl.col(c) / pl.col("_f")).cast(schema[c]) for c in ("open", "high", "low", "close")],
        vol,
    ).select(prices.columns)
