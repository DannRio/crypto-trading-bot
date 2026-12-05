# KuCoin Futures Workstation

**A complete KuCoin Classic futures application: market signals, reproducible research, a persistent paper portfolio, and an explicitly enabled live runner.** Version 3.0.0 replaces the previous multi-exchange/spot application with one package and one launcher.

The supported market is **USDT-settled linear perpetuals**, using **isolated margin** and **one-way positions**. Both long and short entries are implemented. Exact contract IDs such as `XBTUSDTM`, `ETHUSDTM` and `SOLUSDTM` are used throughout; spot pairs are not accepted as substitutes.

The engineering controls are implemented and tested with synthetic data and simulated venue responses. **A profitable trading edge and real-account execution have not been demonstrated.** The default dashboard operates a paper account and starts with new entries paused. Real orders are available only through a separate, explicit CLI session. Read [operations and commissioning](docs/OPERATIONS.md) before using that capability.

## Start on Windows

Install **64-bit Python 3.12** (3.13 is also included in CI), then open PowerShell in this repository:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -e .
.\.venv\Scripts\python.exe -m kucoin_bot doctor
.\.venv\Scripts\python.exe -m kucoin_bot serve --open-browser
```

Open **http://127.0.0.1:8765**. Environment activation is unnecessary, so PowerShell execution policy does not block these commands. After installation, double-click `start-windows.cmd` for the same launcher.

## Start on macOS or Linux

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -e .
.venv/bin/python -m kucoin_bot doctor
.venv/bin/python -m kucoin_bot serve --open-browser
```

The installed `kucoin-bot` command and `python -m kucoin_bot` are the same application. If your virtual environment is not activated, use its Python executable as above. All examples below assume the correct environment is selected.

### First paper session

1. Open **Market signals** and select **Scan markets**. Inspect the decision, reasons, price levels, estimated costs and validity window for each contract. Scanning while paused does not submit a paper entry.
2. On **Overview**, select **Start paper trading**. The worker manages existing exposure, scans the configured universe, and queues only qualified, affordable entry events. A later fresh quote determines a simulated fill.
3. Use **Pause new entries** to cancel pending simulated entries while continuing management of open positions. **Halt new entries** adds a persistent account halt requiring explicit review.
4. Review **Trade journal**, including fees, exit reasons, and any monitoring-gap flags. **Operations** shows health, recovery controls and verified backups.
5. Use **Research lab** only with a paused, flat paper account. Every historical run gets a separate output directory, with its input data, settings and evidence preserved.

No API key is needed for these workflows. The dashboard client never loads trading credentials and exposes no real-order submission route. The operator interface is local; the default launcher and Compose bind it to loopback.

## What the bot does

| Component | Implemented behavior |
| --- | --- |
| Market discovery | KuCoin contract identity, settlement, linear/inverse distinction, open status, expiry, multiplier, lot, tick, order limits, fees and turnover |
| Strategy | Higher-timeframe trend confirmation plus a fresh 15-minute breakout or pullback/resumption event; symmetric long/short rules |
| Data quality | Closed candles only, explicit timeframe alignment, strict OHLC validation, warmup, gap/staleness detection and immutable historical checksums |
| Admission | Current executable bid/ask, spread, mark divergence, entry drift, visible size, adverse funding gate, contract rounding and portfolio limits |
| Paper account | Futures margin accounting, persistent pending entries/positions/trades, cost-aware fills, mark-triggered exits, signal deduplication and explicit monitoring gaps |
| Live execution | One position at a time, flat-account preflight, price-capped IOC entry, native reduce-only mark-price stop/target, partial-fill reconciliation and stable client IDs |
| Recovery | Exclusive account writer, transactional journal, restart reconciliation, durable halts, ownership checks and verified backups |
| Research | Shared strategy/risk logic, next-open simulation, cost stress, descriptive chronological segments, frozen-entry exit diagnostics and block-bootstrap uncertainty |

`READY` means the specified entry and risk gates passed at the observation time. It is **not a calibrated win probability**. `WATCH` means context is present but the entry event is incomplete; `NO_TRADE` and `BLOCKED` state why no admissible order plan exists. The interface expires stale plans instead of presenting old approvals as current opportunities.

Every scan row displays its reason. A scan with unavailable histories is identified as an analysis failure, not an absence of trading opportunities. **Inspect** shows received/required candle counts and requested boundaries for all timeframes; **Export scan diagnostics** saves the scan and public-data evidence without account balances or credentials. If all contracts are blocked, investigate the common reason before changing strategy thresholds. Scanning more contracts does not guarantee a qualified entry.

The detailed rules and limitations are in [strategy specification](docs/STRATEGY.md), [research guide](docs/RESEARCH.md), and [architecture](docs/ARCHITECTURE.md).

## Default risk policy

| Setting | Default |
| --- | ---: |
| Initial paper equity | 10,000 USDT |
| Risk per entry, including modeled stop costs | 0.25% of equity |
| Aggregate open/pending stop-risk budget | 1% of equity |
| Maximum paper positions, including pending entries | 3 markets |
| Maximum live positions | 1, enforced independently |
| Configured leverage | 3× isolated; configuration caps at 5× |
| Gross notional ceiling | 1.5× equity |
| Margin/cost reserve ceiling | 50% of equity |
| UTC daily equity loss halt | 2% |
| Peak equity drawdown halt | 10% |
| Minimum estimated net reward/risk | 1.5 R |
| Nominal target | 2.5× structural stop distance, subject to room and cost checks |
| Fee floor | 0.06% per side, or higher known contract/account taker fee |
| Modeled adverse slippage | 5 basis points per side |
| Position management polling | 5 seconds |
| Rescan interval | 60 seconds after a completed paper scan |

These limits control admission; they cannot guarantee a maximum realized loss during a gap, unavailable market, exchange failure or liquidation. The reserve screen is not a historical liquidation model. Live preflight also checks the actual account and verifies the post-fill liquidation relationship before retaining the position.

### Configuration and persistent data

`configs/kucoin.json` contains the baseline. With the normal launcher, saved dashboard universe changes are loaded from `data/kucoin/settings.json` on subsequent runs. An explicit global `--config PATH` uses that file instead:

```bash
python -m kucoin_bot --config configs/my-account.json serve
```

The global option goes **before** the subcommand. To start a separate paper experiment:

```bash
python -m kucoin_bot init --path configs/experiment.json --data-dir data/experiment
python -m kucoin_bot --config configs/experiment.json serve --port 8766
```

Edit the new configuration before first use. Risk, cost, strategy and initial-equity policy are frozen for an existing paper account. A new experiment uses a new directory; old trades are not reinterpreted under new assumptions. The dashboard edits only the universe, and only while flat, paused, and free of competing jobs.

Default paths:

```text
data/kucoin/accounts.sqlite3    Paper and live accounts, separately namespaced
data/kucoin/settings.json      Saved workstation configuration
data/kucoin/history/           Checksummed KuCoin futures history
data/kucoin/research/          Unique research runs and frozen inputs
data/kucoin/backups/           Verified database backups
```

The data directory is excluded from Git. It must be on a local filesystem with working OS locks. Use one account writer; do not launch competing live processes or treat copied databases as interchangeable active ledgers.

## Command-line workflows

```bash
# Offline configuration/dependency check
python -m kucoin_bot doctor

# Public API compatibility check; no credentials or orders
python -m kucoin_bot doctor --public

# Supported futures contracts and read-only signals
python -m kucoin_bot markets
python -m kucoin_bot scan --symbol XBTUSDTM --output data/scan.json

# Prepare an exact UTC interval plus required warmup
python -m kucoin_bot history --symbol XBTUSDTM --start 2025-01-01 --end 2026-01-01

# Historical research; a fresh output directory is created automatically
python -m kucoin_bot research --symbol XBTUSDTM --start 2025-01-01 --end 2026-01-01
python -m kucoin_bot research --symbol XBTUSDTM --start 2025-01-01 --end 2026-01-01 --offline

# Read the existing ledger or create a consistent backup
python -m kucoin_bot status
python -m kucoin_bot backup --output data/backups/before-upgrade.sqlite3
```

The standalone `scan` command sizes each candidate against a hypothetical flat paper account; it does not read or mutate live capital. Use the running paper worker or live runner for actual portfolio admission.

History boundaries must align to the largest configured context candle (four hours by default); date-only inputs mean midnight UTC. Missing history is an explicit failure. Funding requires sourced historical settlement marks and an exact-symbol input file; see the [research guide](docs/RESEARCH.md).

### Live operation

The CLI supports authenticated `live preflight`, `live status`, `live run`, `live watch` and `live recover`. This is actual order-capable code, not a simulated exchange switch. `live run` requires process credentials and the exact acknowledgement documented in [operations](docs/OPERATIONS.md).

Preflight requires a supported Classic account, one-way positions, confirmed isolated mode, a globally flat dedicated account and no unrelated orders. It will not silently switch margin/account modes, select UTA endpoints, or touch another trader's position. Eligibility for KuCoin Futures must be verified separately for the real account and jurisdiction.

Native stop and target orders are installed sequentially after entry reconciliation. They are not an atomic bracket. If the original mutation outcome is unknown, the bot reconciles its original client ID; it does not blindly resend an entry. A halt can coexist with continued protection management. The operations guide explains shutdown, safety watch, and recovery.

## Docker

```bash
docker compose up --build -d
```

Open **http://127.0.0.1:8765**. The image runs as an unprivileged user, has a read-only root filesystem in Compose, and stores state in the dedicated `futures-data` volume. It starts a single paused paper workstation and receives no trading credentials.

```bash
docker compose logs --tail=100
docker compose down
```

Do not remove the persistent volume unless you intend to delete its accounts/history. Native live exchange orders are independent of this paper container.

## Verification

```bash
python -m pip install -r requirements-dev.txt -e .
python -m ruff check .
python -m pytest -q
python -m playwright install chromium
python tests/browser_smoke.py
```

The browser integration uses the real dashboard, API, worker and SQLite database with a synthetic venue. Its screenshots are test evidence, not trading performance. CI covers Python 3.12/3.13 on Linux and Windows, browser workflows, and the packaged Docker image. No CI job receives trading credentials or sends a real order.

See [rebuild review and readiness](docs/REBUILD_REVIEW.md) for the corrected issues, proof boundaries and rollout criteria, and [KuCoin API notes](docs/KUCOIN_API.md) for official endpoint references. The [validation record](docs/VALIDATION.md) separates checks actually run from checks requiring a real deployment.

## Migration from the old bot

Use a separate checkout or backup the old source and data before replacing it. The old `trading_bot` modules, multi-venue configuration, spot account semantics and launch aliases are intentionally absent from this replacement. Legacy journals are rejected rather than imported as futures positions. The old source remains in Git history and prior branches; no old paper balance becomes real KuCoin collateral.

A safe rollout starts with installation and public compatibility checks, then historical research and forward paper observations. Account-specific live commissioning is a separate step after those results and failure/recovery procedures have been reviewed. This repository contains a functioning implementation of the trading hypothesis; the evidence needed to adopt that hypothesis is still to be collected.
