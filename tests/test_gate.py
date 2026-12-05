"""WP C4: the go/no-go gate. Works on a temporary copy of config/; never the real spec."""

from __future__ import annotations

import contextlib
import json
import shutil
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from pi.config import GateSpec, load_one
from pi.research import backfill, harness, lockbox
from pi.research.gate import (
    LEAKAGE_REASON,
    Verdict,
    check_criteria,
    lockbox_hash,
    run_gate_once,
    seal_dir,
)

ROOT = Path(__file__).resolve().parents[1]
SPEC_FILE = "gate_" + "spec.yaml"
T0 = datetime(2026, 2, 1, 12, tzinfo=UTC)
GOOD_WF = {
    "brier_skill_ci_lower": 0.01,
    "auc": 0.54,
    "auc_ci_lower": 0.52,
    "decile_spread_after_costs": 0.02,
    "ci_level": 0.95,
    "block_months": 4,
    "deflated_sharpe": 0.6,
    "pbo": 0.2,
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


FAKE_GIT = harness.GitState("abc123", dirty=True, diff_hash="d" * 64)


SEAL_START = date(2026, 1, 1)


def box_dir(project: Path) -> Path:
    """The per-seal layout backfill.seal_lockbox writes: data/lockbox/<start>/kite_daily/."""
    return seal_dir(project, SEAL_START) / backfill.SOURCE


def write_lockbox(project: Path) -> str:
    box = box_dir(project)
    box.mkdir(parents=True)
    (box / "2026-01-02__v001.parquet").write_bytes(b"sealed bytes")
    return lockbox_hash(seal_dir(project, SEAL_START))


def seal(project: Path, content_hash: str = "h" * 64) -> None:
    con = harness.open_research_db(project)
    lockbox.record_seal(con, SEAL_START, content_hash, T0 - timedelta(days=10))
    con.close()


def run_wf_trial(project: Path, metrics: dict | None = None, fail: bool = False) -> str:
    def evaluate() -> dict:
        if fail:
            raise RuntimeError("x")
        return dict(GOOD_WF if metrics is None else metrics)

    with contextlib.suppress(RuntimeError):
        harness.run_trial(
            project, {"m": 1}, "fs1", (date(2020, 1, 1), date(2025, 6, 30)), evaluate,
            now=lambda: T0 - timedelta(days=1), git=lambda root: FAKE_GIT,
        )  # fmt: skip
    con = harness.open_research_db(project)
    try:
        return con.execute("SELECT trial_id FROM trials ORDER BY seq DESC LIMIT 1").fetchone()[0]
    finally:
        con.close()


@pytest.fixture
def ready(project: Path) -> Path:
    register(project)
    seal(project, write_lockbox(project))
    return project


@pytest.fixture
def tid(ready: Path) -> str:
    return run_wf_trial(ready)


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
    wf = {**GOOD_WF, "brier_skill_ci_lower": -1, "auc": 0.4, "decile_spread_after_costs": -1}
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


def test_ci_settings_must_match_spec(spec: GateSpec) -> None:
    for key, bad in (("ci_level", 0.9), ("block_months", 3)):
        v = check_criteria(spec, {**GOOD_WF, key: bad}, GOOD_LB)
        assert not v.passed and "does not match the spec" in v.reasons[0]
    no_ci = {k: v for k, v in GOOD_WF.items() if k != "ci_level"}
    assert not check_criteria(spec, no_ci, GOOD_LB).passed


@pytest.mark.parametrize("key", ["deflated_sharpe", "pbo"])
def test_dsr_and_pbo_must_be_reported_not_passed(spec: GateSpec, key: str) -> None:
    absent = {k: v for k, v in GOOD_WF.items() if k != key}
    v = check_criteria(spec, absent, GOOD_LB)
    assert not v.passed and f"{key} not reported" in v.reasons[0]
    assert not check_criteria(spec, {**GOOD_WF, key: float("nan")}, GOOD_LB).passed
    assert check_criteria(spec, {**GOOD_WF, key: -5.0}, GOOD_LB).passed  # any value passes


# --------------------------------------------------------------------------- run_gate_once


def verdict_rows(project: Path) -> list[tuple]:
    con = harness.open_research_db(project)
    try:
        return con.execute(
            "SELECT state, passed, reasons_json, wf_metrics_json, lockbox_metrics_json, "
            "gate_spec_hash, trial_id, deflated_sharpe, pbo, trial_count "
            "FROM gate_verdicts ORDER BY seq"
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


def chain_ok(project: Path) -> bool:
    con = harness.open_research_db(project)
    try:
        return harness.verify_chain(con) == []
    finally:
        con.close()


def test_run_gate_once_passes_and_records(ready: Path, tid: str) -> None:
    seen: list[Path] = []

    def compute(path: Path) -> dict[str, float]:
        seen.append(path)
        assert burned(ready)  # already burned when the lockbox is read
        return GOOD_LB

    v = run_gate_once(ready, tid, compute, T0)
    assert v == Verdict(True, "PAPER", ())
    assert seen == [seal_dir(ready, SEAL_START)]  # the current seal's own directory
    rows = verdict_rows(ready)
    assert [r[0] for r in rows] == ["FAILED", "PAPER"]  # provisional, then final
    assert "no result" in rows[0][2]
    final = rows[1]
    assert final[1] is True and final[6] == tid
    assert json.loads(final[3]) == GOOD_WF and json.loads(final[4]) == GOOD_LB
    assert final[5] == load_one("gate_spec", ready / "config").version
    assert final[7] == 0.6 and final[8] == 0.2 and final[9] == 1
    con = harness.open_research_db(ready)
    try:
        kinds = [r[0] for r in con.execute("SELECT kind FROM trials ORDER BY seq").fetchall()]
    finally:
        con.close()
    assert kinds == ["started", "finished", "gate"] and chain_ok(ready)


def test_second_run_is_refused(ready: Path, tid: str) -> None:
    run_gate_once(ready, tid, lambda p: GOOD_LB, T0)
    calls: list[Path] = []

    def compute(path: Path) -> dict[str, float]:
        calls.append(path)
        return GOOD_LB

    with pytest.raises(harness.ResearchNotReady):
        run_gate_once(ready, tid, compute, T0 + timedelta(hours=1))
    assert calls == [] and len(verdict_rows(ready)) == 2


def test_failing_verdict_is_recorded(ready: Path, tid: str) -> None:
    v = run_gate_once(ready, tid, lambda p: {"brier_skill": -1, "decile_spread": 1}, T0)
    assert v.state == "FAILED"
    rows = verdict_rows(ready)
    assert rows[-1][:2] == ("FAILED", False) and "lockbox brier_skill" in rows[-1][2]


def test_nan_lockbox_metrics_record_as_null(ready: Path, tid: str) -> None:
    v = run_gate_once(ready, tid, lambda p: {"brier_skill": float("nan")}, T0)
    assert v.state == "FAILED"
    assert json.loads(verdict_rows(ready)[-1][4])["brier_skill"] is None


@pytest.mark.parametrize("exc", [ValueError("disk on fire"), KeyboardInterrupt()])
def test_crash_keeps_seal_burned_and_records_failed(ready: Path, tid: str, exc) -> None:
    def boom(path: Path) -> dict[str, float]:
        raise exc

    with pytest.raises(type(exc)):
        run_gate_once(ready, tid, boom, T0)
    assert burned(ready)
    rows = verdict_rows(ready)
    assert len(rows) == 2 and rows[-1][:2] == ("FAILED", False)
    assert "lockbox evaluation crashed" in rows[-1][2]
    with pytest.raises(harness.ResearchNotReady):
        run_gate_once(ready, tid, lambda p: GOOD_LB, T0 + timedelta(hours=1))
    assert chain_ok(ready)


def test_hard_crash_leaves_provisional_verdict(ready: Path, tid: str, monkeypatch) -> None:
    """If the process dies after the burn transaction, the look and a FAILED verdict persist."""

    def die(*a, **k):
        raise SystemExit  # skip nothing: simulate by blocking the final write path

    monkeypatch.setattr("pi.research.gate.lockbox_hash", die)
    monkeypatch.setattr("pi.research.gate._record", _record_first_only())
    with pytest.raises(SystemExit):
        run_gate_once(ready, tid, lambda p: GOOD_LB, T0)
    assert burned(ready)
    rows = verdict_rows(ready)
    assert len(rows) == 1 and "no result" in rows[0][2]


def _record_first_only():
    from pi.research import gate

    real, n = gate._record, [0]

    def rec(*a, **k):
        n[0] += 1
        if n[0] > 1:
            raise SystemExit  # the process "dies" before any later write
        return real(*a, **k)

    return rec


def test_gate_verifies_the_hash_seal_lockbox_wrote(tmp_path: Path) -> None:
    """End to end across C1 and C4: seal with the real seal_lockbox, then the gate's
    recomputed hash of the same per-seal directory must match the recorded seal."""
    import polars as pl

    from pi.store.clock import IST
    from pi.store.raw import RawStore

    shutil.copytree(ROOT / "config", tmp_path / "config")
    store = RawStore(tmp_path / "data" / "raw")
    for d in (date(2023, 6, 1), date(2025, 6, 2), date(2026, 6, 1)):
        frame = pl.DataFrame(
            {"trade_date": [d], "symbol": ["AAA"], "open": [10.0], "high": [11.0],
             "low": [9.0], "close": [10.5], "volume": [100]}
        )  # fmt: skip
        store.write(
            "kite_daily",
            d,
            frame,
            source_file_sha=d.isoformat(),
            ingested_at=datetime(2026, 6, 2, tzinfo=IST),
            known_at_synthetic=True,
        )
    (tmp_path / "data" / "backfill_report.json").write_text('{"symbols_failed": []}')
    sealed = backfill.seal_lockbox(tmp_path, T0)
    assert lockbox_hash(seal_dir(tmp_path, sealed.start)) == sealed.content_hash


def test_changed_lockbox_contents_fail_without_compute(ready: Path, tid: str) -> None:
    f = box_dir(ready) / "2026-01-02__v001.parquet"
    f.write_bytes(b"tampered")
    calls: list[Path] = []
    v = run_gate_once(ready, tid, lambda p: calls.append(p) or GOOD_LB, T0)
    assert v.state == "FAILED" and v.reasons == ("lockbox contents changed since sealing",)
    assert calls == [] and burned(ready)
    assert "changed since sealing" in verdict_rows(ready)[-1][2]


def test_unknown_or_unfinished_trial_is_refused_before_burning(ready: Path) -> None:
    with pytest.raises(harness.ResearchNotReady, match="unknown trial"):
        run_gate_once(ready, "nope", lambda p: GOOD_LB, T0)
    failed = run_wf_trial(ready, fail=True)
    with pytest.raises(harness.ResearchNotReady, match="did not finish"):
        run_gate_once(ready, failed, lambda p: GOOD_LB, T0)
    assert not burned(ready) and verdict_rows(ready) == []


def test_wf_metrics_come_from_the_trial(ready: Path) -> None:
    tid = run_wf_trial(ready, {**GOOD_WF, "auc": 0.4})
    v = run_gate_once(ready, tid, lambda p: GOOD_LB, T0)
    assert v.state == "FAILED" and "walk-forward auc" in v.reasons[0]


def test_unregistered_spec_raises_before_burning(project: Path) -> None:
    seal(project)
    with pytest.raises(harness.ResearchNotReady, match="not registered"):
        run_gate_once(project, "x", lambda p: GOOD_LB, T0)
    assert not burned(project) and verdict_rows(project) == []


def test_unsealed_lockbox_raises(project: Path) -> None:
    register(project)
    with pytest.raises(harness.ResearchNotReady, match="no unused lockbox"):
        run_gate_once(project, "x", lambda p: GOOD_LB, T0)
