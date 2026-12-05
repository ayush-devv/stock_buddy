"""Command-line entry point (WP 0.4, 1.4, 1.5).

pi status | pi run [--date D] | pi ui | pi notify-test
pi secret status|set|delete NAME | pi schedule show|install|uninstall
pi backfill --symbols F --from D --to D | pi seal-lockbox [--force]
pi gate (user only) | pi ledger check
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Annotated

import typer

from pi import pipeline
from pi.alerts.telegram import AlertMessage, TelegramNotifier
from pi.config import CONFIG_FILES, ConfigError, load_one, project_root
from pi.ops import heartbeat, launchd, secrets
from pi.store import db
from pi.store.clock import IST

app = typer.Typer(no_args_is_help=True, add_completion=False)
secret_app = typer.Typer(no_args_is_help=True, help="Secrets in the macOS Keychain.")
schedule_app = typer.Typer(no_args_is_help=True, help="The 19:00 launchd LaunchAgent.")
gate_app = typer.Typer(no_args_is_help=True, help="The one-shot model gate (user only).")
ledger_app = typer.Typer(no_args_is_help=True, help="Ledger CSV files.")
app.add_typer(gate_app, name="gate")
app.add_typer(ledger_app, name="ledger")
app.add_typer(secret_app, name="secret")
app.add_typer(schedule_app, name="schedule")


def _notifier() -> TelegramNotifier | None:
    """Telegram notifier from the Keychain, or None if not set up (alerts are then
    recorded as undelivered, never lost)."""
    try:
        token, chat_id = secrets.get("telegram_bot_token"), secrets.get("telegram_chat_id")
    except secrets.SecretError as exc:
        typer.echo(f"warning: {exc}", err=True)
        return None
    if not token or not chat_id:
        return None
    return TelegramNotifier(token, chat_id)


@app.command()
def status() -> None:
    """Show config versions and run state (read from the snapshot, never the live DB)."""
    root = project_root()
    paths = pipeline.Paths(root)
    typer.echo(f"project root: {root}")

    failed = False
    typer.echo("config:")
    for name in CONFIG_FILES:
        try:
            loaded = load_one(name, paths.config_dir)
        except ConfigError as exc:
            failed = True
            typer.echo(f"  {name:<11} INVALID  {exc}")
            continue
        typer.echo(f"  {name:<11} {loaded.version}")
        if name == "gate_spec" and not loaded.model.is_registered:
            typer.echo("              draft: not registered yet (freeze before Phase 3)")
        if name == "costs" and not all(s.verified for s in loaded.model.schedules):
            typer.echo("              unverified charges (confirm in WP 1.9)")
        if name == "calendar" and not loaded.model.holidays:
            typer.echo("              no holidays listed: add NSE's holiday circular dates")

    if not paths.snapshot_path.exists():
        typer.echo("runs:       none yet (`pi run` creates the database)")
        typer.echo("gate_state: NOT_EVALUATED")
        raise typer.Exit(code=1 if failed else 0)

    con = db.connect(paths.snapshot_path, read_only=True)
    try:
        state = dict(con.execute("SELECT key, value FROM system_state").fetchall())
        recent = con.execute(
            "SELECT trade_date, status, detail FROM run_log WHERE status NOT LIKE 'portfolio:%' "
            "ORDER BY finished_at DESC, trade_date DESC NULLS LAST LIMIT 5"
        ).fetchall()
        steps = con.execute(
            "SELECT status, detail FROM run_log WHERE run_id = (SELECT run_id FROM run_log "
            "WHERE status LIKE 'portfolio:%' ORDER BY finished_at DESC LIMIT 1) "
            "AND status LIKE 'portfolio:%'"
        ).fetchall()
        row = con.execute("SELECT count(*) FROM refdata_issues WHERE resolved_at IS NULL")
        issues = row.fetchone()[0]
    finally:
        con.close()

    last_status, last_at = state.get("last_run_status", "-"), state.get("last_run_at", "-")
    typer.echo(f"last run:   {last_status} at {last_at}")
    typer.echo(f"complete through: {state.get(pipeline.LAST_COMPLETE, '-')}")
    streak = state.get("clean_streak", "0")
    typer.echo(f"clean streak: {streak} / {pipeline.STREAK_TARGET} trading days")
    corrections = json.loads(state.get("corrections_pending") or "[]")
    if corrections:
        typer.echo(
            "corrections arrived after completion (acknowledge with `pi run --date`; "
            "security-ID history for that day is not re-applied yet): " + ", ".join(corrections)
        )
    if issues:
        typer.echo(f"refdata issues open: {issues} (new ISINs needing a link or confirmation)")
    if steps:
        order = ["ledger", "reconcile", "prices", "analytics", "alerts", "scoring"]
        named = sorted(
            ((st.removeprefix("portfolio:"), d or "") for st, d in steps),
            key=lambda x: order.index(x[0]) if x[0] in order else len(order),
        )
        parts = [f"{n} {d.replace(':', ': ', 1)}" for n, d in named]
        typer.echo("portfolio: " + ", ".join(parts))
    typer.echo("recent:")
    for trade_date, st, detail in recent:
        label = trade_date.isoformat() if trade_date else "-"
        typer.echo(f"  {label:<10} {st}")
        if st == "paused_missing" and detail:
            typer.echo(f"             {json.loads(detail)}")
    typer.echo("gate_state: NOT_EVALUATED")
    if failed:
        raise typer.Exit(code=1)


@app.command()
def run(
    trade_date: str = typer.Option(
        None, "--date", help="Re-process one trade date (YYYY-MM-DD) instead of all pending."
    ),
) -> None:
    """Process every pending trade date. Exit 0 ok, 1 failed, 3 paused on missing data."""
    force = None
    if trade_date is not None:
        try:
            force = date.fromisoformat(trade_date)
        except ValueError as exc:
            raise typer.BadParameter("expected YYYY-MM-DD", param_hint="--date") from exc
    try:
        result = pipeline.run(project_root(), force_date=force, notifier=_notifier())
    except pipeline.RunLocked as exc:
        typer.echo(f"pi run: {exc}", err=True)
        raise typer.Exit(code=pipeline.EXIT_FAILED) from exc
    except ConfigError as exc:
        typer.echo(f"pi run: invalid config: {exc}", err=True)
        raise typer.Exit(code=pipeline.EXIT_FAILED) from exc

    for r in result.ingested:
        typer.echo(f"inbox: {r.name} -> {r.status} ({r.fmt}, {r.trade_date})")
    for q in result.quarantined:
        typer.echo(f"inbox: QUARANTINED {q}", err=True)
    if result.quarantined:
        typer.echo("  see data/quarantine/ (each file has a .reason.txt)", err=True)
    processed = ", ".join(d.isoformat() for d in result.processed) or "none"
    typer.echo(f"status: {result.status}; processed: {processed}")
    typer.echo(f"clean streak: {result.streak} / {pipeline.STREAK_TARGET}")
    if result.message:
        typer.echo(result.message, err=result.exit_code != 0)
    if result.missing:
        typer.echo("missing: " + ", ".join(d.isoformat() for d in result.missing), err=True)
    if result.alert:
        typer.echo(f"alert: {result.alert}", err=True)
    if result.exit_code == pipeline.EXIT_OK and force is None:
        # Only a clean scheduled-style run tells the monitor "alive".
        try:
            url = secrets.get("heartbeat_url")
        except secrets.SecretError as exc:
            url = None
            typer.echo(f"warning: {exc}", err=True)
        typer.echo(f"heartbeat: {heartbeat.ping(url).detail}")
    raise typer.Exit(code=result.exit_code)


def ui_command(port: int = 8501) -> list[str]:
    """argv for the dashboard: localhost only, no usage statistics sent to Streamlit."""
    spec = importlib.util.find_spec("pi.ui.app")  # locate, don't import: importing runs it
    if spec is None or spec.origin is None:
        raise RuntimeError("pi.ui.app not found")
    return [
        sys.executable, "-m", "streamlit", "run", spec.origin,
        "--server.address", "127.0.0.1",
        "--server.port", str(port),
        "--server.headless", "true",
        "--browser.gatherUsageStats", "false",
    ]  # fmt: skip


@app.command()
def ui(port: int = typer.Option(8501, help="Local port.")) -> None:
    """Open the dashboard at http://127.0.0.1:8501 (reads the snapshot only)."""
    env = {**os.environ, "PI_HOME": str(project_root())}
    typer.echo(f"dashboard: http://127.0.0.1:{port}  (Ctrl+C to stop)")
    raise typer.Exit(code=subprocess.call(ui_command(port), env=env))


@app.command("notify-test")
def notify_test() -> None:
    """Send a 🟡 TEST message to your Telegram chat."""
    notifier = _notifier()
    if notifier is None:
        typer.echo("telegram not configured: pi secret set telegram_bot_token / telegram_chat_id")
        raise typer.Exit(code=1)
    try:
        notifier.send(AlertMessage("yellow", "TEST"))
    except RuntimeError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    typer.echo("sent: 🟡 TEST")


# --------------------------------------------------------------------------- research


def _now() -> datetime:
    return datetime.now(IST)


def _parse_date(value: str, hint: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise typer.BadParameter("expected YYYY-MM-DD", param_hint=hint) from exc


def read_symbols(path: Path) -> list[str]:
    """One symbol per line; blank lines and `#` comments (whole-line or trailing) ignored."""
    seen: dict[str, None] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        sym = line.split("#", 1)[0].strip().upper()
        if sym:
            seen[sym] = None
    return list(seen)


@app.command()
def backfill(
    symbols: Annotated[Path, typer.Option("--symbols", help="One symbol per line.")],
    start: Annotated[str, typer.Option("--from", help="First day, YYYY-MM-DD.")],
    end: Annotated[str, typer.Option("--to", help="Last day, YYYY-MM-DD.")],
) -> None:
    """Download daily history from Kite Connect (never seals the lockbox)."""
    from pi.research import backfill as bf  # noqa: PLC0415  (pulls in polars)

    lo, hi = _parse_date(start, "--from"), _parse_date(end, "--to")
    if lo > hi:
        raise typer.BadParameter("--from is after --to", param_hint="--from")
    if not symbols.is_file():
        raise typer.BadParameter(f"{symbols} not found", param_hint="--symbols")
    names = read_symbols(symbols)
    if not names:
        raise typer.BadParameter("no symbols in the file", param_hint="--symbols")
    try:
        key, token = secrets.get("kite_api_key"), secrets.get("kite_access_token")
    except secrets.SecretError as exc:
        typer.echo(f"pi backfill: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if not key or not token:
        typer.echo(
            "pi backfill: Kite credentials missing: pi secret set kite_api_key / "
            "kite_access_token (the token expires daily)",
            err=True,
        )
        raise typer.Exit(code=1)
    try:
        client = bf.make_client(key, token)
        report = bf.run_backfill(project_root(), client, names, lo, hi, _now())
    except bf.BackfillAborted as exc:
        typer.echo(f"pi backfill: aborted: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    except RuntimeError as exc:
        typer.echo(f"pi backfill: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"ok:      {len(report.symbols_ok)}")
    typer.echo(f"failed:  {len(report.symbols_failed)} {', '.join(report.symbols_failed)}".rstrip())
    typer.echo(
        f"unknown: {len(report.symbols_unknown)} {', '.join(report.symbols_unknown)}".rstrip()
    )
    typer.echo(f"rows:    {report.rows_written} ({report.bad_candles} bad candles skipped)")
    typer.echo(f"survivorship: {report.survivorship_note}")
    typer.echo("next: review this report, then run `pi seal-lockbox`")


@app.command("seal-lockbox")
def seal_lockbox_cmd(
    force: bool = typer.Option(False, "--force", help="Seal despite failures in the backfill."),
) -> None:
    """Seal the most recent years of backfilled data as the lockbox (one time)."""
    from pi.research import backfill as bf  # noqa: PLC0415

    typer.echo(
        "warning: sealing is one-time and a seal can't be replaced. After it, research begins "
        "and the lockbox stays untouched until the gate."
    )
    if not typer.confirm("Seal the lockbox now?", default=False):
        typer.echo("aborted; nothing was sealed")
        raise typer.Exit(code=1)
    try:
        seal = bf.seal_lockbox(project_root(), _now(), force=force)
    except (RuntimeError, ConfigError) as exc:
        typer.echo(f"pi seal-lockbox: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"sealed from {seal.start}")
    typer.echo(f"hash: {seal.content_hash}")


NOT_WIRED = "lockbox metric computation is wired in a later work package"
# run_gate_once burns the seal BEFORE it computes. Until real lockbox metrics exist, any run
# could only waste the one look, so the command refuses unconditionally. There is no
# override flag on purpose. Flip this only together with a real compute_lockbox_metrics.
COMPUTE_WIRED = False


def compute_lockbox_metrics(path: Path) -> dict[str, float]:
    raise NotImplementedError(NOT_WIRED)


@gate_app.command("evaluate")
def gate_evaluate(
    trial: str = typer.Option(..., "--trial", help="Trial id of the finished walk-forward run."),
) -> None:
    """Look at the lockbox exactly once and record the verdict. For the user only."""
    from pi.research import gate  # noqa: PLC0415
    from pi.research.harness import ResearchNotReady  # noqa: PLC0415

    if not COMPUTE_WIRED:
        typer.echo(f"pi gate: refused: {NOT_WIRED}. Nothing was burned.", err=True)
        raise typer.Exit(code=1)
    typer.echo("This reads the lockbox ONCE. It burns the lockbox forever, whatever the result.")
    if not typer.confirm("Burn the lockbox now?", default=False):
        typer.echo("aborted; nothing was burned")
        raise typer.Exit(code=1)
    try:
        verdict = gate.run_gate_once(project_root(), trial, compute_lockbox_metrics, _now())
    except NotImplementedError as exc:
        typer.echo(f"pi gate: {exc} (the look is spent)", err=True)
        raise typer.Exit(code=1) from exc
    except (ResearchNotReady, ConfigError) as exc:
        typer.echo(f"pi gate: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"verdict: {verdict.state}")
    for reason in verdict.reasons:
        typer.echo(f"  - {reason}")


# --------------------------------------------------------------------------- ledger

_ISIN = re.compile(r"[A-Z]{2}[A-Z0-9]{9}[0-9]")


def _isin_lookup(root: Path):
    """(lookup, note, con): the snapshot's isin_map (read-only), else format-only ids and
    con None. The caller closes con."""
    snap = root / "data" / "pi_read.duckdb"
    if snap.exists():
        from pi.refdata import securities  # noqa: PLC0415

        con = db.connect(snap, read_only=True)
        try:
            con.execute("SELECT 1 FROM isin_map LIMIT 1")
        except Exception:
            con.close()
        else:
            return (lambda isin: securities.security_for_isin(con, isin)), None, con
    ids: dict[str, int] = {}

    def fallback(isin: str) -> int | None:
        if not _ISIN.fullmatch(isin):
            return None
        return ids.setdefault(isin, len(ids) + 1)

    note = (
        "note: no ISIN map yet (run `pi run` once): ISINs checked for format only, "
        "and splits/bonuses are not applied to the book"
    )
    return fallback, note, None


@ledger_app.command("check")
def ledger_check() -> None:
    """Validate data/ledger/*.csv the way the evening run reads it, then build the book."""
    from pi.config import load_all  # noqa: PLC0415
    from pi.ledger import book as ledger_book  # noqa: PLC0415
    from pi.ledger import importer  # noqa: PLC0415
    from pi.ledger.tax import TaxScopeError  # noqa: PLC0415

    root = project_root()
    try:
        cfg = load_all(root / "config")
    except ConfigError as exc:
        typer.echo(f"pi ledger check: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    holidays = cfg.calendar.holiday_dates
    files = sorted((root / "data" / "ledger").glob("*.csv"))
    if not files:
        typer.echo("no ledger files in data/ledger/")
        return
    lookup, note, con = _isin_lookup(root)
    if note:
        typer.echo(note)
    bad = False
    entries: list = []
    actions = None
    try:
        for f in files:
            try:
                if f.name.startswith("trades"):
                    got = importer.load_trades(f, lookup, holidays)
                    entries += got
                elif f.name.startswith("holdings"):
                    got = importer.load_holdings(f, lookup)
                elif f.name.startswith("opening"):
                    got = importer.load_opening(f, lookup)
                    entries += got
                else:
                    msg = "name must start with trades, holdings or opening"
                    raise importer.TradeImportError(msg)
            except (importer.TradeImportError, OSError, UnicodeDecodeError) as exc:
                bad = True
                typer.echo(f"  {f.name}: ERROR {exc}")
                continue
            typer.echo(f"  {f.name}: {len(got)} rows ok")
        if con is not None and not bad and entries:
            # Same split/bonus derivation as the evening run, so both build the same book.
            from pi.portfolio_run import corporate_actions  # noqa: PLC0415
            from pi.store.clock import utc_now  # noqa: PLC0415
            from pi.store.raw import RawStore  # noqa: PLC0415

            actions = corporate_actions(con, RawStore(root / "data" / "raw"), utc_now())
    finally:
        if con is not None:
            con.close()
    if not bad and entries:
        from pi.portfolio_run import book_actions  # noqa: PLC0415

        entries += book_actions(actions, entries, datetime.now(IST).date())
        try:
            ledger_book.build(entries, cfg.tax)
        except (ledger_book.LedgerError, TaxScopeError) as exc:
            bad = True
            typer.echo(f"  book: ERROR {exc}")
        else:
            typer.echo("  book: builds ok (opening + trades)")
    if bad:
        raise typer.Exit(code=1)


# --------------------------------------------------------------------------- secrets


@secret_app.command("status")
def secret_status() -> None:
    """Which secrets are set (values are never shown)."""
    for name, is_set in secrets.status().items():
        typer.echo(f"  {name:<20} {'set' if is_set else 'missing'}   {secrets.KNOWN[name]}")


@secret_app.command("set")
def secret_set(name: str) -> None:
    """Store a secret in the Keychain. The value is typed at a hidden prompt."""
    if name not in secrets.KNOWN:
        raise typer.BadParameter(f"known: {', '.join(secrets.KNOWN)}", param_hint="NAME")
    value = typer.prompt(secrets.KNOWN[name], hide_input=True)
    if name == "heartbeat_url":
        try:
            value = heartbeat.validate_url(value)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
    secrets.put(name, value)
    typer.echo(f"{name} stored in the Keychain")


@secret_app.command("delete")
def secret_delete(name: str) -> None:
    """Remove a secret from the Keychain."""
    secrets.delete(name)
    typer.echo(f"{name} removed")


# --------------------------------------------------------------------------- schedule


@schedule_app.command("show")
def schedule_show() -> None:
    """Print the LaunchAgent plist that `install` would write."""
    typer.echo(launchd.render(project_root()).decode())
    typer.echo(f"# would be written to {launchd.plist_path()}")


@schedule_app.command("install")
def schedule_install() -> None:
    """Install and load the 19:00 LaunchAgent (writes to ~/Library/LaunchAgents)."""
    tz = launchd.local_tz_name()
    if tz != "IST":
        typer.echo(f"warning: this Mac's time zone is {tz}; 19:00 is local time, not IST")
    try:
        path = launchd.install(project_root())
    except (FileNotFoundError, RuntimeError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"installed {path}; runs daily at 19:00, on wake if missed, and at login")


@schedule_app.command("uninstall")
def schedule_uninstall() -> None:
    """Unload and remove the LaunchAgent."""
    removed = launchd.uninstall()
    typer.echo("removed" if removed else "was not installed")


if __name__ == "__main__":  # pragma: no cover
    app()
