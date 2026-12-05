"""WP W2b: backfill, seal-lockbox, gate and ledger CLI commands (no network, no real lockbox)."""

from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pi import cli
from pi.cli import app
from pi.ops import secrets
from pi.research import backfill as bf
from pi.research import gate
from pi.research.lockbox import Seal
from pi.store import db

ROOT = Path(__file__).resolve().parents[1]
runner = CliRunner()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    shutil.copytree(ROOT / "config", tmp_path / "config")
    monkeypatch.setenv("PI_HOME", str(tmp_path))
    return tmp_path


def _symbols(tmp_path: Path) -> Path:
    f = tmp_path / "syms.txt"
    f.write_text("# my list\nINFY\n\nreliance  # big\nINFY\n")
    return f


def _backfill_args(f: Path) -> list[str]:
    return ["backfill", "--symbols", str(f), "--from", "2024-01-01", "--to", "2024-12-31"]


def test_symbols_file_parsing(tmp_path: Path) -> None:
    assert cli.read_symbols(_symbols(tmp_path)) == ["INFY", "RELIANCE"]


def test_kite_secrets_are_known() -> None:
    assert {"kite_api_key", "kite_access_token"} <= set(secrets.KNOWN)


def test_backfill_refuses_without_keychain_secrets(home: Path) -> None:
    result = runner.invoke(app, _backfill_args(_symbols(home)))
    assert result.exit_code == 1
    assert "credentials missing" in result.output


def _kite_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    secrets.put("kite_api_key", "k")
    secrets.put("kite_access_token", "t")
    monkeypatch.setattr(bf, "make_client", lambda key, token: object())


def test_backfill_prints_the_report(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _kite_secrets(monkeypatch)
    seen: dict = {}

    def fake(root, client, symbols, start, end, now):
        seen.update(root=root, symbols=symbols, start=start, end=end)
        return bf.BackfillReport(("INFY",), ("TCS",), ("ZZZ",), 250, 2, 250, date(2024, 12, 31))

    monkeypatch.setattr(bf, "run_backfill", fake)
    result = runner.invoke(app, _backfill_args(_symbols(home)))
    assert result.exit_code == 0, result.output
    assert seen["symbols"] == ["INFY", "RELIANCE"] and seen["start"] == date(2024, 1, 1)
    for text in ("ok:      1", "failed:  1 TCS", "unknown: 1 ZZZ", "rows:    250", "upper bound"):
        assert text in result.output
    assert "next: review this report, then run `pi seal-lockbox`" in result.output


def test_backfill_aborted_exits_1(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _kite_secrets(monkeypatch)

    def boom(*a, **k):
        raise bf.BackfillAborted("token expired")

    monkeypatch.setattr(bf, "run_backfill", boom)
    result = runner.invoke(app, _backfill_args(_symbols(home)))
    assert result.exit_code == 1 and "token expired" in result.output


def test_backfill_bad_dates_are_rejected(home: Path) -> None:
    args = ["backfill", "--symbols", str(_symbols(home)), "--from", "x", "--to", "2024-01-01"]
    assert runner.invoke(app, args).exit_code == 2


def test_seal_lockbox_prints_start_and_hash(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[bool] = []

    def fake(root, now, force=False):
        calls.append(force)
        return Seal(date(2024, 6, 1), "abc123", now, False)

    monkeypatch.setattr(bf, "seal_lockbox", fake)
    result = runner.invoke(app, ["seal-lockbox", "--force"], input="y\n")
    assert result.exit_code == 0 and calls == [True]
    assert "one-time" in result.output and "2024-06-01" in result.output
    assert "abc123" in result.output


@pytest.mark.parametrize("args", [[], ["--force"]])
@pytest.mark.parametrize("answer", ["n\n", ""])
def test_seal_lockbox_needs_confirmation(
    home: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], answer: str
) -> None:
    calls: list = []
    monkeypatch.setattr(bf, "seal_lockbox", lambda *a, **k: calls.append(1))
    result = runner.invoke(app, ["seal-lockbox", *args], input=answer)
    assert result.exit_code == 1 and calls == []
    assert "can't be replaced" in result.output


def test_seal_lockbox_failure_exits_1(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(root, now, force=False):
        raise RuntimeError("no backfill report found")

    monkeypatch.setattr(bf, "seal_lockbox", fail)
    result = runner.invoke(app, ["seal-lockbox"], input="y\n")
    assert result.exit_code == 1 and "no backfill report" in result.output


# --------------------------------------------------------------------------- gate

GATE = ["gate", "evaluate", "--trial", "T1"]


def _wired(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate a future where real lockbox metrics exist (the only way past the refusal)."""
    monkeypatch.setattr(cli, "COMPUTE_WIRED", True)


def _spy_gate(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []

    def fake(root, trial, compute, now):
        calls.append((trial, compute))
        return gate.Verdict(False, "FAILED", ("auc too low",))

    monkeypatch.setattr(gate, "run_gate_once", fake)
    return calls


def test_gate_refuses_up_front_while_compute_is_unwired(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _spy_gate(monkeypatch)
    result = runner.invoke(app, GATE, input="y\n")
    assert result.exit_code == 1 and calls == []
    assert "lockbox metric computation is wired in a later work package" in result.output
    assert "Nothing was burned" in result.output


def test_there_is_no_override_flag(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _spy_gate(monkeypatch)
    result = runner.invoke(app, [*GATE, "--i-understand-compute-is-not-wired"], input="y\n")
    assert result.exit_code != 0 and calls == []


def test_gate_requires_confirmation_and_aborts_on_no(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wired(monkeypatch)
    calls = _spy_gate(monkeypatch)
    result = runner.invoke(app, GATE, input="n\n")
    assert result.exit_code == 1 and calls == []
    assert "burns the lockbox forever" in result.output
    assert "nothing was burned" in result.output
    assert runner.invoke(app, GATE).exit_code == 1  # no input: default is No
    assert calls == []


def test_gate_with_yes_runs_once_and_prints_the_verdict(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wired(monkeypatch)
    calls = _spy_gate(monkeypatch)
    result = runner.invoke(app, GATE, input="y\n")
    assert result.exit_code == 0, result.output
    assert [c[0] for c in calls] == ["T1"]
    assert "verdict: FAILED" in result.output and "auc too low" in result.output


def test_compute_lockbox_metrics_is_not_wired(tmp_path: Path) -> None:
    with pytest.raises(NotImplementedError, match="later work package"):
        cli.compute_lockbox_metrics(tmp_path)


def test_gate_not_ready_exits_1(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pi.research.harness import ResearchNotReady

    def fail(*a, **k):
        raise ResearchNotReady("unknown trial 'T1'")

    _wired(monkeypatch)
    monkeypatch.setattr(gate, "run_gate_once", fail)
    result = runner.invoke(app, GATE, input="y\n")
    assert result.exit_code == 1 and "unknown trial" in result.output


# --------------------------------------------------------------------------- ledger

GOOD_TRADES = (
    "trade_date,symbol,isin,side,qty,price,charges_ex_stt,stt,dp_charge,demat,credit_date\n"
    "# comment\n"
    "2025-03-03,INFY,INE009A01021,BUY,10,1523.50,7.46,15.24,0,groww,\n"
    "2025-03-10,INFY,INE009A01021,SELL,4,1610.25,6.93,6.44,17.70,groww,\n"
)
BAD_TRADES = (
    "trade_date,symbol,isin,side,qty,price,charges_ex_stt,stt,dp_charge,demat,credit_date\n"
    "2025-03-03,INFY,INE009A01021,BUY,10,1523.50,7.46,15.24,0,groww,\n"
    "2025-03-04,INFY,NOT-AN-ISIN,BUY,10,1523.50,7.46,15.24,0,groww,\n"
)


def _ledger(home: Path, **files: str) -> None:
    d = home / "data" / "ledger"
    d.mkdir(parents=True)
    for name, text in files.items():
        (d / f"{name}.csv").write_text(text)


def test_ledger_check_good_file(home: Path) -> None:
    _ledger(home, trades_2025=GOOD_TRADES)
    result = runner.invoke(app, ["ledger", "check"])
    assert result.exit_code == 0, result.output
    assert "trades_2025.csv: 2 rows ok" in result.output
    assert "format only" in result.output and "book: builds ok" in result.output


def test_ledger_check_reports_oversell_from_the_book(home: Path) -> None:
    oversell = GOOD_TRADES.replace(",SELL,4,", ",SELL,40,")
    _ledger(home, trades_2025=oversell)
    result = runner.invoke(app, ["ledger", "check"])
    assert result.exit_code == 1 and "book: ERROR" in result.output


def _snapshot_with_isin(home: Path) -> None:
    from pi.refdata import securities

    (home / "data").mkdir(exist_ok=True)
    con = db.connect(home / "data" / "pi_read.duckdb")
    db.migrate(con, "refdata", securities.MIGRATIONS)
    con.execute("INSERT INTO securities VALUES (1, '2020-01-01', false, NULL)")
    con.execute("INSERT INTO isin_map VALUES ('INE009A01021', 1, '2020-01-01', 'first')")
    con.close()


def test_ledger_check_uses_the_snapshot_isin_map(home: Path) -> None:
    _snapshot_with_isin(home)
    _ledger(home, trades_2025=GOOD_TRADES.replace("INE009A01021", "INE002A01018"))
    result = runner.invoke(app, ["ledger", "check"])
    assert result.exit_code == 1
    assert "unknown ISIN" in result.output and "format only" not in result.output
    (home / "data" / "ledger" / "trades_2025.csv").write_text(GOOD_TRADES)
    result = runner.invoke(app, ["ledger", "check"])
    assert result.exit_code == 0, result.output
    assert "book: builds ok" in result.output


def test_status_summarises_portfolio_steps_on_one_line(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / "data").mkdir()
    con = db.connect(home / "data" / "pi_read.duckdb")
    db.migrate(con, "core", db.CORE_MIGRATIONS)
    from pi.refdata import securities

    db.migrate(con, "refdata", securities.MIGRATIONS)
    for i in range(7):
        con.execute(
            "INSERT INTO run_log VALUES ('r', ?, now(), now() - to_seconds(?), 'ok', NULL)",
            [date(2026, 11, 1 + i), 100 + i],
        )
    for name, detail in [("ledger", "ok"), ("reconcile", "skipped:no holdings*.csv")]:
        con.execute(
            "INSERT INTO run_log VALUES ('r', NULL, now(), now(), ?, ?)",
            [f"portfolio:{name}", detail],
        )
    con.close()
    result = runner.invoke(app, ["status"])
    assert "portfolio: ledger ok, reconcile skipped: no holdings*.csv" in result.output
    assert result.output.count("ok") >= 5  # core rows are not crowded out
    assert "portfolio:ledger" not in result.output


def test_ledger_check_reports_the_line_of_a_bad_file(home: Path) -> None:
    _ledger(
        home,
        trades_2025=GOOD_TRADES,
        trades_bad=BAD_TRADES,
        holdings_1="as_of,isin,symbol,qty,demat\n2025-03-14,INE009A01021,INFY,6,groww\n",
    )
    result = runner.invoke(app, ["ledger", "check"])
    assert result.exit_code == 1
    assert "trades_bad.csv: ERROR line 3" in result.output
    assert "trades_2025.csv: 2 rows ok" in result.output
    assert "holdings_1.csv: 1 rows ok" in result.output


def test_ledger_check_rejects_unrecognised_file_names(home: Path) -> None:
    _ledger(home, notes="a,b\n")
    result = runner.invoke(app, ["ledger", "check"])
    assert result.exit_code == 1 and "notes.csv: ERROR" in result.output
