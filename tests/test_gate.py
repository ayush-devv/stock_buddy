"""WP C4: the go/no-go gate. Works on a temporary copy of config/; never the real spec."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from pi.config import GateSpec, load_one
from pi.research import harness, lockbox
from pi.research.gate import LEAKAGE_REASON, Verdict, check_criteria, run_gate_once

ROOT = Path(__file__).resolve().parents[1]
SPEC_FILE = "gate_" + "spec.yaml"
T0 = datetime(2026, 2, 1, 12, tzinfo=UTC)
GOOD_WF = {
    "brier_skill_ci_lower": 0.01,
    "auc": 0.54,
    "auc_ci_lower": 0.52,
    "decile_spread_after_costs": 0.02,
}
GOOD_LB = {"brier_skill": 0.01, "decile_spread": 0.01}


@pytest.fixture
def project(tmp_path: Path) -> Path:
    shutil.copytree(ROOT / "config", tmp_path / "config")
    return tmp_path


def register(project: Path) -> None:
    path = project / "config" / SPEC_FILE
    path.write_text(
        path.read_text().replace("registered_at: null", "registered_at: 2026-01-15T10:00:00+05:30")
    )


def seal(project: Path) -> None:
    con = harness.open_research_db(project)
    lockbox.record_seal(con, date(2026, 1, 1), "h" * 64, T0 - timedelta(days=10))
    con.close()


@pytest.fixture
def ready(project: Path) -> Path:
    register(project)
    seal(project)
    return project


@pytest.fixture
def spec() -> GateSpec:
    return load_one("gate_spec", ROOT / "config").model


def with_ci(spec: GateSpec, level: float = 0.51) -> GateSpec:
    crit = spec.criteria.model_copy(update={"auc_ci_lower_gt": level})
    return spec.model_copy(update={"criteria": crit})


# --------------------------------------------------------------------------- check_criteria


def test_all_pass(spec: GateSpec) -> None:
    v = check_criteria(spec, GOOD_WF, GOOD_LB)
    assert v == Verdict(True, "PAPER", ())


@pytest.mark.parametrize(
    ("which", "key", "value", "text"),
    [
        ("wf", "brier_skill_ci_lower", 0.0, "brier_skill_ci_lower"),
        ("wf", "brier_skill_ci_lower", -0.1, "brier_skill_ci_lower"),
        ("wf", "auc", 0.5, "walk-forward auc"),
        ("wf", "auc", 0.49, "walk-forward auc"),
        ("wf", "decile_spread_after_costs", 0.0, "decile_spread_after_costs"),
        ("lb", "brier_skill", 0.0, "lockbox brier_skill"),
        ("lb", "decile_spread", -0.01, "lockbox decile_spread"),
    ],
)
def test_each_criterion_fails_alone(spec: GateSpec, which, key, value, text) -> None:
    wf, lb = dict(GOOD_WF), dict(GOOD_LB)
    (wf if which == "wf" else lb)[key] = value
    v = check_criteria(spec, wf, lb)
    assert not v.passed and v.state == "FAILED"
    assert len(v.reasons) == 1 and text in v.reasons[0]


def test_all_failing_reasons_are_listed(spec: GateSpec) -> None:
    wf = {"brier_skill_ci_lower": -1, "auc": 0.4, "decile_spread_after_costs": -1}
    v = check_criteria(spec, wf, {"brier_skill": -1, "decile_spread": -1})
    assert v.state == "FAILED" and len(v.reasons) == 5


def test_leakage_alarm(spec: GateSpec) -> None:
    for auc in (0.57, 0.8):
        v = check_criteria(spec, {**GOOD_WF, "auc": auc}, GOOD_LB)
        assert v.state == "FAILED" and v.reasons == (LEAKAGE_REASON,)
    assert check_criteria(spec, {**GOOD_WF, "auc": 0.569}, GOOD_LB).passed


def test_auc_ci_lower_only_when_set(spec: GateSpec) -> None:
    assert spec.criteria.auc_ci_lower_gt is None
    no_ci = {k: v for k, v in GOOD_WF.items() if k != "auc_ci_lower"}
    assert check_criteria(spec, no_ci, GOOD_LB).passed  # unset: metric not needed
    strict = with_ci(spec)
    assert check_criteria(strict, GOOD_WF, GOOD_LB).passed
    low = check_criteria(strict, {**GOOD_WF, "auc_ci_lower": 0.50}, GOOD_LB)
    assert not low.passed and "auc_ci_lower" in low.reasons[0]
    missing = check_criteria(strict, no_ci, GOOD_LB)
    assert not missing.passed and "missing" in missing.reasons[0]


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf")])
def test_missing_or_nan_metric_fails(spec: GateSpec, bad) -> None:
    for which in ("wf", "lb"):
        wf, lb = dict(GOOD_WF), dict(GOOD_LB)
        target, key = (wf, "auc") if which == "wf" else (lb, "brier_skill")
        target[key] = bad
        v = check_criteria(spec, wf, lb)
        assert v.state == "FAILED" and key in v.reasons[0]
    absent = {k: v for k, v in GOOD_WF.items() if k != "auc"}
    assert "auc" in check_criteria(spec, absent, GOOD_LB).reasons[0]


def test_missing_lockbox_fails(spec: GateSpec) -> None:
    v = check_criteria(spec, GOOD_WF, None)
    assert v.state == "FAILED" and "lockbox metrics are missing" in v.reasons
    assert not check_criteria(spec, GOOD_WF, {}).passed


# --------------------------------------------------------------------------- run_gate_once


def verdict_rows(project: Path) -> list[tuple]:
    con = harness.open_research_db(project)
    try:
        return con.execute(
            "SELECT state, passed, reasons_json, wf_metrics_json, lockbox_metrics_json, "
            "gate_spec_hash FROM gate_verdicts ORDER BY seq"
        ).fetchall()
    finally:
        con.close()


def burned(project: Path) -> bool:
    con = harness.open_research_db(project)
    try:
        s = lockbox.current_seal(con)
        assert s is not None
        return s.burned
    finally:
        con.close()


def test_run_gate_once_passes_and_records(ready: Path) -> None:
    seen: list[Path] = []

    def compute(path: Path) -> dict[str, float]:
        seen.append(path)
        assert burned(ready)  # already burned when the lockbox is read
        return GOOD_LB

    v = run_gate_once(ready, GOOD_WF, compute, T0)
    assert v == Verdict(True, "PAPER", ())
    assert seen == [ready / "data" / "lockbox"]
    rows = verdict_rows(ready)
    assert len(rows) == 1 and rows[0][:2] == ("PAPER", True)
    assert json.loads(rows[0][3]) == GOOD_WF and json.loads(rows[0][4]) == GOOD_LB
    assert rows[0][5] == load_one("gate_spec", ready / "config").version
    con = harness.open_research_db(ready)
    try:
        assert con.execute("SELECT kind FROM trials").fetchall() == [("gate",)]
        assert harness.verify_chain(con) == []
    finally:
        con.close()


def test_second_run_is_refused(ready: Path) -> None:
    run_gate_once(ready, GOOD_WF, lambda p: GOOD_LB, T0)
    calls: list[Path] = []

    def compute(path: Path) -> dict[str, float]:
        calls.append(path)
        return GOOD_LB

    with pytest.raises(harness.ResearchNotReady):
        run_gate_once(ready, GOOD_WF, compute, T0 + timedelta(hours=1))
    assert calls == [] and len(verdict_rows(ready)) == 1


def test_failing_verdict_is_recorded(ready: Path) -> None:
    v = run_gate_once(ready, GOOD_WF, lambda p: {"brier_skill": -1, "decile_spread": 1}, T0)
    assert v.state == "FAILED"
    rows = verdict_rows(ready)
    assert rows[0][:2] == ("FAILED", False) and "lockbox brier_skill" in rows[0][2]


def test_nan_lockbox_metrics_record_as_null(ready: Path) -> None:
    v = run_gate_once(ready, GOOD_WF, lambda p: {"brier_skill": float("nan")}, T0)
    assert v.state == "FAILED"
    assert json.loads(verdict_rows(ready)[0][4])["brier_skill"] is None


def test_crash_keeps_seal_burned_and_records_failed(ready: Path) -> None:
    def boom(path: Path) -> dict[str, float]:
        raise ValueError("disk on fire")

    with pytest.raises(ValueError, match="disk on fire"):
        run_gate_once(ready, GOOD_WF, boom, T0)
    assert burned(ready)
    rows = verdict_rows(ready)
    assert len(rows) == 1 and rows[0][:2] == ("FAILED", False)
    assert "lockbox evaluation crashed" in rows[0][2] and "disk on fire" in rows[0][2]
    with pytest.raises(harness.ResearchNotReady):
        run_gate_once(ready, GOOD_WF, lambda p: GOOD_LB, T0 + timedelta(hours=1))
    con = harness.open_research_db(ready)
    try:
        assert harness.verify_chain(con) == []
    finally:
        con.close()


def test_unregistered_spec_raises_before_burning(project: Path) -> None:
    seal(project)
    with pytest.raises(harness.ResearchNotReady, match="not registered"):
        run_gate_once(project, GOOD_WF, lambda p: GOOD_LB, T0)
    assert not burned(project) and verdict_rows(project) == []


def test_unsealed_lockbox_raises(project: Path) -> None:
    register(project)
    with pytest.raises(harness.ResearchNotReady, match="no unused lockbox"):
        run_gate_once(project, GOOD_WF, lambda p: GOOD_LB, T0)
