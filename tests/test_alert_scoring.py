"""WP A3: alert scoring from hand-worked opens."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from pi.config import ScoringRules, load_all
from pi.evaluate import alert_scoring as s
from pi.store import db
from pi.store.clock import IST

RULES = load_all(Path(__file__).resolve().parents[1] / "config").rules.scoring
NOW = datetime(2026, 12, 1, tzinfo=UTC)

# Copied from pi.alerts.run_alerts so this layer never imports it.
ALERTS_DDL = """CREATE TABLE IF NOT EXISTS alerts (
        alert_id VARCHAR PRIMARY KEY,
        rule_id VARCHAR NOT NULL,
        rules_ver VARCHAR,
        severity VARCHAR NOT NULL,
        security_id INTEGER,
        subject VARCHAR,
        fired_at TIMESTAMPTZ NOT NULL,
        mode VARCHAR NOT NULL,
        payload_json VARCHAR,
        delivered BOOLEAN NOT NULL,
        error VARCHAR,
        acked_at TIMESTAMPTZ
    )"""

D0 = date(2026, 1, 5)  # a Monday; the calendar is 70 consecutive weekdays from here
DAYS = [D0 + timedelta(days=i) for i in range(200) if (D0 + timedelta(days=i)).weekday() < 5][:70]


@pytest.fixture
def con(tmp_path: Path) -> duckdb.DuckDBPyConnection:
    c = db.connect(tmp_path / "t.duckdb")
    db.migrate(c, "core", db.CORE_MIGRATIONS)
    c.execute(ALERTS_DDL)
    db.migrate(c, "evaluate", s.MIGRATIONS)
    return c


def add(con, alert_id, fired_at, rule="DRAWDOWN", sec: int | None = 1, mode="live") -> None:
    con.execute(
        "INSERT INTO alerts (alert_id, rule_id, severity, security_id, fired_at, mode, "
        "delivered) VALUES (?, ?, 'red', ?, ?, ?, TRUE)",
        [alert_id, rule, sec, fired_at, mode],
    )


def at_ist(d: date, hh=19, mm=0) -> datetime:
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=IST)


def run(con, stock: dict[date, float], etf: dict[date, float], days=DAYS, rules=RULES):
    return s.resolve(con, days, lambda _sec, d: stock.get(d), etf.get, rules, NOW)


def legs(entry_idx: int, h: int, stock_in, stock_out, etf_in, etf_out):
    e, x = DAYS[entry_idx], DAYS[entry_idx + h]
    return {e: stock_in, x: stock_out}, {e: etf_in, x: etf_out}


def test_returns_from_the_open_after_the_alert(con) -> None:
    add(con, "a", at_ist(DAYS[2]))  # alert evening of day 2 -> entry day 3, exit day 23
    stock, etf = legs(3, 20, 100.0, 90.0, 200.0, 210.0)
    stock[DAYS[2]] = 1.0  # the alert-day open must not be used
    [o] = run(con, stock, etf)
    assert (o.alert_date, o.resolved_on, o.horizon_days) == (DAYS[2], DAYS[23], 20)
    assert o.stock_ret == pytest.approx(-0.10)
    assert o.etf_ret == pytest.approx(0.05)
    assert o.excess == pytest.approx(-0.15)
    assert o.useful is True
    row = con.execute("SELECT useful, resolved_on, resolved_at FROM alert_outcomes").fetchone()
    assert row == (True, DAYS[23], NOW)


def test_ist_date_is_used_not_utc(con) -> None:
    late = at_ist(DAYS[2], 23, 30)  # 18:00 UTC the same day: IST date == UTC date
    early = at_ist(DAYS[3], 0, 30)  # 19:00 UTC on DAYS[2]: the UTC date is a day earlier
    assert early.astimezone(UTC).date() == DAYS[2]
    add(con, "late", late)
    add(con, "early", early)
    stock, etf = legs(3, 20, 100.0, 110.0, 100.0, 100.0)  # entry day 3: used by "late"
    stock2, etf2 = legs(4, 20, 100.0, 80.0, 100.0, 100.0)  # entry day 4: used by "early"
    stock.update(stock2)
    etf.update(etf2)
    got = {o.alert_id: o for o in run(con, stock, etf)}
    assert got["late"].alert_date == DAYS[2] and got["late"].resolved_on == DAYS[23]
    # A UTC date would have given entry day 3 and exit day 23 for "early" too.
    assert got["early"].alert_date == DAYS[3] and got["early"].resolved_on == DAYS[24]
    assert got["late"].useful is False and got["early"].useful is True


def test_alert_on_a_non_trading_day_enters_next_trading_day(con) -> None:
    saturday = DAYS[4] + timedelta(days=1)  # DAYS[4] is a Friday
    assert saturday.weekday() == 5
    add(con, "w", at_ist(saturday, 10))
    stock, etf = legs(5, 20, 50.0, 55.0, 100.0, 100.0)
    [o] = run(con, stock, etf)
    assert o.resolved_on == DAYS[25] and o.stock_ret == pytest.approx(0.10)


def test_not_resolved_before_the_exit_day_exists(con) -> None:
    add(con, "a", at_ist(DAYS[49]))  # entry day 50, 20-day exit would be index 70: missing
    stock = {d: 100.0 for d in DAYS}
    assert run(con, stock, dict(stock)) == []
    # one day shorter and the exit (index 69, the last day) exists
    nineteen = ScoringRules(horizons_days=[19], scored_rules=["DRAWDOWN"])
    assert len(run(con, stock, dict(stock), rules=nineteen)) == 1


def test_alert_after_the_last_trading_day_waits(con) -> None:
    add(con, "a", at_ist(DAYS[-1]))
    assert run(con, {}, {}) == []


@pytest.mark.parametrize("missing", ["stock_entry", "stock_exit", "etf_entry", "etf_exit"])
def test_missing_open_is_not_resolved_then_resolves_when_present(con, missing) -> None:
    add(con, "a", at_ist(DAYS[2]))
    stock, etf = legs(3, 20, 100.0, 90.0, 100.0, 100.0)
    book = {
        "stock_entry": (stock, DAYS[3]),
        "stock_exit": (stock, DAYS[23]),
        "etf_entry": (etf, DAYS[3]),
        "etf_exit": (etf, DAYS[23]),
    }
    prices, day = book[missing]
    saved = prices.pop(day)
    assert run(con, stock, etf) == []
    prices[day] = saved
    assert len(run(con, stock, etf)) == 1


def test_idempotent_second_run_inserts_nothing_and_never_rescores(con) -> None:
    add(con, "a", at_ist(DAYS[2]))
    stock, etf = legs(3, 20, 100.0, 90.0, 100.0, 100.0)
    assert len(run(con, stock, etf)) == 1
    stock[DAYS[23]] = 150.0  # a restated price must not change a settled outcome
    assert run(con, stock, etf) == []
    count, excess = con.execute("SELECT count(*), min(excess) FROM alert_outcomes").fetchone()
    assert count == 1 and excess == pytest.approx(-0.10)


def test_unscored_rules_and_null_security_are_skipped(con) -> None:
    add(con, "tax", at_ist(DAYS[2]), rule="LTCG_SOON")
    add(con, "nosec", at_ist(DAYS[2]), sec=None)
    add(con, "ok", at_ist(DAYS[2]), rule="SURVEILLANCE")
    stock, etf = legs(3, 20, 100.0, 90.0, 100.0, 100.0)
    assert [o.alert_id for o in run(con, stock, etf)] == ["ok"]


def test_20_day_resolves_while_60_day_is_pending(con) -> None:
    add(con, "a", at_ist(DAYS[8]))  # entry 9: exits 29 and 69 (both exist)
    add(con, "b", at_ist(DAYS[9]))  # entry 10: exits 30 and 70 (60-day missing)
    flat_prices = {d: 100.0 for d in DAYS}
    got = {(o.alert_id, o.horizon_days) for o in run(con, flat_prices, dict(flat_prices))}
    assert got == {("a", 20), ("a", 60), ("b", 20)}
    assert run(con, flat_prices, dict(flat_prices)) == []


def test_pending_60_day_resolves_on_a_later_run(con) -> None:
    add(con, "b", at_ist(DAYS[9]))  # entry 10: 60-day exit is index 70
    stock = {d: 100.0 for d in DAYS}
    etf = dict(stock)
    assert {o.horizon_days for o in run(con, stock, etf)} == {20}
    d70 = DAYS[-1] + timedelta(days=3)  # last day is a Friday: next trading day is Monday
    assert d70.weekday() == 0
    stock[d70], etf[d70] = 80.0, 100.0
    [o] = run(con, stock, etf, days=[*DAYS, d70])
    assert o.horizon_days == 60 and o.stock_ret == pytest.approx(-0.20) and o.useful


def test_precision_report_maths_and_live_shadow_separate(con) -> None:
    excess = {"a": -0.10, "b": -0.02, "c": 0.06, "d": 0.04, "s": -0.30}  # live: 2 of 4 useful
    for sec, aid in enumerate(excess, start=1):
        add(con, aid, at_ist(DAYS[2]), mode="shadow" if aid == "s" else "live", sec=sec)
    exit_open = {sec: 100.0 * (1 + x) for sec, x in enumerate(excess.values(), start=1)}

    def opens(sec: int, d: date) -> float | None:
        return {DAYS[3]: 100.0, DAYS[23]: exit_open[sec]}.get(d)

    etf = {DAYS[3]: 100.0, DAYS[23]: 100.0}
    one = ScoringRules(horizons_days=[20], scored_rules=["DRAWDOWN"])
    assert len(s.resolve(con, DAYS, opens, etf.get, one, NOW)) == 5
    live, shadow = s.precision_report(con)
    assert (live.rule_id, live.mode, live.horizon_days) == ("DRAWDOWN", "live", 20)
    assert (live.resolved, live.useful, live.precision) == (4, 2, 0.5)
    assert live.mean_excess == pytest.approx((-0.10 - 0.02 + 0.06 + 0.04) / 4)
    assert (shadow.mode, shadow.resolved, shadow.useful, shadow.precision) == ("shadow", 1, 1, 1.0)
    assert shadow.mean_excess == pytest.approx(-0.30)


def test_precision_report_empty(con) -> None:
    assert s.precision_report(con) == []


def test_resolve_rejects_naive_datetime(con) -> None:
    with pytest.raises(ValueError, match="naive"):
        s.resolve(con, DAYS, lambda *_: None, lambda _d: None, RULES, datetime(2026, 12, 1))  # noqa: DTZ001


@pytest.mark.parametrize("bad", [float("nan"), 0.0, -5.0, float("inf")])
def test_non_finite_or_non_positive_exit_open_stays_unresolved(con, bad) -> None:
    add(con, "a", at_ist(DAYS[2]))
    stock, etf = legs(3, 20, 100.0, bad, 100.0, 100.0)
    assert run(con, stock, etf) == []
    assert con.execute("SELECT count(*) FROM alert_outcomes").fetchone() == (0,)


def test_calendar_must_be_strictly_increasing(con) -> None:
    with pytest.raises(ValueError, match="strictly increasing"):
        run(con, {}, {}, days=[DAYS[1], DAYS[0]])
    with pytest.raises(ValueError, match="strictly increasing"):
        s.pending_overdue(con, [DAYS[0], DAYS[0]], RULES, DAYS[-1])


def test_exit_day_after_now_is_not_resolved(con) -> None:
    add(con, "a", at_ist(DAYS[2]))
    stock, etf = legs(3, 20, 100.0, 90.0, 100.0, 100.0)
    early = at_ist(DAYS[22], 12)  # one day before the exit day
    assert s.resolve(con, DAYS, lambda _s, d: stock.get(d), etf.get, RULES, early) == []
    on_day = at_ist(DAYS[23], 12)
    assert len(s.resolve(con, DAYS, lambda _s, d: stock.get(d), etf.get, RULES, on_day)) == 1


def test_entry_dates_counts_distinct_entry_days(con) -> None:
    for i, d in enumerate([DAYS[2], DAYS[2], DAYS[3]]):
        add(con, f"x{i}", at_ist(d), sec=i + 1)
    prices = {d: 100.0 for d in DAYS}
    run(
        con, prices, dict(prices), rules=ScoringRules(horizons_days=[20], scored_rules=["DRAWDOWN"])
    )
    [row] = s.precision_report(con)
    assert (row.resolved, row.entry_dates) == (3, 2)


def test_pending_overdue_lists_passed_but_unresolved(con) -> None:
    add(con, "a", at_ist(DAYS[2]))  # 20-day exit DAYS[23]
    one = ScoringRules(horizons_days=[20], scored_rules=["DRAWDOWN"])
    assert s.pending_overdue(con, DAYS, one, DAYS[22]) == []
    assert s.pending_overdue(con, DAYS, one, DAYS[23]) == [("a", 20)]  # no opens: suspended
    prices = {d: 100.0 for d in DAYS}
    run(con, prices, dict(prices), rules=one)
    assert s.pending_overdue(con, DAYS, one, DAYS[30]) == []
