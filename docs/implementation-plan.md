# Implementation plan

**Version:** 0.2 (2026-11-23). **Status:** draft, waiting for your review. v0.2 adds your answers: the broker is Groww, the backfill is approved, and you are not a designated person.
**Builds:** [architecture v0.2](architecture.md). This plan breaks §17 of the architecture into work packages (WPs). It changes the order of work in two places, and §17 now links here:
1. The daily ingest runs end to end before the ledger is built.
2. The controls on coding agents are built in Phase 0, not Phase 3.

## 1. The main constraint is waiting time, not coding time

Three phase exits require the system to run for a fixed number of real trading days. More coding does not shorten them:

| Wait | Length | Starts when |
|---|---|---|
| Phase 1 exit: 60 consecutive trading days with no unresolved quarantine | about 12–13 calendar weeks | the daily run works end to end (WP 1a) |
| Phase 2 exit: 20 trading days of digests, with 🟡 rules in shadow mode | about 4 calendar weeks | the alert engine is live (WP 2.4) |
| Phase 4 exit: 3 months of paper trading with no pipeline bugs | about 13 calendar weeks | the gate verdict is PAPER (end of Phase 3) |

So the first goal is a **thin daily slice**: one bhavcopy file and one delivery file go into `inbox/`, are parsed, are stored bitemporally, can be queried as of any date, and are logged. `launchd` triggers it, and the heartbeat confirms it ran. As soon as that works, the 60-day count starts. The ledger, tax and guard work then happens during those 60 days.

> **What you have to do every day:** the count only advances if **you download that day's NSE files into `data/inbox/` every trading day**. NSE's terms rule out automated downloading (ADR-0004). This habit starts at the end of WP 1a. A missed day is not lost if you download it later, but a day that is never filled resets the count.

## 2. What is blocked, and what can start now

| Question | Answer (2026-11-23) | What follows |
|---|---|---|
| **A1:** which broker | **Resolved: Groww.** | WP 1.7 starts with a 2-hour spike to find which reports Groww exports, and in what format. |
| **A6:** ₹500 one-off Kite backfill | **Approved.** Phase 3 is unblocked. | You need a free Zerodha account used only for data, because Kite Connect logs in with Zerodha credentials. Open it any time before WP 3.1. **Groww's own API was rejected** because its historical data reportedly goes back only about 3 months, far too short for training. |
| **A8:** insider-trading status | **Resolved: not a designated person.** | `restricted.yaml` ships empty. `guard` is still built and tested, because Reg 4 applies to anyone and your status can change. |
| Filing source (ADR-0016) | WP 2.5 | Fall back to checking filings by hand |

**Unblocked today** (once you allow writes outside `docs/`):
- all of Phase 0;
- refdata, store, calendar, and the bhavcopy and delivery parsers;
- run orchestration, launchd and the heartbeat;
- the cost and tax engines;
- the guard rules.

## 3. Files you need to supply

I can't download from NSE, and the parsers can't be called done without real sample files. Put each one in `tests/fixtures/` once Phase 0 exists. These files never leave your machine.

| # | File | Needed by | Notes |
|---|---|---|---|
| F1 | Legacy-format bhavcopy: one day before 8 Jul 2024 | WP 1.2 | Tests the format changeover |
| F2 | UDiFF bhavcopy: 3 consecutive recent days | WP 1.2 | |
| F3 | Security-wise delivery file (MTO) for the same days | WP 1.2 | |
| F4 | A bhavcopy covering a split or bonus ex-date, plus the corporate-action file | WP 1.1, 1.6 | Tests that the ISIN change keeps the same `security_id` |
| F5 | NIFTY 500 index and TRI file | WP 2.1 | |
| F6 | The surveillance lists (ASM, GSM, ESM) as you can download them | WP 1.12 | Their format is unverified (open question 5) |
| F0 | NSE's Capital Market **trading-holiday circular** for 2026, plus any amendments (for example the 15 Jan 2026 closure); add 2027 once it's published | WP 1.1 | Copy the weekday dates into `config/calendar.yaml`. Until then, every holiday pauses the evening run as a "missing day". |
| F7 | From Groww: **all** order history since you opened the account, a holdings statement, the stocks P&L report for each financial year, and 2 contract notes. From CDSL: one CAS statement. | WP 1.7, 1.8 | Before saving, remove your name, client ID and PAN. The CAS is an independent check on holdings that doesn't depend on Groww. |

## 4. How each work package is run

- **Definition of done:** the code is merged; the tests listed for that WP pass; `pi status` stays green; any new config is versioned. If behaviour changed, `architecture.md` or the relevant ADR is updated.
- **Test first** for anything financial: ledger, FIFO, costs, tax, guard and labels. Expected values come from broker statements or hand calculations, never from the code being tested.
- **One WP per branch and commit**, so each recorded `git_sha` points at a meaningful change.
- **Sizes are focused hours, and they are assumptions.** I don't know how many hours a week you have. Only the waits in §1 are fixed in calendar time.
- **Dependencies are added only when a phase needs them** (§11).

---

## 5. Phase 0: skeleton (about 16 h)

Everything in this phase writes **outside `docs/`**, so it needs your go-ahead.

| WP | Builds | Tests that prove it | Depends on |
|---|---|---|---|
| 0.1 | Set up the repo:<br>• `git init`<br>• `.gitignore` covering `data/`, `.env` and `*.duckdb`<br>• `pyproject.toml` (Python 3.12, `uv`, lockfile)<br>• `ruff` and `pytest` | `uv run pytest` passes on an empty suite. `git status` shows `data/` is ignored. | Your permission |
| 0.2 | Create the `src/pi/` package with the 12 modules. Add `import-linter` contracts:<br>• a layering contract, so lower layers (`store`, `refdata`, `ingest` and so on) never import higher ones and nothing imports `ui` or `cli`<br>• only `research` may reach the lockbox loader<br>• "`decide` must go through `guard`" can't be written as an import rule, so it becomes a runtime test in WP 4.2 | The contracts fail when they should: proven by a deliberate violation in the test | 0.1 |
| 0.3 | Config loader: pydantic models for `rules`, `costs`, `tax`, `restricted` and `gate_spec`. Each file gets a content hash, which serves as its version. | A malformed YAML file fails loudly. Changing a file changes its version hash. | 0.1 |
| 0.4 | CLI: `pi status` and `pi run --date` as no-op stubs | `pi status` prints the run state | 0.3 |
| 0.5 | **Controls on coding agents** (moved forward from §14.2 of the architecture):<br>• a PreToolUse hook, `.claude/hooks/research_guard.py`, runs on **every** tool. Plain permission rules don't cover MCP tools such as lean-ctx. The hook blocks:<br>&nbsp;&nbsp;– access to `data/lockbox/**`<br>&nbsp;&nbsp;– writes to `config/gate_spec.yaml`<br>&nbsp;&nbsp;– `pi gate evaluate`<br>&nbsp;&nbsp;– changes to the hook or `.claude/settings.json`<br>• `.claude/settings.json` adds deny rules as a second layer<br>• a test fails if any path outside the research loader refers to `lockbox`<br>• `trials` is append-only (enforced in Phase 3) | Ask an agent to read a lockbox file: it is refused. The path check fails on a planted reference. | 0.2 |

**Exit:** `pi status` runs, tests pass, and the controls in WP 0.5 are shown to work.

**Status, 2026-11-23: built.**
- All 69 tests pass; `ruff` and `lint-imports` are clean.
- The hook also protects `.claude/settings.local.json`, which could otherwise switch all hooks off. You installed that fix yourself, because the hook blocks agents from changing it.
- The hook was checked live: it blocked a read of `data/lockbox/`, an edit of `gate_spec.yaml`, and a shell command that named the gate file.
- **Still open (yours):** add `auc_ci_lower_gt: 0.5` under `criteria` in `gate_spec.yaml`, so "AUC significantly above 0.5" is stated exactly. The loader already accepts it. Do this before you freeze the spec.
- The hook is a guard rail, not a sandbox, because a deliberately disguised shell command could get past it. The import contract and the source scan are the second layer.

---

## 6. Phase 1: data, refdata, ledger and guard

### 1a: the thin daily slice (about 44 h). Do this first, because it starts the 60-day count.

| WP | Builds | Tests | Depends on |
|---|---|---|---|
| 1.1 | **Refdata:**<br>• `securities`, `isin_map`, `symbol_history`, `series_history`<br>• `security_id` assigned the first time a security is seen<br>• trading calendar: a day counts as a trading day if a bhavcopy exists; the holiday list is used only to spot missing days | Golden file F4: the split keeps one `security_id`. A move from EQ to BE is not a gap. A Muhurat or Saturday session counts as a trading day. | 0.3 |
| 1.2 | **Ingest:**<br>• reads `inbox/` at run time<br>• detects the format (legacy or UDiFF)<br>• checks schema, row counts and SHA-256<br>• moves bad files to `quarantine/` with a reason, and good files to `processed/YYYY/MM/` | Golden files F1–F3. A truncated file is quarantined. The same file dropped twice is ingested once. | 1.1 |
| 1.3 | **Store:**<br>• immutable Parquet under `raw/<source>/year=YYYY/`<br>• `ingest_seq` on every row; `known_at` and `known_at_synthetic` columns<br>• DuckDB `as_of(D)` views | A re-issued file creates a higher `ingest_seq`, and the view picks it. A query for D never returns rows with `known_at > D`. Raw files are never rewritten (checked by hash). | 1.2 |
| 1.4 | **Run orchestration:**<br>• `run_log` and `system_state`<br>• processes every pending `trade_date` in order, idempotently<br>• pauses on a missing day<br>• exports the `pi_read.duckdb` snapshot by atomic rename | Running twice gives identical state. A gap day pauses later dates. A reader holding the snapshot doesn't block the writer. | 1.3 |
| 1.5 | **Operations:**<br>• launchd plist with a 19:00 calendar trigger and `RunAtLoad`<br>• heartbeat ping on success, carrying no data<br>• Telegram 🔴 DATA alert, with the token in Keychain | It fires after sleep and after login. Stopping the job produces a missed-ping email. A missing file produces a Telegram alert with only the ticker, rule and severity. | 1.4 |

**Exit 1a:** 5 consecutive real trading days processed by launchd with no manual steps besides dropping files. **The 60-day count starts here.**

**Status, 2026-11-23** (branch `phase-1a/core`):
- **WP 1.1:** built, except the golden-file test, which needs F4.
  - The calendar reads `config/calendar.yaml`, which is empty until F0 is filled in.
  - A security gets its ID once.
  - A new ISIN under an existing symbol gets a *provisional* ID and an open issue. It is never guessed.
  - `link_isin` merges the provisional ID through an alias, so the retired ID still resolves.
- **WP 1.3:** built.
  - A correction replaces the whole day for its source. The same file dropped twice creates no new version.
  - Each version records both `known_at` and the real `ingested_at`.
- **WP 1.4:** built.
  - Each day is processed as one transaction.
  - A missing day pauses the run (exit 3), and the message names both fixes.
  - The 60-day streak is recomputed from the run log on every run, so declaring a forgotten holiday repairs it.
  - Corrections that arrive for a day already completed are flagged in `pi status` until you run `pi run --date`.
  - Limitation: `pi run --date` only *acknowledges* a correction. It does not rewrite that day's security-ID history. It also refuses any date after the last completed day, so it can never jump over missing days.
  - **Only you add holidays**, citing the NSE circular. A holiday declaration changes the Phase 1 exit count, so a coding agent must never add one to clear a pause.
- **WP 1.5:** built. Every part is inactive until you add your own accounts.
  - **Scheduler:** `pi schedule show|install|uninstall` manages a LaunchAgent that runs at 19:00 local time, catches up on wake, and runs at login. It calls `.venv/bin/pi run` directly, with logs in `data/logs/`. You run `install` yourself.
  - **Secrets:** `pi secret set telegram_bot_token|telegram_chat_id|heartbeat_url` prompts for the value with input hidden and stores it in the macOS Keychain.
  - **Heartbeat:** one bare GET after each clean run (exit 0). It works with any monitor that accepts a plain GET, such as healthchecks.io.
  - **Telegram:** `AlertMessage` only allows severity, rule and one ticker or date, so amounts can't be sent. A paused, empty or failed run sends 🔴 `DATA_MISSING <date>`, `NO_DATA` or `RUN_FAILED`.
  - Every alert is recorded in the `alerts` table, even when it can't be delivered. The same alert isn't re-sent within 20 hours.
  - `pi notify-test` sends 🟡 TEST.
  - Tests use an in-memory keyring and block all network access.
- **WP 1.2: built, but provisional until real files are checked** (2026-12-05; `pi.ingest.parsers`, `pi.ingest.inbox`):
  - **Parsers:** UDiFF bhavcopy (CM segment only), legacy bhavcopy, and the MTO delivery file, zipped or plain. The format is detected from the file's contents, not its name.
  - **Strict checks:** required columns, one trade date (MTO's two header dates must agree), sane prices, deliverable ≤ traded, no duplicate rows, and at least 1,000 rows, so a truncated file is refused.
  - **Inbox:** every `pi run` ingests `data/inbox/` first. Good files go to `data/processed/YYYY/MM/`. Bad ones go to `data/quarantine/` with a `.reason.txt`, and a 🔴 DATA_INVALID alert fires. A byte-identical re-download, or a zipped copy of the same file, is a duplicate. Nothing is ever deleted or overwritten.
  - **Golden files:** put real files in `tests/fixtures/` and `tests/test_golden_files.py` parses each one with the real 1,000-row floor.
  - The parsers were written from NSE's published layouts. The MTO layout (7 fields per record-20 row, including series) is the one I'm least sure of.
- **Install the schedule only once you start dropping files.** Before that, every evening sends 🔴 NO_DATA.

### 1b: ledger, tax and guard (about 95 h). Runs during the 60-day count.

| WP | Builds | Tests | Depends on |
|---|---|---|---|
| 1.6 | Ingest of `corp_actions`, and adjustment when data is read, using only actions with `ex_date ≤ D` | Adjusted prices are continuous across a split. Data as of D is unaffected by a later announcement. | 1.3 |
| 1.7 | **Groww `BrokerAdapter`:**<br>• **Spike (2 h)** to find which reports Groww exports, in which formats, and whether the order history covers your whole account life<br>• parsers for order history, holdings, contract notes and the P&L report<br>• a CDSL CAS parser for an independent holdings check | Golden files from F7. Holdings from Groww match holdings from the CAS. | 1.1, F7 |
| 1.8 | **Ledger:**<br>• `trades` and `ledger_entries`<br>• ledger entries for corporate actions: bonus, split, demerger with cost apportionment, rights entitlement, buyback, merger<br>• `credit_date` for each entry<br>• FIFO lots per demat<br>• opening lots from the full tradebook, or from a manual opening-lot file | Property tests (`hypothesis`): after any sequence of trades and corporate actions, the lots add up to the holdings and the cost is conserved. Matches the broker holdings exactly. | 1.6, 1.7 |
| 1.9 | **Costs:** `costs.yaml` with dated entries for each charge:<br>• Groww delivery brokerage: ₹20 or 0.1% per order, whichever is lower, minimum ₹5<br>• STT, exchange and SEBI fees, stamp duty, GST<br>• Groww DP charge: ₹20 + GST per stock per sell day<br>Confirm every figure on groww.in/pricing and check whether the DP charge appears on Groww's contract note | Each contract note is matched within ₹1, **excluding DP**. DP appears on the ledger. | 1.8 |
| 1.10 | **Tax:**<br>• `tax.yaml` with dated rules (§12 of the architecture)<br>• STCG and LTCG, with the ₹1.25L exemption shared by every real sale, including real ETF lots<br>• the buyback periods, bonus, demerger and loss set-off<br>• the speculative rule for same-day sells, and s.94(7) | Hand-worked cases for every row of §12. Results match the broker's tax P&L report. | 1.8, 1.9 |
| 1.11 | **ETF benchmark** (the "shadow"): a counterfactual NIFTY 500 ETF portfolio that mirrors your *net* cash flows, for the after-tax comparison in requirement F4. Its tax is computed in its own world, with its own ₹1.25L limit. It never feeds the hurdle, the guard or your real tax. *(Corrected 2026-11-23: earlier wording said it shares your real headroom. Only real ETF lots, bought after a TRIM, do that, and they are ordinary ledger lots.)* | A same-day sale of A and purchase of B doesn't trade the benchmark. Its tax is separate from real tax. | 1.10 |
| 1.12 | **Spike (2 h):** what format the surveillance lists come in. Then ingest `surveillance` and `price_bands`. | Golden file F6. A stage change creates a row with a new `effective_from`. | 1.3, F6 |
| 1.13 | **Guard:**<br>• `restricted.yaml`: trading window, 6-month contra rule, pre-clearance<br>• surveillance stage, price band and lower circuit<br>• quantity not yet credited<br>• same-day sell warning, SME lot size | One unit test per rule. The import contract shows `decide` cannot skip `guard`. | 1.8, 1.12 |
| 1.14 | Reconciliation: the ledger is compared with the broker after corporate-action entries are applied, and a 🔴 alert fires on a mismatch | A corporate-action credit that hasn't arrived yet does **not** raise a false alert | 1.8, 1.5 |

**WP 1.8 status, 2026-11-23: core engine built on made-up trades** (`pi.ledger.book`).
- **How it works:**
  - it's a pure replay: entries in, FIFO lots and realized slices out;
  - money is `Decimal`, booked to the paisa, and cost is conserved exactly. A property test checks this on random buys, sells, splits and bonuses;
  - FIFO follows the date shares entered the demat, and the holding period runs from acquisition;
  - same-day buys are matched first and treated as speculative (to confirm at the CA review);
  - STT is never part of cost, and the DP charge is an expense according to `tax.yaml`.
- **Corporate actions:**
  - split and consolidation;
  - bonus: cost nil, held from allotment;
  - demerger: announced cost fraction, parent's dates;
  - merger;
  - buyback in all regimes: capital gains, exempt, or deemed dividend, where the proceeds are slab income and the cost becomes a capital loss.
- **Never guesses:** selling more than you hold, or a fractional entitlement, raises `LedgerError`.
- **Gives the guard** `credited_qty`, `bought_on` and `last_trade`. **Gives the tax engine** `realized_gains`.
- **Deferred:**
  - persistence tables, which arrive with the Groww importer (WP 1.7) as new `MIGRATIONS` steps;
  - rights entitlements;
  - cash in lieu of fractional shares;
  - s.94(7).

**WP 1.11 status, 2026-11-23: built** (`pi.ledger.benchmark`).
- The ETF benchmark mirrors **net cash flow per day**, so a same-day switch from A to B doesn't trade it. It buys whole units with ETF charges.
- Its tax is computed in its own world.
- `after_tax_value` sells out any book: charges, the DP charge, and the extra tax on that book's own year. Use it on the real book and on the benchmark for F4.
- **Limitations:**
  - your stocks' dividends are not mirrored;
  - proceeds reinvested a few days later still make the benchmark trade;
  - the benchmark needs an ETF price series, which arrives with Phase 2 data;
  - `costs.yaml` currently starts on 21 Jun 2025. Add earlier Groww schedules if your history goes back further, because the engine refuses to guess charges.
- **F4 comparison rules:**
  - value the real book with `cash=0`, because sale proceeds count as paid out;
  - the benchmark keeps its leftover cash, and its `shortfall` is subtracted from its value;
  - pass `instrument_of` from refdata so real ETF lots are sold at ETF rates (ETF ISINs start `INF`, shares `INE`).
  - **Known bias:** dividends are on neither side. The comparison therefore *understates your real holdings* by the dividends you received, since Indian NIFTY 500 ETFs mostly don't pay any.
- **WP 1.7 importer rule:** put the DP charge on **one** `Sell` entry per stock, demat and day. `build` raises if two entries carry it.

**WP 1.9 status, 2026-11-23: engine built.**
- `pi.ledger.costs` calculates per-order charges and the DP charge, which applies per stock per sell day and is waived below ₹100. It also calculates the cost of selling a stock and moving the proceeds into the ETF.
- ETFs have their own STT rates: none on purchase and 0.001% on sale.
- Expected values are hand-calculated. Selling ₹5,000 costs ₹34.68, or 0.69%. Selling ₹2,500 costs ₹32.09, or 1.28%.
- **Older schedules added 2026-11-23**, because your Groww account dates from 2024 or 2025. They cover 1 Jan 2024 to 30 Sep 2024 and 1 Oct 2024 to 20 Jun 2025:
  - minimum brokerage ₹2;
  - DP charge ₹13.5 + GST from Groww's help page. Business Standard gives ₹18.5, so check this against your statements;
  - NSE transaction charge 0.00322% before 1 Oct 2024.
- **Still open:**
  - rounding rules and the ₹1 contract-note match, which need your real contract notes (F7);
  - confirming every rate on groww.in/pricing. Until then each schedule stays `verified: false`;
  - **whether the DP charge since 21 Jun 2025 is per stock per day or per sell order.** Groww now says "per sell transaction". If it's per order, the ledger's one-DP-per-stock-per-day check must change. Check this against your F7 statements.

**WP 1.10 status, 2026-11-23: core engine built** (`pi.ledger.tax`).
- **What it does:**
  - classifies holding periods: long-term means held *more than* 12 months, with 29 Feb clamped, and same-day trades are speculative;
  - works out one financial year's tax: set-off by head with the highest rate first, this year's losses before brought-forward ones, the annual LTCG exemption looked up at 31 March, and 4% cess;
  - gives the marginal tax of a sale, which feeds the §11.1 hurdle and can be negative;
  - works out the buyback regime;
  - lists each `tax.yaml` rule a result used, with its confidence.
- **Corrected while building:** buybacks of listed shares fall into four periods, not three. They were capital gains if announced on or before 5 Jul 2019, then exempt under s.10(34A) until 30 Sep 2024. §12 and `tax.yaml` were fixed.
- **Not covered:**
  - slab-rate income (speculative and deemed dividend), which is returned with `needs_slab`;
  - surcharge (new assumption A9: income under ₹50L);
  - grandfathered lots bought before Feb 2018;
  - s.94(7) dividend stripping, which needs WP 1.8;
  - expiry of carried-forward losses.
- **For the yearly CA review:** the cases in `tests/test_tax.py`, each with its legal basis. Especially:
  - a brought-forward loss is used before the exemption;
  - the ₹1.25L exemption applies to all of FY 2024-25;
  - DP charge as a transfer expense (`dp_charge_is_transfer_expense`, marked unverified);
  - the April 2026 buyback rule, which rests on a secondary source.

**WP 1.13 status, 2026-11-23: rule engine built** (`pi.guard.rules`).
- `check(TradeContext)` returns every finding, graded block, needs pre-clearance or warn. The verdict is the strongest finding.
- **Insider rules (§10.1):**
  - a closed trading window blocks;
  - an *unknown* window state for a restricted stock also blocks (fail-safe);
  - a trade opposite to one within the contra period blocks;
  - a trade above the pre-clearance threshold is flagged as needing pre-clearance;
  - holding UPSI blocks any action.
- **Trading window:** closed from the quarter-end date until 48 hours after results.
- **Surveillance (§10.2):**
  - GSM stage 2 and above blocks buying;
  - GSM stage 3 and above warns that the stock trades only in a weekly session;
  - other stages warn;
  - for BE/BZ (trade-for-trade), selling shares bought the same day blocks.
- **Practical limits:**
  - a same-day sale warns that it counts as speculative income;
  - a circuit lock or price-band cut warns "may not fill";
  - a sale is limited to credited shares, and an unknown credited quantity blocks;
  - SME trades must be in whole lots.
- Stage thresholds live in `rules.yaml` under `guard:`.
- **Still to wire in:**
  - the inputs, which come from WP 1.8 (credited quantity, last opposite trade), WP 1.12 (surveillance stages and price bands) and WP 2.3 (results dates);
  - the runtime check that `decide` never shows an action the guard blocked (WP 4.2).
- **Hardened after review:**
  - `window: always` blocks whatever the window state;
  - unknown surveillance-stage spellings raise an error instead of passing as a warning, so WP 1.12 has to map exchange labels to `GSM-n`, `ESM-n`, `ASM-LT-n` or `ASM-ST-n`;
  - the contra date uses the IST date;
  - the contra period includes its anniversary day (fail-safe).
- **Follow-ups, needed only if `restricted.yaml` is ever filled in:**
  - Key the entries by **ISIN** rather than the internal `security_id`, which you can't know in advance. Refdata would resolve the ISIN when a run starts.
  - Company codes usually set pre-clearance thresholds **cumulatively per quarter**. The current check is per trade, so a trade split into smaller pieces would slip past it.

**Tax items marked [unverified]** in §12 of the architecture (the carry-forward period, the s.94(7) windows, and section numbers under the 2025 Act) go into `tax.yaml` with a `confidence: unverified` flag. Take them to the yearly CA review rather than researching them now.

**Phase 1 exit (§17, unchanged):** 60 clean days; the ledger matches the broker exactly; contract notes match within ₹1 excluding DP; tax P&L matches; A8 is already confirmed (2026-11-23).

---

## 7. Phase 2: analyser and alerts (about 62 h)

| WP | Builds | Tests | Depends on |
|---|---|---|---|
| 2.1 | Ingest of `index_levels` (price index and TRI). Point-in-time `index_membership` from NSE circulars, starting with the current list. | Golden file F5. Membership as of D. | 1.3 |
| 2.2 | **Analytics:**<br>• returns, EWMA and realised volatility, beta against NIFTY 500 and sector, drawdown<br>• Ledoit-Wolf shrunk correlation, risk contribution, active sector weight, scenario replays | Checked against hand-worked examples. Results don't change when future rows are added. | 1.6, 2.1 |
| 2.3 | `events_calendar`: board meetings, results and ex-dates | The "results ahead" alert fires on the notice date, not a fixed offset (Reg 29) | 1.6 |
| 2.4 | **Alert engine:**<br>• rules in `rules.yaml` with severity and cooldown<br>• 🟡 rules start in **shadow mode for 20 days**<br>• a weekly cap of 3 urgent alerts, and an evening digest | Each §11.2 rule fires on a crafted case. Shadow alerts are logged but not sent. | 2.2, 2.3, 1.14 |
| 2.5 | **Spike (3 h):** terms check on the filing source (ADR-0016). Then a poller, or a manual-check workflow. | Filing text is stored as untrusted data and never acted on | 2.4 |
| 2.6 | **Streamlit UI** on `pi_read.duckdb`, bound to `localhost` only. Pages: holdings, risk, tax lots, alerts. | The UI can run while the evening job runs | 1.4 |
| 2.7 | **Alert scoring:** each alert is resolved at 20 and 60 days against the ETF | The precision of each rule appears in the report | 2.4 |

**Exit (§17):** 20 digests delivered; shadow thresholds calibrated on your real portfolio, including the risk-share rule; no more than 3 urgent alerts a week.

---

**Phase 2 status, 2026-11-23** (built on made-up data, while waiting for files):
- **WP 2.2 analytics** (`pi.analytics.series`, `pi.analytics.portfolio`):
  - per stock: returns, realised and EWMA volatility (EWMA as of the close), vol-spike ratio, beta, current and maximum drawdown, distance from the 52-week high, 12-1 momentum, and trend against the moving average;
  - per portfolio: weights, concentration, Ledoit-Wolf covariance (scikit-learn), risk contributions summing to 1, active sector weights, and scenario replay with a beta proxy for stocks that weren't listed at the time;
  - short history raises an error instead of guessing.
- **WP 2.4 alert engine** (`pi.alerts.rules`, `pi.alerts.engine`):
  - six rules are implemented as pure functions: 🔴 DRAWDOWN (both the fall and the lag behind the index), 🔴 SURVEILLANCE (a stage change counts as new), 🟡 RISK_SHIFT, 🟡 LTCG_SOON, 🟡 LTCG_HEADROOM and 🟡 CA_AHEAD;
  - the engine is edge-triggered. It re-arms only when the rule *evaluated that scope* today and found the condition false, so a holding skipped for missing data can't fire twice;
  - a live alert that wasn't delivered (Telegram down, or not set up yet) is retried every run until it goes out;
  - 🟡 rules run in shadow for their first 20 trading days, with holidays taken from the calendar. A condition still true when its rule goes live is sent then. 🔴 rules are never in shadow;
  - LTCG keys use stock, demat and long-term date, never lot ids, which shift when older trades are imported;
  - more than 3 live 🔴 *market* alerts in 7 days raises one 🟡 THRESHOLD_REVIEW. Run alerts don't count, and reds are never suppressed;
  - an invalid alert message raises as a bug instead of being logged as a failed send;
  - details stay in `alerts.payload_json`;
  - new tables were added as migration step 2.
- **Not wired into the evening run yet.** The rules need holdings, prices and index data, which come from the parsers (WP 1.2), corporate actions (WP 1.6), index ingest (WP 2.1, needs F5) and ledger persistence (WP 1.7).
- **WP 2.6 dashboard** (`pi ui`, `pi.ui.app`, `pi.ui.queries`):
  - Streamlit, bound to 127.0.0.1, with usage statistics off;
  - it reads only `pi_read.duckdb` through a read-only connection; a test proves it can't write, and the UI code never names `pi.duckdb`;
  - tabs: Status (last run, complete-through date, 60-day progress, pending corrections, model gate), Alerts (live alerts with local-only details, and shadow counts for calibration), Data issues (new ISINs waiting for a link), and Holdings & tax, a placeholder until WP 1.7;
  - tested with Streamlit's `AppTest`.
- **Still to build:** RESULTS_AHEAD, CRITICAL_FILING and PLEDGE (WP 2.3 and 2.5), alert scoring (WP 2.7), and the holdings, risk and tax pages once real data exists.

### Track A: portfolio quant without files (planned 2026-12-05)

These are built in parallel by three coding agents, each in its own git worktree with its own files, so they can't collide. An independent reviewer checks all three before anything is merged. The shared config (`rules.yaml` sections `factors`, `weighting` and `scoring`, plus their pydantic models) is written first by the coordinator, and the agents don't edit it.

| WP | Owns (only these files) | Builds | Must prove with tests |
|---|---|---|---|
| **A1 Factor exposure** | `src/pi/analytics/factors.py`, `tests/test_factors.py` | (1) Per stock: momentum 12-1, distance from the 52-week high, low volatility (minus the 252-day realised vol), trend (price against the 200-day average). Uses `pi.analytics.series`. (2) Robust cross-sectional z-scores over the universe: (x − median) / (1.4826 · MAD), clipped to ± `winsor_z`. Short history gives NaN and is reported. (3) Portfolio exposure = Σ wᵢzᵢ over holdings that have a value, weights renormalised; coverage = the share of weight that had a value. (4) Benchmark = the equal-weighted universe mean. This is documented as a stand-in until index weights exist (WP 2.1). Active = portfolio − benchmark. (5) A factor is flagged when coverage < `min_coverage`. | Hand-worked z-scores, including the MAD = 0 case. Weighted exposure. Renormalising around a missing stock. Coverage flag. Winsor clip. No look-ahead: changing values after D leaves D's scores unchanged. |
| **A2 Risk-based weighting** | `src/pi/analytics/weighting.py`, `tests/test_weighting.py` | (1) Inverse-volatility weights. (2) Equal risk contribution (ERC), long-only, Σw = 1. (3) Minimum variance, long-only, Σw = 1, each w ≤ `max_weight` (scipy SLSQP). (4) Uses `pi.analytics.portfolio.shrunk_covariance` and refuses if aligned history is below `min_history_days`. (5) A report of current against target weights, the rupee difference per holding, and any difference under `decide.min_sell_inr` marked "too small to act on". Advisory only: no orders and no cost or tax logic, which belong to `decide`. | A diagonal covariance gives ERC = inverse-vol. An identical covariance gives equal weights. The closed-form two-asset minimum variance. The cap is respected when binding and when infeasible (n·cap < 1 raises). ERC risk contributions are equal to 1e-6. Weights are ≥ 0 and sum to 1. Short history is refused. |
| **A3 Alert scoring** | `src/pi/evaluate/alert_scoring.py`, `tests/test_alert_scoring.py` | (1) A `MIGRATIONS` table `alert_outcomes`: alert_id, horizon_days, alert_date, resolved_on, stock_ret, etf_ret, excess, useful, resolved_at; key (alert_id, horizon_days). (2) Resolve each alert of a rule in `scoring.scored_rules` that has a `security_id`, at each horizon. The return runs from the open of the trading day after the alert to the open `h` trading days later (§8). Excess = stock − ETF. A risk warning is useful if excess < 0. (3) It resolves only once enough data exists, is idempotent, and never re-scores. (4) A per-rule report: resolved count, precision, mean excess. Live and shadow are reported separately. (5) Alerts are read by SQL only; it must not import `pi.alerts` (the layering contract). | Hand-worked returns from opens. Not resolved before the horizon is reached. Idempotent re-runs. Unscored rules are skipped. Precision maths. Shadow and live are kept separate. |

**Common rules for all three agents:**
- Python 3.12, numpy, polars and scipy (already installed). No new dependencies.
- Edit only the files listed for your package. Commit on your own branch.
- Before committing, `uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .` and `uv run lint-imports` must all pass.
- Expected values in tests are worked by hand, never copied from the code under test.

**Acceptance:** all three are merged, the reviewer's must-fix items are fixed, the full suite and the lint and contract checks are green, and the result is pushed to `main`.

**Status, 2026-12-06: ✅ done.** Three coding agents built A1, A2 and A3 in parallel. An independent reviewer checked them; it hand-verified the values and stress-tested min-variance on 1,677 cases with zero failures. The same agents then applied its fixes. 414 tests pass and the 3 import contracts hold.
- **A1** `pi.analytics.factors`:
  - robust z-scores, with a fallback to mean absolute deviation when MAD is 0;
  - exposure renormalised over holdings that have data, with a coverage flag;
  - an equal-weight benchmark as a stand-in until WP 2.1;
  - a bad price series is reported, not fatal.
- **A2** `pi.analytics.weighting`:
  - inverse-vol, ERC (cyclical coordinate descent) and capped min-variance (SLSQP);
  - `CapInfeasible` for fewer than 3 holdings at the 0.40 cap;
  - an `exceeds_cap` flag for the uncapped methods;
  - one Ledoit-Wolf fit per suggestion;
  - advisory only.
- **A3** `pi.evaluate.alert_scoring`:
  - next-open entry, IST date, non-finite or ≤0 opens left unresolved;
  - idempotent, written in one transaction;
  - `entry_dates` shows the effective sample;
  - `pending_overdue` lists suspended or stuck alerts.
- **Must-fix items found in review, now fixed:**
  - NaN opens were stored permanently;
  - the corporate-action adjustment basis wasn't stated.
- **Follow-ups (not blocking):**
  - wire A1, A2 and A3 into `pi run` and the dashboard, once real holdings and prices exist (B6);
  - add a peer **base rate** to alert precision, because most single stocks lag the index, so a precision of 0.5 isn't neutral;
  - resolve suspended and delisted stocks with the §8 delisting rule.

### Tracks B and C: code-complete without files (planned 2026-12-06)

**What "done" means here.** Every reader and engine below is built and tested on synthetic data in the published formats, and stays *provisional* until a real file passes the golden-file test. No code can complete these steps:
- the 60-day data count, which needs your daily NSE files;
- the Kite download, which needs your account and ₹500;
- the lockbox gate, which you run once yourself after freezing `gate_spec.yaml`.

**Coordinator decisions (done before the agents start):**
- New raw sources in `pi.store.raw.SOURCES`: `nifty500_price`, `nifty500_tri`, `kite_daily`, `corp_actions`, and `surveillance_asm/gsm/esm`. A source's day is replaced as a whole, so each index, list and file type is its own source.
- The inbox accepts parsers that return a list of `Parsed`, one per day, for multi-day files.
- Dependencies: statsmodels, kiteconnect, scipy.
- **Model library: scikit-learn `HistGradientBoostingClassifier` instead of LightGBM.** It's the same algorithm family. LightGBM needs a system `libomp` that isn't installed, and sklearn ships its own. Revisit if needed.
- The coordinator wires new readers into `parsers.parse_file`, adds CLI commands, and connects things to `pi run` (wave 2). Agents expose `detect(first_line: str, head: str) -> bool` and `parse(content: bytes, ...) -> Parsed | list[Parsed]` and don't edit `parsers.py`, `inbox.py`, `cli.py`, `pipeline.py`, `config/` or `raw.py`.

**Wave 1: eight coding agents in parallel, each owning only its files**

| WP | Owns | Builds (contract) |
|---|---|---|
| **B2 index** (2.1) | `src/pi/ingest/index_files.py`, `tests/test_index_files.py` | Readers for NIFTY 500 price and TRI history CSVs (niftyindices/NSE historical downloads). Headers are normalised (trimmed, case-folded, spaces and symbols removed). Accepted aliases are documented. Dates in `%d-%b-%Y` or `%d %b %Y`. The index name comes from a column or the filename; anything not NIFTY 500 raises `ParseError`. A multi-day file gives one `Parsed` per day (`nifty500_price` or `nifty500_tri`). Strict: close > 0, high ≥ low, no duplicate dates. |
| **B3 corporate actions** (1.6) | `src/pi/ingest/corp_actions.py`, `src/pi/store/adjust.py`, tests | (a) A reader for NSE's corporate-actions CSV (SYMBOL, SERIES, PURPOSE, EX-DATE, RECORD DATE, …) into `corp_actions`, with a PURPOSE classifier: bonus, split (face value from→to), dividend (interim, final, special: amount), rights, buyback, demerger. A combined purpose becomes several rows; unknown text becomes `other` and is never guessed. (b) Pure `adjust_prices(prices, actions, as_of)`, keyed by security_id. Only actions with ex_date ≤ as_of apply. Rows before ex_date are divided by the factor, where **split factor = ratio_new / ratio_old** and **bonus factor = (ratio_new + ratio_old) / ratio_old**. Volume is multiplied by the factor. Dividends are not price-adjusted; labels handle them. |
| **B4 surveillance** (1.12) | `src/pi/ingest/surveillance_files.py`, tests | Readers for the ASM, GSM and ESM lists into `surveillance_{asm,gsm,esm}`. Exchange stage labels are mapped onto the guard's canonical spelling, and a test asserts the pattern equals `pi.guard.rules.STAGE`. Unknown labels and headers raise `ParseError`. Each list is a full snapshot dated by `list_date` (from the file, else the filename, else error). The layout is unverified, so strictness matters. |
| **B5 ledger import and reconcile** (1.7 / 1.14) | `src/pi/ledger/importer.py`, `src/pi/ledger/reconcile.py`, `templates/trades_template.csv`, `templates/holdings_template.csv`, tests | (a) A **documented CSV template**, our own format, which you can fill from Groww until a Groww-specific reader exists. Columns: trade_date, symbol, isin, side, qty, price, charges, stt, dp_charge, demat, credit_date (optional, default T+1 trading day). It's imported into `pi.ledger.book` entries via an `isin → security_id` callable. Unknown ISIN, bad side or qty ≤ 0 raise. (b) `reconcile(book, broker_holdings, as_of)`: the broker quantity is compared with the credited quantity on as_of, so a pending corporate-action credit doesn't raise a false alarm. It returns mismatches. |
| **C1 backfill** (3.1) | `src/pi/research/backfill.py`, tests | `run_backfill(root, client, symbols, start, end, now, sleep)` with an injected Kite-like client: `historical_data(token, from, to, "day")`, plus an instrument lookup. Fetches in chunks under the API limits with rate limiting, pivots to one partition per trade date in `kite_daily` with `known_at_synthetic=True`, then **seals the lockbox**: the last ~2 years (`gate_spec.lockbox.years`) are copied to `data/lockbox/`, the content is hashed, and `lockbox.record_seal` is called. The survivorship gap (current instruments only) is recorded. kiteconnect is imported lazily; no network in tests. |
| **C2 features and labels** (3.3 / 3.4) | `src/pi/model/features.py`, `src/pi/model/labels.py`, tests | Pure polars and numpy (`pi.model` may not import `pi.store`). `features(prices, sample_dates)` → [asof_date, security_id, momentum, high_52w, low_vol, trend], using `pi.analytics.series` on closes up to and including asof. `labels(prices, dividends, membership, sample_dates, horizon, delistings=None)` → [asof_date, security_id, fwd_ret, universe_median, label, delisted]. Entry is the next trading day's open; exit is the open `horizon` trading days later. Total return includes dividends with ex_date in (entry, exit]. The universe is members as of asof. label = fwd_ret > median. Delisting: forced gives −1.0, voluntary gives the last close. |
| **C3 models and metrics** (3.6) | `src/pi/model/train.py`, `src/pi/model/metrics.py`, tests | `linear` (standardised logistic regression) and `gbt` (HistGradientBoosting: depth 3, lr 0.05, 200 iterations, seed 0). Time-aware Platt calibration: fit on the first 80% of train dates, calibrate on the last 20%, then refit. `evaluate(panel, folds, kind, cost)` gives auc, auc_ci_lower, brier_skill and brier_skill_ci_lower (month-block bootstrap, seeded), decile_spread, decile_spread_after_costs, and a decile_edge_table. Also `deflated_sharpe(...)` (Bailey and López de Prado) and `pbo(matrix)` (CSCV). Pure: no data access. |
| **C4 gate** (3.7) | `src/pi/research/gate.py`, tests; may **append** one migration step and a public append helper to `src/pi/research/harness.py` | `check_criteria(spec, wf, lockbox)` → Verdict(passed, state PAPER/FAILED, reasons). Every `gate_spec` criterion is checked, including the leakage alarm and `auc_ci_lower_gt` when set; a missing metric fails. `run_gate_once(root, wf, compute_lockbox_metrics, now)` runs the harness preflight, then **burns the seal before** reading the lockbox, so a crash still counts as the one look. It computes, records the verdict in `gate_verdicts`, and refuses a second run. Agents never run shell commands containing "gate evaluate". |

**Wave 2 (B6), planned 2026-12-06:** two agents with disjoint files, then one reviewer.

- **W2a, portfolio run.** Owns `src/pi/portfolio_run.py` and `tests/test_portfolio_run.py`, plus a one-line hook in `pipeline.py`.
  - After the daily steps, `run_portfolio(con, root, store, cfg, now, notifier)` runs each step below. Every step is independent and guarded: missing inputs give "skipped: <reason>" in `run_log`, and an error is logged and alerted. A step never fails the core run.
  - **Steps:**
    1. load `data/ledger/{opening,trades}*.csv` with `pi.ledger.importer` and build the book;
    2. reconcile against the newest `data/ledger/holdings*.csv`; a mismatch sends 🔴 HOLDINGS_MISMATCH;
    3. load the latest corporate actions (`adjust.latest_actions`), mapping symbols to IDs via refdata, and build adjusted bhavcopy price histories as of today;
    4. compute analytics: weights, risk contributions, factor exposure, weighting suggestions, and NIFTY 500 TRI comparisons;
    5. run the alert rules (drawdown, surveillance from the latest lists, risk shift, LTCG soon and headroom, corporate actions ahead) through `alerts.engine.process`;
    6. resolve alert scoring.
  - **Output:** a `reports` table (component "reports") with `asof_date DATE, kind VARCHAR, payload_json VARCHAR, created_at TIMESTAMPTZ`, primary key (asof_date, kind).
  - **Kinds and payloads (JSON):**
    - `holdings`: [{security_id, symbol, qty, credited_qty, value, weight, cost, unrealised}];
    - `risk`: {vol, contribution{sid}, shrinkage, concentration{…}};
    - `factors`: {factor: {portfolio, benchmark, active, coverage, flagged}};
    - `weighting`: {method, rows[{sid, current_w, target_w, diff_inr, actionable, exceeds_cap}], note} or {skipped};
    - `tax`: {fy, realized_st, realized_lt, ltcg_used, ltcg_limit, est_tax, carry_forward};
    - `reconcile`: {as_of, mismatches[…]};
    - `alert_precision`: [RuleScore…].
  - `pi.portfolio_run` sits between `pi.pipeline` and the engines in the layering contract.
- **W2b, CLI and dashboard.** Owns `src/pi/cli.py`, `src/pi/ops/secrets.py` (adds `kite_api_key` and `kite_access_token`), `src/pi/ui/app.py`, `src/pi/ui/queries.py`, and tests.
  - **Commands:**
    - `pi backfill --symbols FILE --from --to`, which runs `run_backfill` with the Keychain token;
    - `pi seal-lockbox [--force]`;
    - `pi gate evaluate --trial ID`, for the user only (agents never run it);
    - `pi ledger check`, which validates the CSVs and prints problems.
  - **Dashboard tabs** read `reports`: Holdings & tax, Risk & factors, Weighting (advisory), Reconciliation, and Alert precision. Each shows "no data yet" when a report is missing.

**Review:** one Opus reviewer per track. Must-fix items go back to the authoring agent.

**Status 2026-12-06: Tracks B and C are ✅ code-complete on synthetic data** (698 tests, 3 import contracts kept).
- **Wave 1** (B2–B5, C1–C4) was reviewed twice. All the must-fixes are in, among them: corporate-action duplicates compounding, one bad row quarantining a whole file, look-ahead from range filenames, ASM LT and ST sharing a source, sealing after a failed backfill, re-sealing burned data, the bootstrap on overlapping labels, and decile ties.
- **Wave 2** (W2a portfolio run, W2b CLI and dashboard) was reviewed once and its 15 findings were fixed:
  - an invalid ticker no longer stalls the alert queue;
  - `PORTFOLIO_FAILED` is now alerted;
  - splits and bonuses from the corporate-actions list now reach the book;
  - prices are adjusted as of asof, not today;
  - an unexplained `prev_close` gap now excludes the stock from DRAWDOWN, RISK_SHIFT and scoring;
  - empty rule results no longer start shadow clocks;
  - holdings-mismatch, ledger and failure alerts are now edge-triggered by fingerprint;
  - tax carry-forward is now chained across years;
  - the newest holdings file is now picked by `as_of`;
  - `pi ledger check` now builds the book;
  - `pi seal-lockbox` now asks for confirmation.
- **`pi gate evaluate` refuses unconditionally** while `COMPUTE_WIRED = False`. Lockbox metric computation (scoring the frozen model on the sealed copy) is still unwired. This is on purpose: the gate burns the seal before it computes, so it has no override.
- **Still provisional until your files arrive.** Every reader stays provisional until a real file passes `tests/test_golden_files.py`.
- **You still need to:**
  1. Add the NSE 2026 holidays to `calendar.yaml` (F0).
  2. Drop sample files: bhavcopy, MTO, a split day with the corporate-actions CSV, the NIFTY 500 price and TRI history, and the ASM, GSM and ESM lists (F1–F4).
  3. Fill `data/ledger/` from the templates in `templates/`. The opening `qty` is the quantity *as originally bought*. Splits are applied only if the corporate-actions list you drop covers their ex-dates.
  4. Freeze `gate_spec.yaml`. Set `block_months: 4` or more, set `auc_ci_lower_gt: 0.5`, keep the two-sided 95% CI wording, and set `registered_at`.
  5. Run `pi secret set kite_api_key` and `pi secret set kite_access_token`, then `pi backfill`, then `pi seal-lockbox`.
- **Open:**
  - LightGBM can come back if you `brew install libomp`. Today it's sklearn HistGradientBoosting.
  - The ETF used for alert scoring is hard-coded as `NIFTYBEES`.
  - Bonus shares are credited on the ex-date, which is an approximation.
  - **The gap check is provisional.** It assumes NSE adjusts the bhavcopy `PREVCLOSE` on split, bonus and large-dividend ex-dates. That is unverified, and the tests fabricate it. If it's false, the protection against false DRAWDOWN alerts never fires on real data. When your split-day sample arrives, the golden-file test must assert how `prev_close` behaves on the ex-date.
  - Splits, bonuses and dividends in the corporate-actions list explain a gap. Any other gap excludes the stock from DRAWDOWN (from its purchase date on), RISK_SHIFT and scoring, and sends one 🟡 PRICE_GAP whenever the set of excluded stocks changes. Demergers and rights still count as gaps, because prices aren't adjusted for them.
- **Post-merge coordinator fixes:**
  - `pi ledger check` now applies the same split and bonus entries as the evening run (shared `portfolio_run.book_actions`), so a valid sale after a split isn't reported as an oversell.
  - LEDGER_INVALID carries the subject LEDGER or HOLDINGS, so the per-(rule, subject) cooldown can't let one swallow the other.
  - An edge-triggered alert is remembered only once it's delivered.

## 8. Phase 3: research (about 95 h). Needs the Kite backfill, which is approved. It can overlap with Phase 2.

**WP 3.5 status, 2026-11-23: harness built, and inactive by design** (`pi.research.harness`, `loader`, `splits`, `lockbox`).
- **`run_trial` refuses to run** unless:
  - `gate_spec.yaml` is registered (you set `registered_at`);
  - the spec's hash matches the first trial on the current lockbox;
  - an unused lockbox is sealed;
  - the trial log verifies.
- **None of those is true today, so no trial can run.** Before Phase 3:
  1. add `auc_ci_lower_gt: 0.5`;
  2. freeze the spec by setting `registered_at`;
  3. run the backfill (WP 3.1), which seals the lockbox.
- **Trial log** (`data/research.duckdb`, never `pi.duckdb`):
  - a `started` row is committed before the evaluation runs;
  - every started row counts, including failures;
  - it records the config hash, spec hash, feature-set version, data window, git SHA, a dirty flag and a hash of the diff;
  - it's append-only and hash-chained. `verify_chain` detects edited or deleted rows. Removing the newest rows can't be detected from inside the file, so it's a guard rail, not a vault.
- **Lockbox = date cutoff plus sealed copy.**
  - The research loader never returns a row on or after the lockbox start.
  - It reads data as known on the day before the lockbox, so later corrections can't leak in.
  - It allows only sample dates whose whole label window ends before the lockbox.
  - A new import contract stops `pi.model` importing `pi.store`, and a source scan keeps `research/` scripts off it too.
- **Walk-forward folds:** counted in trading-day indices. A training sample j is used only if `j + 1 + purge + embargo <= first test day`. Purge and embargo come from the spec, and the spec now requires purge ≥ label horizon.

| WP | Builds | Tests | Depends on |
|---|---|---|---|
| 3.1 | **Backfill loader** from Kite Connect, using one paid month on a data-only Zerodha account:<br>• **Spike (2 h):** do Kite's daily candles already include split and bonus adjustments? If yes, store them with `price_basis = adjusted` and skip the read-time adjustment for those rows. Dividends always come from `corp_actions`.<br>• download the full daily history of all current NIFTY 500 names, plus your holdings, within the month<br>• `known_at_synthetic = true` on every row<br>• the survivorship gap is recorded in the gate report<br>• **the lockbox is sealed on load:** the most recent ~2 years go to `data/lockbox/`, and their hash goes into `system_state` | The research loader refuses lockbox dates. The seal hash is stable. | 1.3, Zerodha account |
| 3.2 | **Spike (4 h):** how much work a point-in-time NIFTY 500 membership history takes to build from circulars. Then build it. | Membership on a historical date matches the circular | 2.1 |
| 3.3 | Feature set v1 (§5 of the architecture: trend, momentum, distance from the 52-week high, volatility, delivery), versioned | Perturbing future rows leaves the features for D unchanged | 1.6, 2.2 |
| 3.4 | **Labels:**<br>• total return from the D+1 open to 60 trading days later, against the cross-sectional median<br>• the delisting rule and the `close_regime` flag<br>• **Spike (1 h):** confirm the Closing Auction Session date | Hand-worked labels across a dividend, a split and a delisting | 3.2, 3.3 |
| 3.5 | **Harness:**<br>• `pi.research.run_trial()` writes to `trials` before returning anything; `trials` is append-only<br>• `gate_spec.yaml` is hashed and logged with each trial<br>• walk-forward on an expanding window, with purging and an embargo | No code path returns metrics without a trial row. Deleting a trial fails. | 0.5, 3.4 |
| 3.6 | **Models:**<br>• a linear 3-factor baseline against LightGBM<br>• Platt calibration<br>• the decile edge table against the beta-adjusted ETF | AUC above 0.57 fails the build (the leakage alarm). The baseline is always reported alongside. | 3.5 |
| 3.7 | **Gate:**<br>• `pi gate evaluate` is run by **you** and reads the lockbox exactly once<br>• the verdict is recorded in `system_state` | A second lockbox read is refused. The verdict and spec hash are stored. | 3.6 |

**Exit (§17):** the gate verdict is recorded. **FAILED is a valid outcome.** It means Phase 4 is skipped and the system stays as it is: ledger, tax, analyser and alerts, with HOLD or the ETF as the default. That is the most likely result, given that a realistic AUC is about 0.52–0.56.

---

## 9. Phase 4: paper decisions (about 42 h, then a 3-month wait). Only if the gate verdict is PAPER.

| WP | Builds | Tests | Depends on |
|---|---|---|---|
| 4.1 | A month-end book of predictions for the whole universe (ADR-0015), in `predictions` | Covers every universe member as of D | 3.7 |
| 4.2 | **Decide:**<br>• HOLD, REVIEW, TRIM, ADD and AVOID rules<br>• `expected_edge_inr` against `hurdle_inr`<br>• minimum sell of ₹5,000 or the whole holding, at most one TRIM per quarter, and a 30-day cooldown (ADR-0006)<br>• the screen shows tax and cost, never the purchase price | One test per rule. Nothing is ever emitted that `guard` would reject. | 4.1, 1.13, 1.10 |
| 4.3 | `user_actions`, and `pi replay <suggestion_id>` | Replay reproduces the suggestion byte for byte | 4.2 |
| 4.4 | **Evaluate:**<br>• resolve each prediction and attribute the result (market, sector, residual)<br>• classify misses in code<br>• calibration and Brier-skill CI using HAC or a month-block bootstrap<br>• PSI drift, and the monthly report | Hand-worked attribution cases. Each miss class is reachable. | 4.1 |

**Exit (§17):** 3 months with no pipeline bugs, then your approval → VISIBLE.

## 10. Phase 5 and 6

- **Phase 5 (about 10 h):** template explanations, plus a validator that checks every number in an explanation against the suggestion's data. An LLM stays off by default (ADR-0009).
- **Phase 6:** optional, after one year of ledger history (R9).

---

## 11. Dependencies, added per phase

| Phase | Runtime | Dev |
|---|---|---|
| 0 | pydantic, pyyaml, typer | pytest, hypothesis, ruff, import-linter |
| 1 | polars, duckdb, pyarrow (WP 1.2–1.3); keyring, httpx (WP 1.5) | — |
| 2 | streamlit, scikit-learn (Ledoit-Wolf) | — |
| 3 | lightgbm, statsmodels (HAC, Diebold-Mariano), kiteconnect (backfill only) | — |

**Pinning:** every version is pinned in `uv.lock`. A dependency upgrade is its own commit, so `git_sha` captures it.

## 12. Rough totals

| Phase | Focused hours | Fixed wait |
|---|---|---|
| 0 | ~16 | — |
| 1a | ~44 | — |
| 1b | ~95 | runs during the 60-day count |
| 2 | ~62 | 20 trading days |
| 3 | ~95 | — |
| 4 | ~42 | 3 months |
| 5 | ~10 | — |
| **Total** | **~365** | |

**Example timeline at 8 focused hours a week** (an assumption):
- Phase 0 and 1a take about 8 weeks.
- The 60-day count (about 13 weeks) mostly covers the 1b work (about 12 weeks).
- Phase 2 and 3 take about 20 more weeks.
- If the gate passes, 3 months of paper trading follow.

That puts first visible suggestions about **12–14 months** away. The ledger, tax and alerts, which are the most useful parts, arrive within about **5 months**.

## 13. Risks specific to the build

| Risk | Mitigation |
|---|---|
| You skip days of dropping files in, so the 60-day count keeps resetting | A 🔴 DATA alert every evening when a file is missing. Days can be filled in later. |
| A coding agent tunes the model against the backtest | WP 0.5 comes before any research code; the trial wrapper; the lockbox; only you run `pi gate evaluate` |
| Golden files are missing, so parsers are "done" on guesses | §3 checklist. A WP isn't done without its fixture. |
| Phase 3 effort sunk, then the gate fails | Expected and acceptable. Phases 1–2 are worth having on their own. |
| Scope creep into the model before the ledger is correct | Phase order is enforced: the Phase 1 exit criteria come first |
