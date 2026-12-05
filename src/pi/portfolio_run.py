"""Portfolio step of the evening run (WP W2a, implementation plan "Wave 2 (B6)").

`run_portfolio` runs after the daily processing. It turns the ledger CSVs in data/ledger/
and the stored prices into the `reports` table (the dashboard reads it), fires the alert
rules and scores past alerts. Six independent steps, each guarded and logged in `run_log`
as `portfolio:<step>` with detail `ok`, `skipped:<reason>` or `error:<repr>`:

    ledger -> reconcile -> prices -> analytics -> alerts -> scoring

Missing inputs skip the steps that need them; an error in one step never stops the next and
never reaches the caller (the pipeline also wraps the whole call). Nothing here predicts a
direction or produces an order; the weighting report is advisory.

Judgement calls (see the WP report):
- Reports are keyed by `asof`, the newest trade date with a bhavcopy (else today, IST).
- Quantities come from the ledger only. Corporate actions are not applied to the book
  automatically, so after a split the quantity is stale until the ledger records it; the
  reconcile report then shows a mismatch. Prices are adjusted, the newest close is raw.
- Risk and weighting use the last RISK_WINDOW aligned daily returns.
- The scoring ETF is the bhavcopy symbol ETF_SYMBOL; without it the outcomes are not resolved.
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import duckdb
import numpy as np
import polars as pl

from pi.alerts import engine, rules, run_alerts
from pi.alerts.telegram import AlertMessage
from pi.analytics import factors, portfolio, weighting
from pi.analytics.series import InsufficientHistory
from pi.config import Configs
from pi.evaluate import alert_scoring
from pi.ledger import book as ledger
from pi.ledger.importer import TradeImportError, load_holdings, load_opening, load_trades
from pi.ledger.reconcile import reconcile
from pi.ledger.tax import TaxScopeError, compute_fy, fy_bounds, fy_start_year
from pi.refdata import securities
from pi.refdata.calendar import trading_days
from pi.store.adjust import adjust_prices, latest_actions
from pi.store.clock import IST, decision_cutoff, require_aware
from pi.store.raw import RawStore

MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """CREATE TABLE IF NOT EXISTS reports (
            asof_date DATE NOT NULL,
            kind VARCHAR NOT NULL,
            payload_json VARCHAR NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (asof_date, kind)
        )""",
    ),
)

PRICE_SERIES = ("EQ", "BE", "BZ")
MIN_RISK_DAYS = 30
RISK_WINDOW = 252  # trailing aligned daily returns used for risk and weighting
ETF_SYMBOL = "NIFTYBEES"  # scoring benchmark, read from the bhavcopy
SURVEILLANCE_SOURCES = (
    "surveillance_asm_lt",
    "surveillance_asm_st",
    "surveillance_gsm",
    "surveillance_esm",
)
_SUBJECT = re.compile(r"^[A-Z0-9][A-Z0-9&\-]{0,19}$")  # what Telegram may show (telegram.py)


class _Skip(Exception):
    """A step has nothing to do (missing input). The message is the reason."""


class _Partial(Exception):
    """Some reports were written, some skipped for a stated reason: logged as ok (...)."""


@dataclass
class PortfolioResult:
    steps: dict[str, str] = field(default_factory=dict)  # step -> ok | skipped:.. | error:..
    reports: list[str] = field(default_factory=list)  # kinds written
    fired: list[engine.Fired] = field(default_factory=list)
    run_alerts: list[str] = field(default_factory=list)
    asof: date | None = None


@dataclass
class _Ctx:
    con: duckdb.DuckDBPyConnection
    root: Path
    store: RawStore
    cfg: Configs
    now: datetime
    notifier: run_alerts.Notifier | None
    today: date
    run_id: str = field(default_factory=lambda: uuid4().hex)
    asof: date = field(init=False)
    result: PortfolioResult = field(default_factory=PortfolioResult)
    entries: list = field(default_factory=list)
    book: ledger.Book | None = None
    prices: pl.DataFrame | None = None  # adjusted; security_id, trade_date, series, open..volume
    actions: pl.DataFrame | None = None  # latest corp actions with security_id
    tri: dict[date, float] = field(default_factory=dict)
    tax: dict | None = None
    _isin_map: dict[str, int] | None = None
    _positions: list[dict] | None = None

    def __post_init__(self) -> None:
        self.asof = self.today

    @property
    def ledger_dir(self) -> Path:
        return self.root / "data" / "ledger"

    @property
    def cutoff(self) -> datetime:
        return decision_cutoff(self.today)


# --------------------------------------------------------------------------- helpers


def _clean(x):
    """JSON-safe copy: str keys, Decimal and numpy to float, NaN and inf to null."""
    if isinstance(x, dict):
        return {str(k): _clean(v) for k, v in x.items()}
    if isinstance(x, list | tuple):
        return [_clean(v) for v in x]
    if isinstance(x, Decimal | np.floating):
        x = float(x)
    if isinstance(x, np.integer):
        return int(x)
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, date | datetime):
        return x.isoformat()
    return x


def _write_report(ctx: _Ctx, kind: str, payload) -> None:
    ctx.con.execute(
        "INSERT OR REPLACE INTO reports (asof_date, kind, payload_json, created_at) "
        "VALUES (?, ?, ?, ?)",
        [ctx.asof, kind, json.dumps(_clean(payload), allow_nan=False), ctx.now],
    )
    ctx.result.reports.append(kind)


def _fire(ctx: _Ctx, message: AlertMessage) -> None:
    ctx.result.run_alerts.append(run_alerts.fire(ctx.con, message, ctx.notifier, ctx.now))


def _isin_to_sid(ctx: _Ctx) -> dict[str, int]:
    """Every known ISIN to its surviving security_id (merged aliases followed)."""
    if ctx._isin_map is None:
        merged = dict(
            ctx.con.execute(
                "SELECT security_id, merged_into FROM securities WHERE merged_into IS NOT NULL"
            ).fetchall()
        )

        def canon(sid: int) -> int:
            seen = set()
            while sid in merged and sid not in seen:
                seen.add(sid)
                sid = merged[sid]
            return sid

        ctx._isin_map = {
            isin: canon(int(sid))
            for isin, sid in ctx.con.execute("SELECT isin, security_id FROM isin_map").fetchall()
        }
    return ctx._isin_map


def _ticker(ctx: _Ctx, sid: int) -> str | None:
    sym = securities.symbol_on(ctx.con, sid, ctx.asof)
    return sym if sym and _SUBJECT.match(sym) else None


def _symbol(ctx: _Ctx, sid: int) -> str | None:
    return securities.symbol_on(ctx.con, sid, ctx.asof)


def _need_book(ctx: _Ctx) -> ledger.Book:
    if ctx.book is None:
        raise _Skip("ledger unavailable")
    return ctx.book


def _need_prices(ctx: _Ctx) -> pl.DataFrame:
    if ctx.prices is None:
        raise _Skip("prices unavailable")
    return ctx.prices


def _entry_date(e) -> date:
    return e.acquired if isinstance(e, ledger.Opening) else e.trade_date


def _lookup(ctx: _Ctx) -> Callable[[str], int | None]:
    return lambda isin: securities.security_for_isin(ctx.con, isin)


# --------------------------------------------------------------------------- 1. ledger


def _step_ledger(ctx: _Ctx) -> None:
    d = ctx.ledger_dir
    if not d.is_dir():
        raise _Skip("no data/ledger directory")
    openings, trades = sorted(d.glob("opening*.csv")), sorted(d.glob("trades*.csv"))
    if not openings and not trades:
        raise _Skip("no opening*.csv or trades*.csv in data/ledger")
    holidays = ctx.cfg.calendar.holiday_dates
    lookup = _lookup(ctx)
    entries: list = []
    try:
        for p in openings:
            try:
                entries += load_opening(p, lookup)
            except TradeImportError as exc:
                raise TradeImportError(f"{p.name}: {exc}") from exc
        for p in trades:
            try:
                entries += load_trades(p, lookup, holidays)
            except TradeImportError as exc:
                raise TradeImportError(f"{p.name}: {exc}") from exc
        book = ledger.build(entries, ctx.cfg.tax)
    except (TradeImportError, ledger.LedgerError, TaxScopeError):
        _fire(ctx, AlertMessage("red", "LEDGER_INVALID"))
        raise
    ctx.entries, ctx.book = entries, book


# --------------------------------------------------------------------------- 2. reconcile


def _step_reconcile(ctx: _Ctx) -> None:
    book = _need_book(ctx)
    files = sorted(ctx.ledger_dir.glob("holdings*.csv"))
    if not files:
        raise _Skip("no holdings*.csv in data/ledger")
    path = files[-1]
    try:
        held = load_holdings(path, _lookup(ctx))
    except TradeImportError as exc:
        _fire(ctx, AlertMessage("red", "LEDGER_INVALID"))
        raise TradeImportError(f"{path.name}: {exc}") from exc
    if not held:
        raise _Skip(f"{path.name} has no rows")
    as_of = max(h.as_of for h in held)
    if book.trades and max(t[0] for t in book.trades) > as_of:
        # reconcile wants a book without later trades: rebuild from the entries up to as_of
        book = ledger.build([e for e in ctx.entries if _entry_date(e) <= as_of], ctx.cfg.tax)
    found = reconcile(book, held, as_of)
    rows = [{**asdict(m), "symbol": _symbol(ctx, m.security_id)} for m in found]
    _write_report(ctx, "reconcile", {"as_of": as_of, "file": path.name, "mismatches": rows})
    if found:
        _fire(ctx, AlertMessage("red", "HOLDINGS_MISMATCH"))


# --------------------------------------------------------------------------- 3. prices


def _map_actions(ctx: _Ctx, latest: pl.DataFrame) -> pl.DataFrame:
    """Attach security_id by the symbol the security carried on the ex-date."""
    by_symbol: dict[str, list[tuple[date, date | None, int]]] = defaultdict(list)
    for sid, sym, start, end in ctx.con.execute(
        "SELECT security_id, symbol, valid_from, valid_to FROM symbol_history"
    ).fetchall():
        by_symbol[sym].append((start, end, int(sid)))
    pairs = []
    for sym, ex in latest.select("symbol", "ex_date").unique().iter_rows():
        if ex is None:
            continue
        for start, end, sid in by_symbol.get(sym, ()):
            if start <= ex and (end is None or ex < end):
                pairs.append((sym, ex, sid))
                break
    schema = {"symbol": pl.String, "ex_date": pl.Date, "security_id": pl.Int64}
    return latest.join(pl.DataFrame(pairs, schema=schema, orient="row"), on=["symbol", "ex_date"])


def _step_prices(ctx: _Ctx) -> None:
    raw = ctx.store.as_of("bhavcopy", ctx.cutoff)
    if raw.height == 0:
        raise _Skip("no bhavcopy")
    isin_map = _isin_to_sid(ctx)
    ids = pl.DataFrame(
        {"isin": list(isin_map), "security_id": list(isin_map.values())},
        schema={"isin": pl.String, "security_id": pl.Int64},
    )
    rows = (
        raw.filter(pl.col("series").is_in(PRICE_SERIES) & (pl.col("close") > 0))
        .filter(pl.col("close").is_finite())
        .join(ids, on="isin")
        .with_columns(pl.when(pl.col("series") == "EQ").then(0).otherwise(1).alias("_p"))
        .sort("security_id", "trade_date", "_p")
        .unique(subset=["security_id", "trade_date"], keep="first", maintain_order=True)
        .select("security_id", "trade_date", "series", "open", "high", "low", "close", "volume")
    )
    if rows.height == 0:
        raise _Skip("no bhavcopy rows map to known securities")

    split_bonus = pl.DataFrame(
        schema={
            "security_id": pl.Int64,
            "action_type": pl.String,
            "ex_date": pl.Date,
            "ratio_new": pl.Int64,
            "ratio_old": pl.Int64,
        }
    )
    corp = ctx.store.as_of("corp_actions", ctx.cutoff)
    if corp.height:
        ctx.actions = _map_actions(ctx, latest_actions(corp))
        split_bonus = (
            ctx.actions.filter(
                pl.col("action_type").is_in(["split", "bonus"])
                & (pl.col("ratio_new") > 0)
                & (pl.col("ratio_old") > 0)
            )
            .select(split_bonus.columns)
            .unique(subset=["security_id", "action_type", "ex_date"], keep="first")
        )
    ctx.prices = adjust_prices(rows, split_bonus, ctx.today)
    ctx.asof = ctx.prices["trade_date"].max()
    ctx.result.asof = ctx.asof

    tri = ctx.store.as_of("nifty500_tri", ctx.cutoff)
    ctx.tri = {
        d: float(v)
        for d, v in tri.select("trade_date", "tri").iter_rows()
        if v is not None and math.isfinite(v) and v > 0
    }


# --------------------------------------------------------------------------- 4. analytics


def _positions(ctx: _Ctx) -> list[dict]:
    """One row per held security: qty, credited qty, cost, value at the newest close, weight."""
    if ctx._positions is not None:
        return ctx._positions
    book, prices = _need_book(ctx), _need_prices(ctx)
    last = dict(
        prices.sort("security_id", "trade_date")
        .group_by("security_id")
        .agg(pl.col("close").last())
        .iter_rows()
    )
    out = []
    for sid in sorted({lot.security for lot in book.open_lots()}):
        lots = book.open_lots(sid)
        qty = sum(lot.qty for lot in lots)
        credited = sum(book.credited_qty(sid, dm, ctx.asof) for dm in {lot.demat for lot in lots})
        cost = float(sum(lot.cost for lot in lots))
        close = last.get(sid)
        value = qty * close if close else None
        out.append(
            {
                "security_id": sid,
                "symbol": _symbol(ctx, sid),
                "qty": qty,
                "credited_qty": credited,
                "value": value,
                "weight": None,
                "cost": cost,
                "unrealised": None if value is None else value - cost,
                "first_acquired": min(lot.acquired for lot in lots),
            }
        )
    total = sum(p["value"] for p in out if p["value"])
    for p in out:
        if p["value"] and total > 0:
            p["weight"] = p["value"] / total
    ctx._positions = out
    return out


def _aligned_returns(ctx: _Ctx, ids: list[int]) -> np.ndarray:
    """Daily returns (days x ids) over the dates on which every id has a close."""
    wide = (
        _need_prices(ctx)
        .filter(pl.col("security_id").is_in(ids))
        .pivot(on="security_id", index="trade_date", values="close")
        .sort("trade_date")
        .drop_nulls()
    )
    p = np.column_stack([wide[str(i)].to_numpy() for i in ids])
    return (p[1:] / p[:-1] - 1.0)[-RISK_WINDOW:]


def _report_holdings(ctx: _Ctx, pos: list[dict]) -> None:
    keys = ("security_id", "symbol", "qty", "credited_qty", "value", "weight", "cost", "unrealised")
    _write_report(ctx, "holdings", [{k: p[k] for k in keys} for p in pos])


def _report_risk(ctx: _Ctx, ids: list[int], w: dict[int, float], rets: np.ndarray) -> str | None:
    if rets.shape[0] < MIN_RISK_DAYS:
        return f"risk: only {rets.shape[0]} aligned days, need {MIN_RISK_DAYS}"
    r = portfolio.risk_contributions(ids, w, rets)
    _write_report(
        ctx,
        "risk",
        {
            "vol": r.vol,
            "contribution": r.contribution,
            "shrinkage": r.shrinkage,
            "concentration": portfolio.concentration(w),
            "days": rets.shape[0],
        },
    )
    return None


def _report_factors(ctx: _Ctx, w: dict[int, float]) -> None:
    prices = _need_prices(ctx)
    today_eq = prices.filter((pl.col("series") == "EQ") & (pl.col("trade_date") == ctx.asof))
    wanted = set(today_eq["security_id"].to_list()) | set(w)
    grouped = (
        prices.filter(pl.col("security_id").is_in(list(wanted)))
        .sort("security_id", "trade_date")
        .group_by("security_id", maintain_order=True)
        .agg(pl.col("close"))
    )
    universe = {int(s): np.array(c, dtype=np.float64) for s, c in grouped.iter_rows()}
    report = factors.factor_report(universe, w, ctx.cfg.rules.factors)
    _write_report(
        ctx,
        "factors",
        {
            name: {
                "portfolio": e.portfolio,
                "benchmark": e.benchmark,
                "active": e.active,
                "coverage": e.coverage,
                "flagged": e.flagged,
            }
            for name, e in report.factors.items()
        },
    )


NOTE_WEIGHTING = (
    "Advisory only: equal-risk-contribution weights from past volatility and correlation. "
    "No return forecast, and tax and trading costs are not included."
)


def _report_weighting(ctx: _Ctx, ids: list[int], values: dict[int, float], rets: np.ndarray):
    rules_w = ctx.cfg.rules.weighting
    if len(ids) < 2:
        payload: dict = {"skipped": "fewer than 2 priced holdings"}
    else:
        try:
            r = weighting.suggest(
                ids, values, rets, "erc", rules_w, ctx.cfg.rules.decide.min_sell_inr
            )
        except (weighting.CapInfeasible, InsufficientHistory) as exc:
            payload = {"skipped": str(exc)}
        else:
            payload = {
                "method": r.method,
                "rows": [
                    {
                        "sid": h.security_id,
                        "current_w": h.current_weight,
                        "target_w": h.target_weight,
                        "diff_inr": h.diff_inr,
                        "actionable": h.actionable,
                        "exceeds_cap": h.exceeds_cap,
                    }
                    for h in r.holdings
                ],
                "current_vol": r.current_vol,
                "target_vol": r.target_vol,
                "note": NOTE_WEIGHTING,
            }
    _write_report(ctx, "weighting", payload)


def _report_tax(ctx: _Ctx) -> None:
    book = _need_book(ctx)
    fy = fy_start_year(ctx.today)
    gains = book.realized_gains(*fy_bounds(fy))
    t = compute_fy(gains, ctx.cfg.tax, fy)
    ctx.tax = {
        "fy": fy,
        "realized_st": sum(g.amount for g in gains if g.kind == "short"),
        "realized_lt": sum(g.amount for g in gains if g.kind == "long"),
        "ltcg_used": t.exemption_used,
        "ltcg_limit": t.exemption_limit,
        "est_tax": t.total_tax,
        "carry_forward": asdict(t.carry_forward_out),
        "speculative_income": t.speculative_income,
        "needs_slab": t.needs_slab,
    }
    _write_report(ctx, "tax", ctx.tax)


def _step_analytics(ctx: _Ctx) -> None:
    _need_book(ctx)
    _need_prices(ctx)
    pos = _positions(ctx)
    if not pos:
        raise _Skip("no holdings")
    notes: list[str] = []
    errors: list[str] = []

    def sub(name: str, fn: Callable[[], str | None]) -> None:
        try:
            note = fn()
        except Exception as exc:
            errors.append(f"{name}: {exc!r}")
        else:
            if note:
                notes.append(note)

    sub("holdings", lambda: _report_holdings(ctx, pos))
    sub("tax", lambda: _report_tax(ctx))
    priced = [p for p in pos if p["value"]]
    if not priced:
        notes.append("risk, factors, weighting: no priced holdings")
    else:
        ids = [p["security_id"] for p in priced]
        values = {p["security_id"]: p["value"] for p in priced}
        w = portfolio.weights(values)
        state: dict[str, np.ndarray] = {}

        def rets() -> np.ndarray:
            if "r" not in state:
                state["r"] = _aligned_returns(ctx, ids)
            return state["r"]

        sub("risk", lambda: _report_risk(ctx, ids, w, rets()))
        sub("factors", lambda: _report_factors(ctx, w))
        sub("weighting", lambda: _report_weighting(ctx, ids, values, rets()))
    if errors:
        raise RuntimeError("; ".join(errors))
    if notes:
        raise _Partial("; ".join(notes))


# --------------------------------------------------------------------------- 5. alerts


def _stages(ctx: _Ctx) -> dict[int, tuple[str, ...]] | None:
    """Stages per security from the newest list of each surveillance source; None if the
    store has no surveillance list at all (then the rule is not evaluated)."""
    found = False
    out: dict[int, set[str]] = defaultdict(set)
    isin_map = _isin_to_sid(ctx)
    for src in SURVEILLANCE_SOURCES:
        parts = [d for d in ctx.store.partitions(src) if d <= ctx.today]
        if not parts:
            continue
        found = True
        rows = ctx.store.as_of(src, ctx.cutoff, start=parts[-1], end=parts[-1])
        for isin, stage in rows.select("isin", "stage").iter_rows():
            sid = isin_map.get(isin)
            if sid is not None:
                out[sid].add(stage)
    return {s: tuple(sorted(v)) for s, v in out.items()} if found else None


def _series_by_security(ctx: _Ctx, ids: list[int]) -> dict[int, tuple[list[date], list[float]]]:
    grouped = (
        _need_prices(ctx)
        .filter(pl.col("security_id").is_in(ids))
        .sort("security_id", "trade_date")
        .group_by("security_id", maintain_order=True)
        .agg(pl.col("trade_date"), pl.col("close"))
    )
    return {int(s): (d, c) for s, d, c in grouped.iter_rows()}


def _rule_holdings(
    ctx: _Ctx, sids: list[int], tickers: dict[int, str | None], stages: dict | None
) -> list[rules.Holding]:
    series = _series_by_security(ctx, sids) if ctx.prices is not None else {}
    first = {p["security_id"]: p["first_acquired"] for p in _positions(ctx)} if series else {}
    out = []
    for sid in sids:
        dates, closes = series.get(sid, ([], []))
        since, idx = [], []
        if ctx.tri:
            for d, c in zip(dates, closes, strict=True):
                if d >= first[sid] and d in ctx.tri:
                    since.append(c)
                    idx.append(ctx.tri[d])
        out.append(
            rules.Holding(
                sid,
                tickers[sid] or "",
                since,
                idx,
                tuple((stages or {}).get(sid, ())),
                closes,
            )
        )
    return out


def _step_alerts(ctx: _Ctx) -> None:
    book = _need_book(ctx)
    lots = book.open_lots()
    if not lots:
        raise _Skip("no holdings")
    cfg = ctx.cfg
    today = ctx.today
    sids = sorted({lot.security for lot in lots})
    tickers = {sid: _ticker(ctx, sid) for sid in sids}
    stages = _stages(ctx)
    holdings = [
        replace(h, ticker=tickers[h.security_id] or "?")
        for h in _rule_holdings(ctx, sids, tickers, stages)
    ]
    results: list[rules.RuleResult] = []
    if ctx.prices is not None and ctx.tri:
        results.append(rules.drawdown_rule(holdings, cfg.rules.alerts))
    if ctx.prices is not None:
        results.append(rules.risk_shift_rule(holdings, cfg.rules.alerts))
    if stages is not None:
        results.append(rules.surveillance_rule(holdings))
    results.append(
        rules.ltcg_soon_rule(
            lots, {s: t for s, t in tickers.items() if t}, today, cfg.tax, cfg.rules.alerts
        )
    )
    if ctx.tax is not None:
        results.append(
            rules.ltcg_headroom_rule(
                ctx.tax["ltcg_used"], ctx.tax["ltcg_limit"], ctx.tax["fy"], cfg.rules.alerts
            )
        )
    if ctx.actions is not None:
        events = {
            (sid, kind, ex): rules.CorporateEvent(sid, tickers[sid], ex, kind)
            for sid, kind, ex in ctx.actions.select("security_id", "action_type", "ex_date")
            .filter(pl.col("security_id").is_in(sids) & (pl.col("ex_date") >= today))
            .iter_rows()
        }
        results.append(rules.ca_ahead_rule(list(events.values()), today, cfg.rules.alerts))
    ctx.result.fired = engine.process(
        ctx.con,
        results,
        cfg.rules.alerts,
        ctx.now,
        ctx.notifier,
        rules_ver=cfg.versions["rules"],
        holidays=cfg.calendar.holiday_dates,
    )


# --------------------------------------------------------------------------- 6. scoring


def _step_scoring(ctx: _Ctx) -> None:
    prices = _need_prices(ctx)
    etf = ctx.con.execute(
        "SELECT security_id FROM symbol_history WHERE symbol = ? AND valid_from <= ? "
        "AND (valid_to IS NULL OR ? < valid_to) LIMIT 1",
        [ETF_SYMBOL, ctx.asof, ctx.asof],
    ).fetchone()
    earliest = ctx.con.execute("SELECT min(fired_at) FROM alerts").fetchone()[0]
    reason = None
    if etf is None:
        reason = f"ETF {ETF_SYMBOL} is not in the bhavcopy"
    elif earliest is not None:
        etf_sid = int(etf[0])
        alert_sids = [
            int(r[0])
            for r in ctx.con.execute(
                "SELECT DISTINCT security_id FROM alerts WHERE security_id IS NOT NULL"
            ).fetchall()
        ]
        opens = {
            (s, d): o
            for s, d, o in prices.filter(pl.col("security_id").is_in([*alert_sids, etf_sid]))
            .select("security_id", "trade_date", "open")
            .iter_rows()
        }
        present = ctx.store.partitions("bhavcopy")
        start = min([present[0], earliest.astimezone(IST).date()]) if present else ctx.today
        days = trading_days(start, ctx.today, ctx.cfg.calendar.holiday_dates, present)
        alert_scoring.resolve(
            ctx.con,
            days,
            lambda sid, d: opens.get((sid, d)),
            lambda d: opens.get((etf_sid, d)),
            ctx.cfg.rules.scoring,
            ctx.now,
        )
    _write_report(
        ctx, "alert_precision", [asdict(s) for s in alert_scoring.precision_report(ctx.con)]
    )
    if reason:
        raise _Skip(reason)


# --------------------------------------------------------------------------- driver

_STEPS = (
    ("ledger", "_step_ledger"),
    ("reconcile", "_step_reconcile"),
    ("prices", "_step_prices"),
    ("analytics", "_step_analytics"),
    ("alerts", "_step_alerts"),
    ("scoring", "_step_scoring"),
)


def _run_step(ctx: _Ctx, name: str, fn: Callable[[_Ctx], None]) -> str:
    try:
        fn(ctx)
        detail = "ok"
    except _Skip as skip:
        detail = f"skipped:{skip}"
    except _Partial as note:
        detail = f"ok ({note})"
    except Exception as exc:
        detail = f"error:{exc!r}"
    with suppress(Exception):  # a failed log write must not stop the remaining steps
        ctx.con.execute(
            "INSERT INTO run_log VALUES (?, ?, ?, ?, ?, ?)",
            [ctx.run_id, None, ctx.now, ctx.now, f"portfolio:{name}", detail],
        )
    ctx.result.steps[name] = detail
    return detail


def run_portfolio(
    con: duckdb.DuckDBPyConnection,
    root: Path,
    store: RawStore,
    cfg: Configs,
    now: datetime,
    notifier: run_alerts.Notifier | None = None,
) -> PortfolioResult:
    """Run the six portfolio steps. Never raises for a step failure; see the module doc.

    Needs the `reports` and `alert_outcomes` tables (`db.migrate` with MIGRATIONS here and
    `alert_scoring.MIGRATIONS`); the evening run migrates them."""
    now = require_aware(now)
    ctx = _Ctx(con, Path(root), store, cfg, now, notifier, now.astimezone(IST).date())
    for name, fn_name in _STEPS:
        _run_step(ctx, name, globals()[fn_name])  # looked up per call so tests can patch a step
    ctx.result.asof = ctx.asof
    return ctx.result
