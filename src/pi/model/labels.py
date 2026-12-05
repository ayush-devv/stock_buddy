"""60-day forward labels (WP C2, architecture §8).

For a sample date D: entry at the open of the first trading day after D, exit at the open
`horizon` trading days after that. fwd_ret is a total return (dividends with
entry_day < ex_date <= exit_day are added to the exit price). The universe is the members as
of D. label = 1 if the stock beat the median fwd_ret of that date's universe, else 0.

Price basis: `prices` must already be adjusted for splits and bonuses (as of one fetch
date). Dividends are recorded as paid, so with price_basis="adjusted" (default) each amount is
divided by the cumulative factor of the splits with ex_date after the dividend's ex_date
(`split_factors`: security_id, ex_date, factor; 2.0 for a 2:1 split) to put it on the same
basis. price_basis="raw" uses dividends as given (prices and dividends already consistent) and
rejects split_factors.

Suspension on the exit day: a missing exit open with no delisting record uses the next open
within `max_exit_slip` trading days after exit_day (flagged exit_slipped, dividends counted up
to the day used); only if none exists is the row dropped, so losers are not selectively lost.

Delisting inside the window (no exit open, last_date < exit_day): forced gives -1.0;
voluntary gives (last close on or before last_date + dividends up to last_date) / entry open
- 1. A missing entry open drops the row. Dates whose exit day lies beyond the
calendar are dropped. Pure frames in, frame out; nothing here reads the store.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Sequence
from datetime import date

import numpy as np
import polars as pl

SCHEMA: dict[str, pl.DataType | type[pl.DataType]] = {
    "asof_date": pl.Date,
    "security_id": pl.Int64,
    "fwd_ret": pl.Float64,
    "universe_median": pl.Float64,
    "label": pl.Int8,
    "delisted": pl.Boolean,
    "exit_slipped": pl.Boolean,
}


def labels(
    prices: pl.DataFrame,
    dividends: pl.DataFrame,
    membership: pl.DataFrame,
    sample_dates: Sequence[date],
    trading_days: Sequence[date],
    horizon: int,
    delistings: pl.DataFrame | None = None,
    *,
    split_factors: pl.DataFrame | None = None,
    price_basis: str = "adjusted",
    max_exit_slip: int = 5,
) -> pl.DataFrame:
    """[asof_date, security_id, fwd_ret, universe_median, label, delisted, exit_slipped]."""
    if horizon < 1:
        raise ValueError("horizon must be at least 1")
    if price_basis not in ("adjusted", "raw"):
        raise ValueError("price_basis must be 'adjusted' or 'raw'")
    if price_basis == "raw" and split_factors is not None:
        raise ValueError("split_factors only applies to price_basis='adjusted'")
    if max_exit_slip < 0:
        raise ValueError("max_exit_slip must be >= 0")
    days = sorted(trading_days)
    opens: dict[tuple[int, date], float] = {}
    closes: dict[int, tuple[list[date], list[float]]] = defaultdict(lambda: ([], []))
    for sid, d, o, c in (
        prices.sort("trade_date").select("security_id", "trade_date", "open", "close").iter_rows()
    ):
        if o is not None and math.isfinite(o) and o > 0:
            opens[(sid, d)] = o
        if c is not None and math.isfinite(c):
            closes[sid][0].append(d)
            closes[sid][1].append(c)
    divs: dict[int, list[tuple[date, float]]] = defaultdict(list)
    for sid, ex, amt in dividends.select("security_id", "ex_date", "amount").iter_rows():
        divs[sid].append((ex, amt))
    if price_basis == "adjusted" and split_factors is not None:
        splits: dict[int, list[tuple[date, float]]] = defaultdict(list)
        for sid, ex, fac in split_factors.select("security_id", "ex_date", "factor").iter_rows():
            splits[sid].append((ex, fac))
        for sid, lst in divs.items():
            lst[:] = [
                (ex, amt / math.prod(f for sx, f in splits.get(sid, ()) if sx > ex))
                for ex, amt in lst
            ]
    delist: dict[int, tuple[date, bool]] = {}
    if delistings is not None:
        for sid, last, forced in (
            delistings.sort("last_date").select("security_id", "last_date", "forced").iter_rows()
        ):
            delist[sid] = (last, bool(forced))

    def div_sum(sid: int, after: date, upto: date) -> float:
        return sum(a for ex, a in divs.get(sid, ()) if after < ex <= upto)

    out: list[tuple[date, int, float, float, int, bool, bool]] = []
    for asof in sorted(set(sample_dates)):
        entry_i = bisect_right(days, asof)
        exit_i = entry_i + horizon
        if exit_i >= len(days):
            continue
        entry_day, exit_day = days[entry_i], days[exit_i]
        universe = (
            membership.filter(
                (pl.col("valid_from") <= asof)
                & (pl.col("valid_to").is_null() | (asof < pl.col("valid_to")))
            )["security_id"]
            .unique()
            .sort()
            .to_list()
        )
        rets: list[tuple[int, float, bool, bool]] = []
        for sid in universe:
            o_in = opens.get((sid, entry_day))
            if o_in is None:
                continue
            o_out = opens.get((sid, exit_day))
            if o_out is not None:
                rets.append(
                    (sid, (o_out + div_sum(sid, entry_day, exit_day)) / o_in - 1, False, False)
                )
                continue
            dl = delist.get(sid)
            if dl is None or not dl[0] < exit_day:
                for day in days[exit_i + 1 : exit_i + 1 + max_exit_slip]:
                    o_slip = opens.get((sid, day))
                    if o_slip is not None:
                        ret = (o_slip + div_sum(sid, entry_day, day)) / o_in - 1
                        rets.append((sid, ret, False, True))
                        break
                continue
            last, forced = dl
            if forced:
                rets.append((sid, -1.0, True, False))
                continue
            cd, cv = closes.get(sid, ([], []))
            k = bisect_right(cd, last)
            if k == 0:
                continue
            rets.append((sid, (cv[k - 1] + div_sum(sid, entry_day, last)) / o_in - 1, True, False))
        if not rets:
            continue
        med = float(np.median([r for _, r, _, _ in rets]))
        out.extend((asof, sid, r, med, int(r > med), dl, sl) for sid, r, dl, sl in rets)
    if not out:
        return pl.DataFrame(schema=SCHEMA)
    return pl.DataFrame(out, schema=SCHEMA, orient="row")
