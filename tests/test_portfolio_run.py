"""WP W2a: the portfolio step of the evening run (reports, alerts, scoring)."""

from __future__ import annotations

import json
import shutil
from datetime import date, datetime, timedelta
from pathlib import Path

import polars as pl
import pytest

from pi import pipeline, portfolio_run
from pi.alerts import run_alerts
from pi.alerts.telegram import AlertMessage
from pi.config import load_all
from pi.evaluate import alert_scoring
from pi.refdata import securities
from pi.store import db
from pi.store.clock import IST
from pi.store.raw import RawStore
from tests.helpers import bhav_rows, sha_of

ROOT = Path(__file__).resolve().parents[1]
N_DAYS = 40
AAA, BBB, ETF = "INE000A01011", "INE000B01011", "INF000A01011"


def _weekdays(end: date, n: int) -> list[date]:
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return out[::-1]


DAYS = _weekdays(date(2026, 11, 20), N_DAYS)
LAST = DAYS[-1]
NOW = datetime(2026, 11, 20, 19, tzinfo=IST)


def wiggle(base: float, last: float, i: int) -> float:
    """Deterministic, varying closes ending exactly at `last`."""
    return float(last) if i == N_DAYS - 1 else base + ((i * 7) % 5 - 2) * 0.5 + i * 0.1


class Recorder:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send(self, message: AlertMessage) -> None:
        self.sent.append(message.text())


@pytest.fixture
def project(tmp_path: Path) -> Path:
    shutil.copytree(ROOT / "config", tmp_path / "config")
    return tmp_path


def build(
    project: Path,
    aaa: list[float] | None = None,
    bbb: list[float] | None = None,
    tri: list[float] | None = None,
    etf: list[float] | None = None,
    splits: dict[str, int] | None = None,
) -> None:
    """Bhavcopy for DAYS. prev_close is yesterday's close, as the exchange publishes it,
    divided by 2 on the day index given in `splits` (the caller supplies the halved prices)."""
    aaa = aaa or [wiggle(100, 120, i) for i in range(N_DAYS)]
    bbb = bbb or [wiggle(190, 200, i) for i in range(N_DAYS)]
    store = RawStore(project / "data" / "raw")
    for i, d in enumerate(DAYS):
        rows = [(AAA, "AAA", "EQ", aaa[i]), (BBB, "BBB", "EQ", bbb[i])]
        if etf:
            rows.append((ETF, "NIFTYBEES", "EQ", etf[i]))
        frames = []
        for isin, sym, series, close in rows:
            prev = (aaa, bbb, etf)[[AAA, BBB, ETF].index(isin)][max(i - 1, 0)]
            if (splits or {}).get(sym) == i:
                prev /= 2
            frames.append(
                bhav_rows(d, [(isin, sym, series)], close=close).with_columns(
                    pl.lit(prev).alias("prev_close")
                )
            )
        frame = pl.concat(frames)
        store.write(
            "bhavcopy", d, frame, source_file_sha=sha_of(frame), ingested_at=NOW - timedelta(days=1)
        )
        if tri:
            t = pl.DataFrame({"trade_date": [d], "tri": [tri[i]]})
            store.write(
                "nifty500_tri",
                d,
                t,
                source_file_sha=sha_of(t),
                ingested_at=NOW - timedelta(days=1),
            )


TRADES = (
    "trade_date,symbol,isin,side,qty,price,charges_ex_stt,stt,dp_charge,demat,credit_date\n"
    f"{DAYS[5]},AAA,{AAA},BUY,10,100,0,0,0,groww,\n"
    f"{DAYS[30]},AAA,{AAA},SELL,4,110,0,0,0,groww,\n"
)
OPENING = f"isin,demat,qty,cost,acquired,entered\n{BBB},groww,5,900,2025-01-02,2025-01-03\n"


def holdings_csv(aaa_qty: int = 6, bbb_qty: int = 5) -> str:
    return (
        "as_of,isin,symbol,qty,demat\n"
        f"{LAST},{AAA},AAA,{aaa_qty},groww\n"
        f"{LAST},{BBB},BBB,{bbb_qty},groww\n"
    )


def ledger(project: Path, trades: str = TRADES, holdings: str | None = None) -> None:
    d = project / "data" / "ledger"
    d.mkdir(parents=True, exist_ok=True)
    (d / "opening.csv").write_text(OPENING)
    (d / "trades.csv").write_text(trades)
    if holdings is not None:
        (d / "holdings.csv").write_text(holdings)


def query(project: Path, sql: str, params: list | None = None) -> list[tuple]:
    con = db.connect(project / "data" / "pi_read.duckdb", read_only=True)
    try:
        return con.execute(sql, params or []).fetchall()
    finally:
        con.close()


def report(project: Path, kind: str):
    rows = query(project, "SELECT payload_json FROM reports WHERE kind = ?", [kind])
    assert len(rows) == 1, f"report {kind!r}: {len(rows)} rows"
    return json.loads(rows[0][0])


def steps(project: Path) -> dict[str, str]:
    rows = query(
        project, "SELECT status, detail FROM run_log WHERE status LIKE 'portfolio:%' ORDER BY rowid"
    )
    return {s.removeprefix("portfolio:"): d for s, d in rows}


def sid_of(project: Path, isin: str) -> int:
    return query(project, "SELECT security_id FROM isin_map WHERE isin = ?", [isin])[0][0]


def test_end_to_end_reports_with_hand_checked_values(project: Path) -> None:
    build(project)
    ledger(project, holdings=holdings_csv())
    result = pipeline.run(project, now=NOW)
    assert result.status == "ok" and result.exit_code == 0
    assert steps(project) == {
        "ledger": "ok",
        "reconcile": "ok",
        "prices": "ok",
        "analytics": "ok",
        "alerts": "ok",
        "scoring": "skipped:ETF NIFTYBEES is not in the bhavcopy",
    }

    a, b = sid_of(project, AAA), sid_of(project, BBB)
    rows = {r["security_id"]: r for r in report(project, "holdings")}
    # AAA: bought 10, sold 4, so 6 at the last close of 120. BBB: opening 5 at 200.
    assert rows[a]["qty"] == 6 and rows[a]["credited_qty"] == 6
    assert rows[a]["value"] == pytest.approx(720.0)
    assert rows[a]["cost"] == pytest.approx(600.0)
    assert rows[a]["unrealised"] == pytest.approx(120.0)
    assert rows[b]["qty"] == 5 and rows[b]["value"] == pytest.approx(1000.0)
    assert rows[b]["cost"] == pytest.approx(900.0)
    assert rows[a]["weight"] == pytest.approx(720 / 1720)
    assert rows[b]["weight"] == pytest.approx(1000 / 1720)
    assert rows[a]["symbol"] == "AAA"

    risk = report(project, "risk")
    assert sum(risk["contribution"].values()) == pytest.approx(1.0)
    assert risk["vol"] > 0 and risk["days"] == N_DAYS - 1
    assert risk["concentration"]["top_weight"] == pytest.approx(1000 / 1720)

    tax = report(project, "tax")
    # sold 4 at 110 against cost 100: STCG of 40, taxed at 20% plus 4% cess
    assert tax["fy"] == 2026
    assert tax["realized_st"] == pytest.approx(40.0) and tax["realized_lt"] == 0
    assert tax["ltcg_used"] == 0 and tax["ltcg_limit"] == 125000
    assert tax["est_tax"] == pytest.approx(40 * 0.20 * 1.04)

    rec = report(project, "reconcile")
    assert rec["as_of"] == LAST.isoformat() and rec["mismatches"] == []
    # too little history for weights; with 2 stocks the factors have no universe to rank
    assert "skipped" in report(project, "weighting")
    factors = report(project, "factors")
    assert factors["momentum"]["portfolio"] is None and factors["momentum"]["flagged"] is True
    assert report(project, "alert_precision") == []


def test_mismatch_fires_holdings_mismatch(project: Path) -> None:
    build(project)
    ledger(project, holdings=holdings_csv(aaa_qty=7))
    rec = Recorder()
    result = pipeline.run(project, now=NOW, notifier=rec)
    assert result.status == "ok"
    mismatch = report(project, "reconcile")["mismatches"]
    assert len(mismatch) == 1
    assert (mismatch[0]["ledger_qty"], mismatch[0]["broker_qty"]) == (6, 7)
    assert mismatch[0]["symbol"] == "AAA"
    assert "🔴 HOLDINGS_MISMATCH" in rec.sent
    assert steps(project)["reconcile"] == "ok"


def test_reconcile_uses_the_book_as_of_the_holdings_date(project: Path) -> None:
    build(project)
    ledger(project)
    # the statement is from before the sale, so the broker still held 10 AAA
    stale = (
        "as_of,isin,symbol,qty,demat\n"
        f"{DAYS[20]},{AAA},AAA,10,groww\n"
        f"{DAYS[20]},{BBB},BBB,5,groww\n"
    )
    (project / "data" / "ledger" / "holdings.csv").write_text(stale)
    pipeline.run(project, now=NOW)
    assert report(project, "reconcile")["mismatches"] == []


def test_bad_trades_csv_fires_ledger_invalid_and_run_stays_ok(project: Path) -> None:
    build(project)
    ledger(project, trades="trade_date,symbol\n2026-10-05,AAA\n", holdings=holdings_csv())
    rec = Recorder()
    result = pipeline.run(project, now=NOW, notifier=rec)
    assert result.status == "ok" and result.exit_code == 0
    assert rec.sent == ["🔴 LEDGER_INVALID LEDGER"]
    got = steps(project)
    assert got["ledger"].startswith("error:") and "trades.csv" in got["ledger"]
    assert got["reconcile"] == "skipped:ledger unavailable"
    assert got["prices"] == "ok"  # independent of the ledger
    assert got["analytics"] == "skipped:ledger unavailable"
    assert query(project, "SELECT count(*) FROM reports WHERE kind <> 'alert_precision'")[0][0] == 0


def test_unknown_isin_is_a_ledger_error(project: Path) -> None:
    build(project)
    bad = TRADES.replace(AAA, "INE999Z99999")
    ledger(project, trades=bad)
    rec = Recorder()
    pipeline.run(project, now=NOW, notifier=rec)
    assert "unknown ISIN" in steps(project)["ledger"]
    assert rec.sent == ["🔴 LEDGER_INVALID LEDGER"]


def test_a_holdings_error_soon_after_a_ledger_error_still_alerts(project: Path) -> None:
    """Distinct subjects: the 20h cooldown is per (rule, subject), so one can't swallow the
    other (and a cooled-down alert is not remembered as sent)."""
    build(project)
    ledger(project, trades="trade_date,symbol\n2026-10-05,AAA\n")
    rec = Recorder()
    pipeline.run(project, now=NOW, notifier=rec)
    ledger(project, holdings="as_of,isin\nnope\n")  # ledger fixed, holdings file broken
    pipeline.run(project, now=NOW + timedelta(hours=1), notifier=rec)
    assert mine(rec) == ["🔴 LEDGER_INVALID LEDGER", "🔴 LEDGER_INVALID HOLDINGS"]


def test_selling_more_than_held_is_a_ledger_error(project: Path) -> None:
    build(project)
    ledger(project, trades=TRADES.replace(",SELL,4,", ",SELL,40,"))
    rec = Recorder()
    result = pipeline.run(project, now=NOW, notifier=rec)
    assert result.status == "ok"
    assert "LedgerError" in steps(project)["ledger"] and rec.sent == ["🔴 LEDGER_INVALID LEDGER"]


def test_no_ledger_directory_skips_with_reasons(project: Path) -> None:
    build(project)
    result = pipeline.run(project, now=NOW)
    assert result.status == "ok" and result.exit_code == 0
    got = steps(project)
    assert got["ledger"] == "skipped:no data/ledger directory"
    assert got["reconcile"] == got["analytics"] == "skipped:ledger unavailable"
    assert got["alerts"] == "skipped:ledger unavailable"
    assert got["prices"] == "ok"
    assert query(project, "SELECT count(*) FROM reports WHERE kind <> 'alert_precision'")[0][0] == 0


def test_no_holdings_csv_skips_reconcile_only(project: Path) -> None:
    build(project)
    ledger(project)
    pipeline.run(project, now=NOW)
    got = steps(project)
    assert got["reconcile"] == "skipped:no holdings*.csv with rows in data/ledger"
    assert got["analytics"].startswith("ok")


def test_empty_store_and_database_never_raise(project: Path) -> None:
    ledger(project)
    con = db.connect(project / "y.duckdb")
    for comp, migs in (
        ("core", db.CORE_MIGRATIONS),
        ("refdata", securities.MIGRATIONS),
        ("alerts", run_alerts.MIGRATIONS),
        ("scoring", alert_scoring.MIGRATIONS),
        ("reports", portfolio_run.MIGRATIONS),
    ):
        db.migrate(con, comp, migs)
    cfg = load_all(project / "config")
    out = portfolio_run.run_portfolio(con, project, RawStore(project / "data" / "raw"), cfg, NOW)
    assert out.steps["prices"] == "skipped:no bhavcopy"
    assert out.steps["ledger"].startswith("error:")  # ISINs unknown to an empty refdata
    assert out.steps["scoring"] == "skipped:prices unavailable"
    con.close()


def test_drawdown_fires_through_the_engine(project: Path) -> None:
    # AAA: bought on DAYS[5] at 100, peaks at 140, ends at 100 (-29% from peak) while the
    # index rises 10%, so it trails the index by 10 points (rule: 15% and 8%).
    aaa = [100.0] * 6 + [100 + 40 * min(i - 5, 15) / 15 for i in range(6, 21)]
    aaa += [140 - 40 * (i - 20) / (N_DAYS - 21) for i in range(21, N_DAYS)]
    aaa += [100.0] * (N_DAYS - len(aaa))
    aaa[-1] = 100.0
    tri = [1000 + 100 * i / (N_DAYS - 1) for i in range(N_DAYS)]
    build(project, aaa=aaa, tri=tri)
    ledger(project, trades=TRADES.replace(",SELL,4,", ",SELL,1,"), holdings=holdings_csv(9, 5))
    rec = Recorder()
    pipeline.run(project, now=NOW, notifier=rec)
    rows = query(project, "SELECT rule_id, subject, mode, severity, payload_json FROM alerts")
    assert [r[:4] for r in rows if r[0] == "DRAWDOWN"] == [("DRAWDOWN", "AAA", "live", "red")]
    payload = json.loads([r[4] for r in rows if r[0] == "DRAWDOWN"][0])
    assert payload["drawdown"] < -0.15 and payload["vs_index"] < -0.08
    assert "🔴 DRAWDOWN AAA" in rec.sent
    # no surveillance list or corporate actions in the store, so those rules did not run
    assert {r[0] for r in rows} == {"DRAWDOWN"}
    states = {r[0] for r in query(project, "SELECT rule_id FROM rule_state")}
    # reds have no shadow clock; RISK_SHIFT saw no 1-year history, so it was not evaluated
    assert states == {"LTCG_SOON", "LTCG_HEADROOM"}


def test_surveillance_and_ca_ahead_use_the_stored_lists(project: Path) -> None:
    build(project)
    ledger(project)
    store = RawStore(project / "data" / "raw")
    asm = pl.DataFrame({"list_date": [LAST], "symbol": ["AAA"], "isin": [AAA], "stage": ["GSM-2"]})
    store.write("surveillance_gsm", LAST, asm, source_file_sha="g", ingested_at=NOW)
    ca = pl.DataFrame(
        {
            "list_date": [LAST],
            "symbol": ["AAA"],
            "series": ["EQ"],
            "purpose": ["Dividend - Rs 2 Per Share"],
            "action_type": ["dividend"],
            "ex_date": [LAST + timedelta(days=3)],
            "record_date": [LAST + timedelta(days=4)],
            "ratio_new": [None],
            "ratio_old": [None],
            "amount": [2.0],
        },
        schema_overrides={"ratio_new": pl.Int64, "ratio_old": pl.Int64},
    )
    store.write("corp_actions", LAST, ca, source_file_sha="c", ingested_at=NOW)
    rec = Recorder()
    pipeline.run(project, now=NOW, notifier=rec)
    rows = query(project, "SELECT rule_id, subject, mode FROM alerts")
    assert ("SURVEILLANCE", "AAA", "live") in rows
    assert ("CA_AHEAD", "AAA", "shadow") in rows  # a new yellow rule starts in shadow
    assert rec.sent == ["🔴 SURVEILLANCE AAA"]


def test_reports_are_upserted_not_duplicated(project: Path) -> None:
    build(project)
    ledger(project, holdings=holdings_csv())
    pipeline.run(project, now=NOW)
    first = query(project, "SELECT kind, created_at FROM reports ORDER BY kind")
    later = NOW + timedelta(hours=2)
    result = pipeline.run(project, now=later)
    assert result.status == "noop"
    second = query(project, "SELECT kind, created_at FROM reports ORDER BY kind")
    assert [k for k, _ in second] == [k for k, _ in first]
    assert len({k for k, _ in second}) == len(second)
    assert all(b > a for (_, a), (_, b) in zip(first, second, strict=True))
    assert query(project, "SELECT count(DISTINCT asof_date) FROM reports")[0][0] == 1


def test_a_step_that_raises_never_changes_the_exit_code(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build(project)
    ledger(project, holdings=holdings_csv())

    def boom(ctx):
        raise RuntimeError("analytics exploded")

    monkeypatch.setattr(portfolio_run, "_step_analytics", boom)
    result = pipeline.run(project, now=NOW)
    assert result.status == "ok" and result.exit_code == pipeline.EXIT_OK
    got = steps(project)
    assert got["analytics"] == "error:RuntimeError('analytics exploded')"
    assert got["alerts"] == "ok" and got["scoring"].startswith("skipped:")  # later steps still ran
    assert query(project, "SELECT count(*) FROM reports WHERE kind = 'reconcile'")[0][0] == 1


def test_a_crash_in_the_whole_step_is_contained(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build(project)

    def boom(*args, **kwargs):
        raise RuntimeError("everything exploded")

    monkeypatch.setattr(portfolio_run, "run_portfolio", boom)
    result = pipeline.run(project, now=NOW)
    assert result.status == "ok" and result.exit_code == 0
    assert (
        query(project, "SELECT count(*) FROM run_log WHERE status = 'portfolio:crashed'")[0][0] == 1
    )
    assert result.streak == N_DAYS


def test_alert_scoring_resolves_against_the_etf(project: Path) -> None:
    etf = [100 + i * 0.5 for i in range(N_DAYS)]
    build(project, etf=etf)
    ledger(project)
    pipeline.run(project, now=NOW)
    a = sid_of(project, AAA)
    # an alert from 20 trading days before the end: the 20-day horizon is now resolvable
    fired = datetime.combine(DAYS[10], datetime.min.time(), tzinfo=IST).replace(hour=19)
    con = db.connect(project / "data" / "pi.duckdb")
    con.execute(
        "INSERT INTO alerts (alert_id, rule_id, rules_ver, severity, security_id, subject, "
        "fired_at, mode, payload_json, delivered) VALUES ('x', 'DRAWDOWN', 'v', 'red', ?, 'AAA', "
        "?, 'live', '{}', false)",
        [a, fired],
    )
    con.close()
    pipeline.run(project, now=NOW + timedelta(hours=1))
    assert steps(project)["scoring"] == "ok"
    (row,) = report(project, "alert_precision")
    assert (row["rule_id"], row["mode"], row["horizon_days"], row["resolved"]) == (
        "DRAWDOWN",
        "live",
        20,
        1,
    )
    out = query(project, "SELECT entry_date, resolved_on, etf_ret FROM alert_outcomes")
    assert out == [(DAYS[11], DAYS[31], pytest.approx(etf[31] / etf[11] - 1))]


# --------------------------------------------------------------------------- review fixes


def corp_action(kind: str, symbol: str, ex: date, new=None, old=None, amount=None) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "list_date": [LAST],
            "symbol": [symbol],
            "series": ["EQ"],
            "purpose": [f"{kind} test"],
            "action_type": [kind],
            "ex_date": [ex],
            "record_date": [ex],
            "ratio_new": [new],
            "ratio_old": [old],
            "amount": [amount],
        },
        schema_overrides={"ratio_new": pl.Int64, "ratio_old": pl.Int64, "amount": pl.Float64},
    )


def store_corp(project: Path, frame: pl.DataFrame) -> None:
    RawStore(project / "data" / "raw").write(
        "corp_actions", LAST, frame, source_file_sha="ca", ingested_at=NOW
    )


def drawdown_series() -> tuple[list[float], list[float]]:
    aaa = [100.0] * 6 + [100 + 40 * min(i - 5, 15) / 15 for i in range(6, 21)]
    aaa += [140 - 40 * (i - 20) / (N_DAYS - 21) for i in range(21, N_DAYS)]
    aaa += [100.0] * (N_DAYS - len(aaa))
    aaa[-1] = 100.0
    return aaa, [1000 + 100 * i / (N_DAYS - 1) for i in range(N_DAYS)]


def test_missing_symbol_gives_subject_none_and_alerts_keep_flowing(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    aaa, tri = drawdown_series()
    build(project, aaa=aaa, tri=tri)
    ledger(project, trades=TRADES.replace(",SELL,4,", ",SELL,1,"))
    monkeypatch.setattr(portfolio_run.securities, "symbol_on", lambda *a, **k: None)
    rec = Recorder()
    result = pipeline.run(project, now=NOW, notifier=rec)
    assert result.status == "ok"
    assert steps(project)["alerts"] == "ok"
    assert query(project, "SELECT subject FROM alerts WHERE rule_id = 'DRAWDOWN'") == [(None,)]
    assert rec.sent == ["🔴 DRAWDOWN"]
    pipeline.run(project, now=NOW + timedelta(hours=1), notifier=rec)  # the retry path
    assert steps(project)["alerts"] == "ok"


def test_generic_step_error_fires_portfolio_failed_once(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build(project)
    ledger(project)

    def boom(ctx):
        raise RuntimeError("x")

    monkeypatch.setattr(portfolio_run, "_step_analytics", boom)
    rec = Recorder()
    pipeline.run(project, now=NOW, notifier=rec)
    assert rec.sent == ["🔴 PORTFOLIO_FAILED ANALYTICS"]
    pipeline.run(project, now=NOW + timedelta(days=1), notifier=rec)  # unchanged problem
    assert rec.sent == ["🔴 PORTFOLIO_FAILED ANALYTICS"]


def test_ledger_error_does_not_also_fire_portfolio_failed(project: Path) -> None:
    build(project)
    ledger(project, trades="trade_date,symbol\n2026-10-05,AAA\n")
    rec = Recorder()
    pipeline.run(project, now=NOW, notifier=rec)
    assert rec.sent == ["🔴 LEDGER_INVALID LEDGER"]


def test_whole_step_crash_fires_portfolio_failed(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build(project)

    def boom(*args, **kwargs):
        raise RuntimeError("everything exploded")

    monkeypatch.setattr(portfolio_run, "run_portfolio", boom)
    rec = Recorder()
    assert pipeline.run(project, now=NOW, notifier=rec).exit_code == 0
    assert rec.sent == ["🔴 PORTFOLIO_FAILED"]


def split_project(project: Path, trades: str, holdings: str | None = None) -> None:
    ex = 20
    aaa = [100.0 + (i % 3) * 0.5 if i < ex else 50.0 + (i % 3) * 0.25 for i in range(N_DAYS)]
    aaa[-1] = 50.0
    build(project, aaa=aaa, splits={"AAA": ex})
    store_corp(project, corp_action("split", "AAA", DAYS[ex], 2, 1))
    ledger(project, trades=trades, holdings=holdings)


SPLIT_BUY = (
    "trade_date,symbol,isin,side,qty,price,charges_ex_stt,stt,dp_charge,demat,credit_date\n"
    f"{DAYS[5]},AAA,{AAA},BUY,10,100,0,0,0,groww,\n"
)


def test_split_reaches_the_book(project: Path) -> None:
    split_project(project, SPLIT_BUY, holdings_csv(aaa_qty=20))
    rec = Recorder()
    pipeline.run(project, now=NOW, notifier=rec)
    a = sid_of(project, AAA)
    row = {r["security_id"]: r for r in report(project, "holdings")}[a]
    assert row["qty"] == 20 and row["value"] == pytest.approx(1000.0)  # 20 x 50
    assert row["cost"] == pytest.approx(1000.0)  # the split leaves cost unchanged
    assert report(project, "reconcile")["mismatches"] == []
    assert rec.sent == []  # the adjusted history is smooth: no phantom drawdown or mismatch


def test_selling_after_a_split_does_not_raise(project: Path) -> None:
    sell = f"{DAYS[30]},AAA,{AAA},SELL,15,50,0,0,0,groww,\n"
    split_project(project, SPLIT_BUY + sell, holdings_csv(aaa_qty=5))
    pipeline.run(project, now=NOW)
    assert steps(project)["ledger"] == "ok"
    assert report(project, "reconcile")["mismatches"] == []


def test_ledger_check_applies_the_same_split_as_the_evening_run(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Buy 10, 2:1 split, sell 15: valid. `pi ledger check` must not call it an oversell."""
    from typer.testing import CliRunner

    from pi.cli import app

    sell = f"{DAYS[30]},AAA,{AAA},SELL,15,50,0,0,0,groww,\n"
    split_project(project, SPLIT_BUY + sell, holdings_csv(aaa_qty=5))
    pipeline.run(project, now=NOW)  # writes the snapshot with the ISIN map and symbol history
    monkeypatch.setenv("PI_HOME", str(project))
    result = CliRunner().invoke(app, ["ledger", "check"])
    assert result.exit_code == 0, result.output
    assert "book: builds ok" in result.output


def test_prices_are_adjusted_as_of_the_newest_price_not_today(project: Path) -> None:
    build(project)
    ledger(project)
    ex = LAST + timedelta(days=3)  # a split goes ex after the last bhavcopy, before 'today'
    store_corp(project, corp_action("split", "AAA", ex, 2, 1))
    monday = datetime(2026, 11, 23, 19, tzinfo=IST)  # Monday's file is missing: paused run
    pipeline.run(project, now=monday + timedelta(days=3))
    a = sid_of(project, AAA)
    row = {r["security_id"]: r for r in report(project, "holdings")}[a]
    assert row["value"] == pytest.approx(6 * 120.0)


def test_unexplained_gap_excludes_drawdown_and_is_noted(project: Path) -> None:
    aaa, tri = drawdown_series()
    aaa[20:] = [x / 2 for x in aaa[20:]]  # a split nobody told us about, on day 20
    build(project, aaa=aaa, tri=tri, splits={"AAA": 20})
    ledger(project)
    rec = Recorder()
    pipeline.run(project, now=NOW, notifier=rec)
    assert query(project, "SELECT count(*) FROM alerts WHERE rule_id = 'DRAWDOWN'")[0][0] == 0
    assert "unadjusted corporate action" in steps(project)["analytics"]
    assert mine(rec) == ["🟡 PRICE_GAP"]  # the exclusion is not silent
    rec2 = Recorder()
    pipeline.run(project, now=NOW + timedelta(days=1), notifier=rec2)
    assert "🟡 PRICE_GAP" not in rec2.sent  # same set: edge-triggered, not re-sent


def test_a_known_dividend_explains_a_prev_close_gap(project: Path) -> None:
    build(project, splits={"AAA": 20})  # published prev_close differs on day 20 ...
    store_corp(project, corp_action("dividend", "AAA", DAYS[20], amount=5.0))  # ... by a dividend
    ledger(project)
    pipeline.run(project, now=NOW)
    assert "unadjusted corporate action" not in steps(project)["analytics"]


def mine(rec: Recorder) -> list[str]:
    return [m for m in rec.sent if "DATA_MISSING" not in m]  # later days have no bhavcopy


def test_mismatch_and_ledger_alerts_are_edge_triggered(project: Path) -> None:
    build(project)
    ledger(project, holdings=holdings_csv(aaa_qty=7))
    rec = Recorder()
    t = NOW
    for _ in range(
        3
    ):  # the same unchanged problem on every run evening (the 20h send cooldown has passed)
        pipeline.run(project, now=t, notifier=rec)
        t += timedelta(days=1)
    assert mine(rec) == ["🔴 HOLDINGS_MISMATCH"]
    ledger(project, holdings=holdings_csv())  # fixed: re-arms
    pipeline.run(project, now=t, notifier=rec)
    ledger(project, holdings=holdings_csv(aaa_qty=8))  # a different problem
    pipeline.run(project, now=t + timedelta(days=1), notifier=rec)
    assert mine(rec) == ["🔴 HOLDINGS_MISMATCH"] * 2
    bad = "trade_date,symbol\n2026-10-05,AAA\n"
    rec2 = Recorder()
    ledger(project, trades=bad)
    for k in range(2, 4):
        pipeline.run(project, now=t + timedelta(days=k), notifier=rec2)
    assert mine(rec2) == ["🔴 LEDGER_INVALID LEDGER"]
    ledger(project)  # fixed, then broken again
    pipeline.run(project, now=t + timedelta(days=4), notifier=rec2)
    ledger(project, trades=bad)
    pipeline.run(project, now=t + timedelta(days=5), notifier=rec2)
    assert mine(rec2) == ["🔴 LEDGER_INVALID LEDGER"] * 2


def test_tax_carries_losses_forward_across_years() -> None:
    from decimal import Decimal

    from pi.ledger.book import Buy, Sell
    from pi.ledger.book import build as build_book

    tax = load_all(ROOT / "config").tax

    def buy(d, c):
        return Buy(1, "g", d, 100, Decimal(1000), Decimal(0), c)

    def sell(d, p):
        return Sell(1, "g", d, 100, Decimal(p), Decimal(0))

    book = build_book(
        [
            buy(date(2024, 5, 1), date(2024, 5, 2)),
            buy(date(2024, 5, 2), date(2024, 5, 3)),
            sell(date(2024, 8, 1), 500),  # FY2024: short-term loss of 50,000
            sell(date(2025, 6, 10), 2250),  # FY2025: long-term gain of 125,000
        ],
        tax,
    )
    out = portfolio_run.tax_payload(book, tax, date(2025, 7, 1))
    assert out["fy"] == 2025 and out["realized_lt"] == pytest.approx(125000)
    assert out["brought_forward"]["short_loss"] == pytest.approx(50000)
    assert out["ltcg_used"] == pytest.approx(75000)  # 125k gain less the 50k carried loss
    assert out["carry_forward"] == {"short_loss": 0.0, "long_loss": 0.0}
    assert "carry_forward_note" not in out


def test_newest_holdings_file_is_chosen_by_as_of_not_name(project: Path) -> None:
    build(project)
    ledger(project)
    d = project / "data" / "ledger"
    (d / "holdings_a.csv").write_text(holdings_csv())
    stale = holdings_csv().replace(str(LAST), str(DAYS[20])).replace(",6,", ",10,")
    (d / "holdings_z.csv").write_text(stale)  # later name, older statement
    pipeline.run(project, now=NOW)
    rec = report(project, "reconcile")
    assert rec["file"] == "holdings_a.csv" and rec["mismatches"] == []


def test_rerun_does_not_leave_stale_analytics_rows(project: Path) -> None:
    build(project)
    ledger(project, holdings=holdings_csv())
    pipeline.run(project, now=NOW)
    shutil.rmtree(project / "data" / "ledger")
    pipeline.run(project, now=NOW + timedelta(hours=1))
    kinds = {r[0] for r in query(project, "SELECT kind FROM reports")}
    assert kinds == {"reconcile", "alert_precision"}  # holdings, risk, tax, ... are gone


def test_portfolio_log_rows_share_the_run_id(project: Path) -> None:
    build(project)
    ledger(project)
    pipeline.run(project, now=NOW)
    ids = {r[0] for r in query(project, "SELECT run_id FROM run_log")}
    assert len(ids) == 1
