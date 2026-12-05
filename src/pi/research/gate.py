"""WP C4: the go/no-go gate (architecture §14). Evaluated once, by you.

`check_criteria` is a pure function of the pre-registered spec and the metrics.
`run_gate_once` is the only code that reads the lockbox. It burns the seal *before* the
lockbox is touched, so a crash still counts as the one look, and a second call is refused.
Agents never run this (hook); only the human user does.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

import duckdb

from pi.config import GateSpec, load_one
from pi.research import harness
from pi.research.lockbox import lockbox_dir
from pi.store.clock import require_aware

LEAKAGE_REASON = "AUC at or above leakage alarm: investigate leakage"


@dataclass(frozen=True)
class Verdict:
    passed: bool
    state: Literal["PAPER", "FAILED"]
    reasons: tuple[str, ...]


PROVISIONAL = Verdict(False, "FAILED", ("evaluation started, no result",))


def _value(
    metrics: Mapping[str, float] | None, name: str, label: str, reasons: list[str]
) -> float | None:
    """The metric as a float, or None after recording why it can't be used."""
    raw = None if metrics is None else metrics.get(name)
    try:
        v = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        reasons.append(f"{label} metric '{name}' is missing")
        return None
    if not math.isfinite(v):
        reasons.append(f"{label} metric '{name}' is not finite ({v})")
        return None
    return v


def _check_reporting(spec: GateSpec, wf: Mapping[str, float], reasons: list[str]) -> None:
    """The CI settings must match the spec; DSR and PBO must be reported (not pass/fail)."""
    c = spec.criteria
    for name, want in (("ci_level", c.ci_level), ("block_months", c.block_months)):
        v = _value(wf, name, "walk-forward", reasons)
        if v is not None and not math.isclose(v, want, abs_tol=1e-9):
            reasons.append(f"walk-forward {name} {v:g} does not match the spec ({want:g})")
    for name, required in (
        ("deflated_sharpe", c.report_deflated_sharpe),
        ("pbo", c.report_pbo),
    ):
        if required:
            try:
                ok = math.isfinite(float(wf[name]))
            except (KeyError, TypeError, ValueError):
                ok = False
            if not ok:
                reasons.append(f"{name} not reported (the spec requires it)")


def check_criteria(
    spec: GateSpec, wf: Mapping[str, float], lockbox: Mapping[str, float] | None
) -> Verdict:
    """Check every criterion; all failures are listed. PAPER only if everything passes."""
    c, lb = spec.criteria, spec.lockbox
    reasons: list[str] = []

    def need_gt(
        metrics: Mapping[str, float] | None, name: str, bound: float, label: str
    ) -> float | None:
        v = _value(metrics, name, label, reasons)
        if v is not None and not v > bound:
            reasons.append(f"{label} {name} {v:g} is not above {bound:g}")
        return v

    need_gt(wf, "brier_skill_ci_lower", c.brier_skill_ci_lower_gt, "walk-forward")
    auc = need_gt(wf, "auc", c.auc_gt, "walk-forward")
    if c.auc_ci_lower_gt is not None:
        need_gt(wf, "auc_ci_lower", c.auc_ci_lower_gt, "walk-forward")
    if auc is not None and auc >= c.auc_leakage_alarm:
        reasons.append(LEAKAGE_REASON)
    need_gt(wf, "decile_spread_after_costs", c.decile_spread_after_costs_gt, "walk-forward")

    if lockbox is None:
        reasons.append("lockbox metrics are missing")
    else:
        need_gt(lockbox, "brier_skill", lb.lockbox_brier_skill_gt, "lockbox")
        need_gt(lockbox, "decile_spread", lb.lockbox_decile_spread_gt, "lockbox")

    _check_reporting(spec, wf, reasons)
    passed = not reasons
    return Verdict(passed, "PAPER" if passed else "FAILED", tuple(reasons))


def _clean(metrics: Mapping[str, float] | None) -> dict[str, float | None] | None:
    """JSON-safe metrics: non-finite or non-numeric values become null."""
    if metrics is None:
        return None
    out: dict[str, float | None] = {}
    for k, v in metrics.items():
        try:
            f = float(v)
        except (TypeError, ValueError):
            out[k] = None
        else:
            out[k] = f if math.isfinite(f) else None
    return out


def _num(metrics: Mapping[str, float] | None, name: str) -> float | None:
    try:
        v = float(metrics[name])  # type: ignore[index]
    except (KeyError, TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _record(
    con: duckdb.DuckDBPyConnection,
    spec_hash: str,
    seal_start: date,
    now: datetime,
    verdict: Verdict,
    wf: Mapping[str, float],
    lockbox_metrics: Mapping[str, float] | None,
    trial_id: str,
) -> None:
    n = con.execute("SELECT coalesce(max(seq), 0) + 1 FROM gate_verdicts").fetchone()[0]
    con.execute(
        "INSERT INTO gate_verdicts (seq, created_at, gate_spec_hash, seal_start, passed, state, "
        "reasons_json, wf_metrics_json, lockbox_metrics_json, trial_id, deflated_sharpe, pbo, "
        "trial_count) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            n, now, spec_hash, seal_start, verdict.passed, verdict.state,
            json.dumps(list(verdict.reasons)),
            json.dumps(_clean(wf), sort_keys=True),
            json.dumps(_clean(lockbox_metrics), sort_keys=True),
            trial_id, _num(wf, "deflated_sharpe"), _num(wf, "pbo"), harness.trial_count(con),
        ],
    )  # fmt: skip


def _load_wf(con: duckdb.DuckDBPyConnection, trial_id: str, spec_hash: str) -> dict[str, float]:
    """Walk-forward metrics from the trial's `finished` row; refuses anything else."""
    rows = con.execute(
        "SELECT kind, gate_spec_hash, detail_json FROM trials WHERE trial_id = ? ORDER BY seq",
        [trial_id],
    ).fetchall()
    if not rows:
        raise harness.ResearchNotReady(f"unknown trial {trial_id!r}")
    finished = [r for r in rows if r[0] == "finished"]
    if not finished:
        raise harness.ResearchNotReady(f"trial {trial_id!r} did not finish")
    if finished[-1][1] != spec_hash:
        raise harness.ResearchNotReady(f"trial {trial_id!r} ran under a different gate spec")
    return dict(json.loads(finished[-1][2])["metrics"])


def seal_dir(root: Path, seal_start: date) -> Path:
    """The current seal's own directory, data/lockbox/<start>/ (backfill.seal_lockbox)."""
    return lockbox_dir(root / "data") / seal_start.isoformat()


def lockbox_hash(path: Path) -> str:
    """Recompute a seal directory's hash exactly as backfill.seal_lockbox computed it:
    every file in <seal dir>/kite_daily/, so an added or removed file also changes it."""
    from pi.research import backfill  # lazy: backfill pulls in polars

    pairs = [
        (p.name, hashlib.sha256(p.read_bytes()).hexdigest())
        for p in sorted((path / backfill.SOURCE).iterdir())
        if p.is_file()
    ]
    return backfill.content_hash_of(pairs)


def run_gate_once(
    root: Path,
    trial_id: str,
    compute_lockbox_metrics: Callable[[Path], Mapping[str, float]],
    now: datetime,
) -> Verdict:
    """The one look at the lockbox. A second call raises `ResearchNotReady`.

    Walk-forward metrics come from the `finished` row of `trial_id` in the trial log.
    """
    now = require_aware(now)
    loaded = load_one("gate_spec", root / "config")
    spec: GateSpec = loaded.model
    con = harness.open_research_db(root)
    try:
        seal = harness.preflight(con, spec, loaded.version)  # raises before burning anything
        wf = _load_wf(con, trial_id, loaded.version)  # likewise
        g = harness.git_state(root)
        # One transaction: burn, log the look, and a provisional FAILED verdict, so a hard
        # crash later still leaves the look counted and a verdict on file.
        con.begin()
        try:
            con.execute("UPDATE lockbox_seal SET burned_at = ? WHERE burned_at IS NULL", [now])
            harness.append_trial(
                con,
                {
                    "trial_id": uuid4().hex,
                    "kind": "gate",
                    "created_at": now,
                    "config_hash": harness.canonical_hash({"gate": "run_gate_once"}),
                    "gate_spec_hash": loaded.version,
                    "feature_set_ver": "gate",
                    "data_start": seal.start,
                    "data_end": seal.start,
                    "git_sha": g.sha,
                    "git_dirty": g.dirty,
                    "diff_hash": g.diff_hash,
                    "detail_json": json.dumps({"wf_trial_id": trial_id}),
                },
            )
            _record(con, loaded.version, seal.start, now, PROVISIONAL, wf, None, trial_id)
            con.commit()
        except BaseException:
            con.rollback()
            raise

        def fail(reason: str) -> Verdict:
            v = Verdict(False, "FAILED", (reason,))
            _record(con, loaded.version, seal.start, now, v, wf, None, trial_id)
            return v

        path = seal_dir(root, seal.start)
        try:
            if lockbox_hash(path) != seal.content_hash:
                return fail("lockbox contents changed since sealing")
            lockbox_metrics = compute_lockbox_metrics(path)
        except BaseException as exc:  # KeyboardInterrupt included: the look is spent
            fail(f"lockbox evaluation crashed: {exc!r}")
            raise
        verdict = check_criteria(spec, wf, lockbox_metrics)
        _record(con, loaded.version, seal.start, now, verdict, wf, lockbox_metrics, trial_id)
        return verdict
    finally:
        con.close()
