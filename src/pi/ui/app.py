"""Streamlit dashboard (WP 2.6). Start it with `pi ui`; it serves on localhost only.

Reads only data/pi_read.duckdb, the snapshot the evening run exports (ADR-0017). Nothing
here can write. No page predicts direction; the model stays hidden until the gate (§14).
"""

from __future__ import annotations

import os
from pathlib import Path

import streamlit as st

from pi.ui import queries as q

ROOT = Path(os.environ.get("PI_HOME", Path.cwd())).resolve()
SNAPSHOT = ROOT / "data" / "pi_read.duckdb"
SEVERITY_ICON = {"red": "🔴", "yellow": "🟡"}

st.set_page_config(page_title="Portfolio intelligence", layout="wide")
st.title("Portfolio intelligence")

con = q.open_snapshot(SNAPSHOT)
if con is None:
    st.info("No data yet. Run `pi run` (or install the 19:00 schedule) to create the snapshot.")
    st.stop()


def report(kind: str) -> dict | None:
    """The kind's latest report; shows 'No data yet' and returns None when missing."""
    r = q.latest_report(con, kind)
    if r is None:
        st.info(f"No data yet: no {kind} report.")
    else:
        st.caption(f"as of {r['asof']}")
    return r


try:
    tab_names = [
        "Status",
        "Alerts",
        "Data issues",
        "Holdings & tax",
        "Risk & factors",
        "Weighting (advisory)",
        "Reconciliation",
        "Alert precision",
    ]
    status_tab, alerts_tab, data_tab, holdings_tab, risk_tab, weight_tab, recon_tab, prec_tab = (
        st.tabs(tab_names)
    )

    with status_tab:
        s = q.status(con)
        c1, c2, c3 = st.columns(3)
        c1.metric("Last run", s.last_run_status or "-", help=s.last_run_at or None)
        c2.metric("Complete through", s.complete_through or "-")
        c3.metric("Clean streak", f"{s.streak} / {q.STREAK_TARGET}")
        st.progress(min(s.streak / q.STREAK_TARGET, 1.0))
        if s.corrections_pending:
            st.warning(
                "NSE re-issued files for days already processed: "
                + ", ".join(s.corrections_pending)
                + ". Acknowledge with `pi run --date <day>`."
            )
        st.caption(f"Model gate: {s.gate_state}. No predictions are shown before the gate.")
        st.subheader("Recent runs")
        st.dataframe(q.recent_runs(con), hide_index=True, width="stretch")

    with alerts_tab:
        live = q.alerts(con, mode="live")
        st.subheader("Live alerts")
        if not live:
            st.write("None yet.")
        for a in live:
            icon = SEVERITY_ICON.get(a["severity"], "")
            sent = "sent" if a["delivered"] else f"not sent ({a['error']})"
            with st.expander(f"{icon} {a['rule']} {a['subject'] or ''} — {a['fired_at']} — {sent}"):
                st.json(a["details"])
        st.subheader("Shadow mode (recorded, not sent)")
        st.caption("How often each new 🟡 rule fired during its first 20 trading days.")
        st.dataframe(
            [{"rule": k, "times": v} for k, v in q.shadow_counts(con).items()],
            hide_index=True,
        )

    with data_tab:
        issues = q.refdata_issues(con)
        st.subheader("New ISINs waiting for a link or confirmation")
        if not issues:
            st.write("None.")
        else:
            st.dataframe(issues, hide_index=True, width="stretch")

    with holdings_tab:
        holdings = report("holdings")
        if holdings is not None:
            st.subheader("Holdings")
            st.dataframe(holdings["payload"], hide_index=True, width="stretch")
        tax = report("tax")
        if tax is not None:
            st.subheader("Tax summary")
            st.dataframe(
                [{"item": k, "value": str(v)} for k, v in tax["payload"].items()],
                hide_index=True,
            )

    with risk_tab:
        risk = report("risk")
        if risk is not None:
            p = risk["payload"]
            st.metric("Portfolio volatility (annualised)", f"{p.get('vol', 0):.1%}")
            st.subheader("Risk contributions")
            st.dataframe(
                [{"security": k, "contribution": v} for k, v in p.get("contribution", {}).items()],
                hide_index=True,
            )
            if p.get("concentration"):
                st.json(p["concentration"])
        factors = report("factors")
        if factors is not None:
            st.subheader("Factor exposures")
            st.dataframe(
                [
                    {
                        "factor": k,
                        "portfolio": v.get("portfolio"),
                        "benchmark": v.get("benchmark"),
                        "active": v.get("active"),
                        "coverage": v.get("coverage"),
                        "flag": "LOW COVERAGE" if v.get("flagged") else "",
                    }
                    for k, v in factors["payload"].items()
                ],
                hide_index=True,
            )

    with weight_tab:
        weighting = report("weighting")
        if weighting is not None:
            p = weighting["payload"]
            if "skipped" in p:
                st.info(f"Skipped: {p['skipped']}")
            else:
                st.write(f"Method: {p.get('method', '-')}")
                st.dataframe(
                    [
                        {
                            "security": r.get("sid"),
                            "current weight": r.get("current_w"),
                            "target weight": r.get("target_w"),
                            "difference (INR)": r.get("diff_inr"),
                            "actionable": bool(r.get("actionable")),
                            "exceeds cap": bool(r.get("exceeds_cap")),
                        }
                        for r in p.get("rows", [])
                    ],
                    hide_index=True,
                )
                if p.get("note"):
                    st.write(p["note"])
        st.caption("advisory only; cost, tax and guard checks apply before any action")

    with recon_tab:
        recon = report("reconcile")
        if recon is not None:
            rp = recon["payload"]
            mism = rp.get("mismatches", [])
            stmt = rp.get("as_of", "unknown date")
            if rp.get("file"):
                stmt = f"{stmt} ({rp['file']})"
            if mism:
                st.error(f"{len(mism)} mismatch(es) against the broker statement of {stmt}")
                st.dataframe(mism, hide_index=True, width="stretch")
            else:
                st.success(f"matches broker (statement of {stmt})")

    with prec_tab:
        precision = report("alert_precision")
        if precision is not None and not precision["payload"]:
            st.info("No data yet: no alert has resolved.")
        elif precision is not None:
            st.dataframe(precision["payload"], hide_index=True, width="stretch")
        st.caption("Precision has no base rate yet: read it as a count, not a hit rate.")
finally:
    con.close()
