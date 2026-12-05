"""WP C4: the go/no-go gate (architecture §14). Evaluated once, by you.

`check_criteria` is a pure function of the pre-registered spec and the metrics.
`run_gate_once` is the only code that reads the lockbox. It burns the seal *before* the
lockbox is touched, so a crash still counts as the one look, and a second call is refused.
Agents never run this (hook); only the human user does.
"""

from __future__ import annotations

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


def _record(
    con: duckdb.DuckDBPyConnection,
    spec_hash: str,
    seal_start: date,
    now: datetime,
    verdict: Verdict,
    wf: Mapping[str, float],
    lockbox_metrics: Mapping[str, float] | None,
) -> None:
    n = con.execute("SELECT coalesce(max(seq), 0) + 1 FROM gate_verdicts").fetchone()[0]
    con.execute(
        "INSERT INTO gate_verdicts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            n, now, spec_hash, seal_start, verdict.passed, verdict.state,
            json.dumps(list(verdict.reasons)),
            json.dumps(_clean(wf), sort_keys=True),
            json.dumps(_clean(lockbox_metrics), sort_keys=True),
        ],
    )  # fmt: skip


def run_gate_once(
    root: Path,
    wf: Mapping[str, float],
    compute_lockbox_metrics: Callable[[Path], Mapping[str, float]],
    now: datetime,
) -> Verdict:
    """The one look at the lockbox. A second call raises `ResearchNotReady`."""
    now = require_aware(now)
    loaded = load_one("gate_spec", root / "config")
    spec: GateSpec = loaded.model
    con = harness.open_research_db(root)
    try:
        seal = harness.preflight(con, spec, loaded.version)  # raises before burning anything
        # Burn first: the one look counts even if anything below crashes.
        con.execute("UPDATE lockbox_seal SET burned_at = ? WHERE burned_at IS NULL", [now])
        g = harness.git_state(root)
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
                "detail_json": json.dumps({"wf": _clean(wf)}, sort_keys=True),
            },
        )
        try:
            lockbox_metrics = compute_lockbox_metrics(lockbox_dir(root / "data"))
        except Exception as exc:
            verdict = Verdict(False, "FAILED", (f"lockbox evaluation crashed: {exc!r}",))
            _record(con, loaded.version, seal.start, now, verdict, wf, None)
            raise
        verdict = check_criteria(spec, wf, lockbox_metrics)
        _record(con, loaded.version, seal.start, now, verdict, wf, lockbox_metrics)
        return verdict
    finally:
        con.close()
