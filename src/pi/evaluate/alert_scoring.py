"""WP A3: score alerts against what happened next (architecture §11.4).

A risk alert (DRAWDOWN, SURVEILLANCE, RISK_SHIFT) says "this stock is in trouble". It was
*useful* if the stock then lagged the ETF: excess = stock return - ETF return < 0, over the
horizon. Each alert is resolved at every horizon in `scoring.horizons_days`.

Timing follows §8: an alert dated D (the IST calendar date of `fired_at`, not the UTC one)
could only be acted on at the open of the next trading day, so the return runs from that
entry open to the open `h` trading days later. A horizon is resolved only once its exit
day exists and all four opens are known; once written it is never re-scored.

Tax and calendar alerts (LTCG_SOON, corporate-action dates) are not scored on returns: they
state a fact or a deadline, not a prediction about price, so "excess < 0" says nothing about
whether they were right. Only the rules in `scoring.scored_rules` are scored.

An alert fired before the 09:15 open still enters at the *next* trading day's open: one day
conservative, never look-ahead.

Precision has no base rate yet. More than half of stocks typically lag the index, so a
precision of 0.5 is not neutral; a peer base rate is planned. `entry_dates` in the report
counts distinct entry dates, the effective sample size when alerts cluster on one day.

Alerts are read by SQL only (this layer must not import `pi.alerts`). Live and shadow alerts
are always reported separately so a shadow rule's record can be judged before promotion.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime

import duckdb

from pi.config import ScoringRules
from pi.store.clock import IST, require_aware

MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """CREATE TABLE IF NOT EXISTS alert_outcomes (
            alert_id VARCHAR NOT NULL,
            horizon_days INTEGER NOT NULL,
            rule_id VARCHAR NOT NULL,
            mode VARCHAR NOT NULL,
            security_id INTEGER NOT NULL,
            alert_date DATE NOT NULL,
            resolved_on DATE NOT NULL,
            stock_ret DOUBLE NOT NULL,
            etf_ret DOUBLE NOT NULL,
            excess DOUBLE NOT NULL,
            useful BOOLEAN NOT NULL,
            resolved_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (alert_id, horizon_days)
        )""",
    ),
    ("ALTER TABLE alert_outcomes ADD COLUMN entry_date DATE",),
)


@dataclass(frozen=True)
class Outcome:
    alert_id: str
    horizon_days: int
    rule_id: str
    mode: str
    security_id: int
    alert_date: date
    entry_date: date
    resolved_on: date
    stock_ret: float
    etf_ret: float
    excess: float
    useful: bool


@dataclass(frozen=True)
class RuleScore:
    rule_id: str
    mode: str
    horizon_days: int
    resolved: int
    useful: int
    precision: float
    mean_excess: float
    entry_dates: int


def _ret(entry: float | None, exit_: float | None) -> float | None:
    if entry is None or exit_ is None:
        return None
    if not (math.isfinite(entry) and math.isfinite(exit_)) or entry <= 0 or exit_ <= 0:
        return None
    return exit_ / entry - 1


def _check_calendar(trading_days: Sequence[date]) -> None:
    if any(b <= a for a, b in zip(trading_days, trading_days[1:], strict=False)):
        raise ValueError("trading_days must be strictly increasing")


def resolve(
    con: duckdb.DuckDBPyConnection,
    trading_days: Sequence[date],
    opens: Callable[[int, date], float | None],
    etf_open: Callable[[date], float | None],
    rules: ScoringRules,
    now: datetime,
) -> list[Outcome]:
    """Resolve every (alert, horizon) that is ready and not yet scored; return the new ones.

    `trading_days` is the exchange calendar (strictly increasing), not "days with data".
    Entry and exit opens must be on one corporate-action adjustment basis that includes every
    split or bonus with ex_date <= the exit day; dividends are not included (a small downward
    bias on the stock leg). Horizons whose exit day is after `now`'s IST date are skipped.
    """
    now = require_aware(now)
    _check_calendar(trading_days)
    today = now.astimezone(IST).date()
    placeholders = ", ".join("?" for _ in rules.scored_rules)
    alerts = con.execute(
        "SELECT alert_id, rule_id, mode, security_id, fired_at FROM alerts "
        f"WHERE security_id IS NOT NULL AND rule_id IN ({placeholders}) "
        "ORDER BY fired_at, alert_id",
        list(rules.scored_rules),
    ).fetchall()
    done = set(con.execute("SELECT alert_id, horizon_days FROM alert_outcomes").fetchall())
    new: list[Outcome] = []
    for alert_id, rule_id, mode, security_id, fired_at in alerts:
        alert_date = fired_at.astimezone(IST).date()
        entry_idx = bisect_right(trading_days, alert_date)
        if entry_idx >= len(trading_days):
            continue
        entry = trading_days[entry_idx]
        for h in rules.horizons_days:
            exit_idx = entry_idx + h
            if (alert_id, h) in done or exit_idx >= len(trading_days):
                continue
            exit_day = trading_days[exit_idx]
            if exit_day > today:
                continue
            stock = _ret(opens(security_id, entry), opens(security_id, exit_day))
            etf = _ret(etf_open(entry), etf_open(exit_day))
            if stock is None or etf is None:
                continue
            excess = stock - etf
            new.append(
                Outcome(
                    alert_id,
                    h,
                    rule_id,
                    mode,
                    security_id,
                    alert_date,
                    entry,
                    exit_day,
                    stock,
                    etf,
                    excess,
                    excess < 0,
                )
            )
    rows = [
        [
            o.alert_id, o.horizon_days, o.rule_id, o.mode, o.security_id, o.alert_date,
            o.entry_date, o.resolved_on, o.stock_ret, o.etf_ret, o.excess, o.useful, now,
        ]
        for o in new
    ]  # fmt: skip
    if rows:
        con.begin()
        try:
            con.executemany(
                "INSERT INTO alert_outcomes (alert_id, horizon_days, rule_id, mode, "
                "security_id, alert_date, entry_date, resolved_on, stock_ret, etf_ret, "
                "excess, useful, resolved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            con.commit()
        except Exception:
            con.rollback()
            raise
    return new


def precision_report(con: duckdb.DuckDBPyConnection) -> list[RuleScore]:
    """Per (rule, mode, horizon): resolved and useful counts, precision, mean excess."""
    rows = con.execute(
        "SELECT rule_id, mode, horizon_days, count(*), "
        "count(*) FILTER (WHERE useful), avg(excess), "
        "count(DISTINCT entry_date) FROM alert_outcomes "
        "GROUP BY rule_id, mode, horizon_days ORDER BY rule_id, mode, horizon_days"
    ).fetchall()
    return [RuleScore(r, m, h, n, u, u / n, mean, e) for r, m, h, n, u, mean, e in rows]


def pending_overdue(
    con: duckdb.DuckDBPyConnection,
    trading_days: Sequence[date],
    rules: ScoringRules,
    today: date,
) -> list[tuple[str, int]]:
    """(alert_id, horizon) pairs whose exit day has passed but are unresolved (e.g. a
    suspended stock). Without this they silently drop out of precision."""
    _check_calendar(trading_days)
    placeholders = ", ".join("?" for _ in rules.scored_rules)
    alerts = con.execute(
        "SELECT alert_id, fired_at FROM alerts "
        f"WHERE security_id IS NOT NULL AND rule_id IN ({placeholders}) "
        "ORDER BY fired_at, alert_id",
        list(rules.scored_rules),
    ).fetchall()
    done = set(con.execute("SELECT alert_id, horizon_days FROM alert_outcomes").fetchall())
    out: list[tuple[str, int]] = []
    for alert_id, fired_at in alerts:
        entry_idx = bisect_right(trading_days, fired_at.astimezone(IST).date())
        for h in rules.horizons_days:
            exit_idx = entry_idx + h
            if (alert_id, h) in done or exit_idx >= len(trading_days):
                continue
            if trading_days[exit_idx] <= today:
                out.append((alert_id, h))
    return out
