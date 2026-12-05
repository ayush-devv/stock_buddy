"""WP W2b: the dashboard tabs that read the `reports` table."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import duckdb
import pytest
from streamlit.testing.v1 import AppTest

from pi.store import db
from pi.ui import queries as q
from tests import test_ui
from tests.test_ui import APP

project = test_ui.project  # reuse the fixture
ASOF = date(2026, 11, 20)
REPORTS_DDL = (
    "CREATE TABLE IF NOT EXISTS reports (asof_date DATE, kind VARCHAR, payload_json VARCHAR, "
    "created_at TIMESTAMPTZ, PRIMARY KEY (asof_date, kind))"
)
PAYLOADS = {
    "holdings": [
        {
            "security_id": 1,
            "symbol": "AAA",
            "qty": 10,
            "credited_qty": 10,
            "value": 1000.0,
            "weight": 0.5,
            "cost": 900.0,
            "unrealised": 100.0,
        },
    ],  # fmt: skip
    "risk": {
        "vol": 0.21,
        "contribution": {"AAA": 0.6},
        "shrinkage": 0.1,
        "concentration": {"hhi": 0.5},
    },
    "factors": {
        "momentum": {
            "portfolio": 0.3,
            "benchmark": 0.0,
            "active": 0.3,
            "coverage": 0.4,
            "flagged": True,
        },
    },  # fmt: skip
    "weighting": {
        "method": "inverse_vol",
        "rows": [
            {
                "sid": 1,
                "current_w": 0.5,
                "target_w": 0.4,
                "diff_inr": -500.0,
                "actionable": True,
                "exceeds_cap": False,
            }
        ],
        "note": "caps applied",
    },  # fmt: skip
    "tax": {
        "fy": "2026-27",
        "realized_st": 0,
        "realized_lt": 1000,
        "ltcg_used": 1000,
        "ltcg_limit": 125000,
        "est_tax": 0,
        "carry_forward": 0,
    },  # fmt: skip
    "reconcile": {"as_of": "2026-11-20", "mismatches": [{"security_id": 1, "diff": 2}]},
    "alert_precision": [{"rule": "DRAWDOWN", "fired": 3, "resolved": 2, "hits": 1}],
}


def _add_reports(snapshot: Path, payloads: dict) -> None:
    con = db.connect(snapshot)
    con.execute(REPORTS_DDL)
    for kind, payload in payloads.items():
        con.execute(
            "INSERT OR REPLACE INTO reports VALUES (?, ?, ?, now())",
            [ASOF, kind, json.dumps(payload)],
        )
    con.execute("CHECKPOINT")
    con.close()


def _app(project: Path, monkeypatch: pytest.MonkeyPatch) -> AppTest:
    monkeypatch.setenv("PI_HOME", str(project))
    at = AppTest.from_file(str(APP), default_timeout=60).run()
    assert not at.exception
    return at


def test_latest_report_tolerates_missing_table_and_kind(project: Path) -> None:
    snap = project / "data" / "pi_read.duckdb"
    con = q.open_snapshot(snap)
    assert q.latest_report(con, "risk") is None
    con.close()
    _add_reports(snap, {"risk": PAYLOADS["risk"]})
    con = q.open_snapshot(snap)
    assert q.latest_report(con, "holdings") is None
    got = q.latest_report(con, "risk")
    assert got == {"asof": ASOF, "payload": PAYLOADS["risk"]}
    with pytest.raises(duckdb.Error):
        con.execute("DELETE FROM reports")
    con.close()


def test_latest_report_picks_the_newest_day(project: Path) -> None:
    snap = project / "data" / "pi_read.duckdb"
    _add_reports(snap, {"tax": {"fy": "new"}})
    con = db.connect(snap)
    con.execute("INSERT INTO reports VALUES ('2026-11-01', 'tax', '{\"fy\": \"old\"}', now())")
    con.close()
    ro = q.open_snapshot(snap)
    assert q.latest_report(ro, "tax")["payload"] == {"fy": "new"}
    ro.close()


def test_tabs_show_no_data_yet_without_reports(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = _app(project, monkeypatch)
    assert len(at.tabs) == 8
    texts = [i.value for i in at.info]
    assert sum("No data yet" in t for t in texts) == 7  # holdings, tax, risk, factors, ...
    assert any("advisory only" in c.value for c in at.caption)
    assert any("no base rate" in c.value for c in at.caption)


def test_tabs_render_reports(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _add_reports(project / "data" / "pi_read.duckdb", PAYLOADS)
    at = _app(project, monkeypatch)
    assert not any("No data yet" in i.value for i in at.info)
    frames = {tuple(df.value.columns) for df in at.dataframe}
    flat = {c for cols in frames for c in cols}
    assert {"symbol", "contribution", "factor", "difference (INR)", "exceeds cap", "rule"} <= flat
    factor_df = next(df.value for df in at.dataframe if "factor" in df.value.columns)
    assert factor_df["flag"].tolist() == ["LOW COVERAGE"]
    assert [m.value for m in at.metric if "volatility" in m.label] == ["21.0%"]
    assert any("1 mismatch" in e.value for e in at.error)
    assert any("advisory only; cost, tax and guard checks apply" in c.value for c in at.caption)


def test_reconciliation_without_mismatches_and_skipped_weighting(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_reports(
        project / "data" / "pi_read.duckdb",
        {"reconcile": {"as_of": "2026-11-20", "mismatches": []},
         "weighting": {"skipped": "fewer than 5 holdings"}},
    )  # fmt: skip
    at = _app(project, monkeypatch)
    assert any("matches broker" in s.value for s in at.success)
    assert any("fewer than 5 holdings" in i.value for i in at.info)


def test_reconciliation_shows_the_statement_date_and_file(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_reports(
        project / "data" / "pi_read.duckdb",
        {"reconcile": {"as_of": "2026-11-14", "file": "holdings_nov.csv", "mismatches": []}},
    )
    at = _app(project, monkeypatch)
    assert any("2026-11-14 (holdings_nov.csv)" in s.value for s in at.success)
