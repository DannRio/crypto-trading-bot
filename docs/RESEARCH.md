# Reproducible futures research

**This workflow evaluates a fixed hypothesis; it does not certify profitability.** Code tests verify behavior under controlled fixtures. They are separate from empirical evidence that this strategy earns positive net returns on real KuCoin Futures data.

Implementation: [history.py](../src/kucoin_bot/history.py), [backtest.py](../src/kucoin_bot/backtest.py), [research.py](../src/kucoin_bot/research.py), and [CLI](../src/kucoin_bot/cli.py). The decision rules and default risk settings are in [STRATEGY.md](STRATEGY.md).

## Run a study

Run these commands from the repository with the project environment installed and active. Dates without an offset are interpreted as UTC. `--start` is inclusive and `--end` exclusive; default acquisition boundaries must align with the four-hour context candles. The requested end must be complete. These examples cover calendar 2025, without implying that this period has already been evaluated.

```bash
python -m kucoin_bot history --symbol XBTUSDTM --start 2025-01-01 --end 2026-01-01
python -m kucoin_bot research --symbol XBTUSDTM --start 2025-01-01 --end 2026-01-01
```

`research` normally discovers the current supported contract and prepares/reuses matching history. To repeat from verified cached candles and the saved contract snapshot without network acquisition:

```bash
python -m kucoin_bot research --symbol XBTUSDTM --start 2025-01-01 --end 2026-01-01 --offline
```

To change the destination or supply a separately frozen research configuration, place the global configuration option before the command:

```bash
python -m kucoin_bot --config configs/research.json research --symbol XBTUSDTM --start 2025-01-01 --end 2026-01-01 --offline --output-root reports/kucoin
```

The dashboard permits one research job while its paper account is paused and flat, with no pending entries or queued/active scans. CLI research is separate and does not place orders. Give a study sufficient time: long histories plus five replay passes can be expensive.

## History identity and warmup

Default datasets are 15m, 60m and 240m. Acquisition requests **300 additional candles before the study start for each timeframe**, independently. Every decision later uses the same trailing 300-row window as the scanner. Warmup observations are available information, not trades in the requested performance period.

The cache lives under `data/kucoin/history/kucoin_futures_classic/USDT/<symbol>/<minutes>m/` by default. Each `latest.json` points to an immutable `objects/<sha256>.csv` and records the venue, exact contract ID, settlement, market type, timestamp convention, coverage, row count and instrument snapshot. Writes publish an atomic pointer after the data object; reads verify the checksum and metadata.

Missing bars, duplicate timestamps, gaps, nonfinite values, wrong venue identity, insufficient warmup and truncated confirmation history are errors. The software does not substitute spot candles, change the symbol silently or synthesize empty bars. KuCoin documents a [500-row candle limit and potentially missing no-tick intervals](https://www.kucoin.com/docs-new/rest/futures-trading/market-data/get-klines). The downloader uses conservative 200-slot time windows so a 200-row response cap cannot silently truncate a larger requested window; it leaves genuine missing-data evidence visible. The required 300-candle strategy window is unchanged.

Reusing a complete cache avoids another download. Growing coverage fetches missing ends. A requested range still fails if its necessary data are unavailable. The instrument/fee snapshot is not historical contract-specification reconstruction; current market discovery can also introduce survivorship selection.

## Causal event and fill ordering

1. At each primary candle's open, provide the evaluator only candles whose close timestamp is no later than that instant, including independently aligned context candles.
2. Evaluate only while flat. A new ready event is attempted once; an event rejected for price drift or risk is not retried with hindsight.
3. Use the current open as the earliest modeled entry after the preceding decision close. Apply the same risk planner, contract rounding, adverse entry slippage and fees.
4. Inspect that candle for exits. A known adverse opening gap fills at its opening price before exit slippage. A known opening target gap is conservatively credited only at the target price.
5. When both barriers are touched later within the same candle and their ordering is unknown, choose the stop and flag ambiguity. Never assume the profitable path.
6. Close at the modeled maximum hold or the end of the requested data. Record exit candle windows instead of inventing exact tick timestamps.

The engine handles one market with independent starting equity. Running three symbols independently does not create a shared portfolio backtest. Opposing or overlapping capital demands across markets are not simulated.

## Costs, marks and funding

The baseline uses the greater of configured and contract taker fees, on both sides, plus adverse slippage. The cost-stress pass normally increases effective fees by 50% and doubles slippage; implementation sanity bounds apply and the actual assumptions are written to `summary.csv`. It reruns admission and sizing, so its trades can differ from baseline.

Contract size, tick/lot precision, order limits and leverage metadata come from the [contract endpoint](https://www.kucoin.com/docs-new/rest/futures-trading/market-data/get-all-symbols). Research freezes that snapshot. Today's turnover and funding-rate admission filters are disabled during historical replay; present observations are not treated as past information.

Research uses **trade-price candles as a proxy for live mark-price protective triggers**. KuCoin allows distinct [latest/mark/index trigger types](https://www.kucoin.com/support/26686562304793). Historical mark paths, spreads, order-book participation, queue priority, latency, liquidation, ADL, risk-tier changes and exchange outages are not reconstructed. Recorded drawdown samples entry-timeframe candle closes; intrabar drawdown can be worse. Reported excursion bounds use the full exit candle and can include movement after the modeled exit.

**Funding is omitted unless explicitly supplied.** KuCoin's [public funding history](https://www.kucoin.com/docs-new/rest/futures-trading/funding-fees/get-public-funding-history) supplies contract, signed rate and settlement timestamp, but not the historical settlement mark required by this model. A current mark or the advertised next funding rate is not a substitute.

Provide a JSON object with exactly `symbol` and `events`. `symbol` must match the requested contract, such as `XBTUSDTM`; `events` must be a nonempty array of records with these fields:

| Event field | Required value |
|---|---|
| `timestamp` | Actual settled event time as a nonnegative integer in UTC milliseconds. |
| `rate` | Signed decimal rate for that settlement, preferably a decimal string. |
| `mark_price` | Actual positive historical settlement mark for that contract, preferably a decimal string. |
| `source` | Nonempty provenance identifying the independently obtained settlement mark/event evidence. |

```bash
python -m kucoin_bot research --symbol XBTUSDTM --start 2025-01-01 --end 2026-01-01 --offline --funding data/kucoin/settlements-XBTUSDTM.json
```

The CLI verifies the envelope's contract identity; direct Python callers are responsible for supplying the correct contract's `FundingEvent` objects. Neither route independently verifies the source's truth or proves complete settlement coverage. The manifest retains `funding_completeness_verified: false` even with supplied events.

Funding cash flow is `−direction × contracts × multiplier × settlement_mark × signed_rate`. Existing positions receive settlements at a bar's open before new entries. For an ambiguous intrabar exit or simultaneous timed exit/settlement, charge the possible debit and omit an uncertain credit. A position closed by a known opening gap never incurs a later settlement. Duplicate settlement timestamps are rejected.

## What the study compares

| Pass | Interpretation |
|---|---|
| `baseline` | Fixed policy over the complete requested range. |
| `higher-costs` | Same policy under explicitly increased fee/slippage assumptions, with fresh sizing and admission. |
| `train`, `validation`, `test` | First 60%, next 20%, final 20% of primary bars, if at least 30 bars exist. These are descriptive chronology labels; no parameter fitting occurs. |
| Paired exit diagnostic | Identical baseline entries, sizes and initial stops replayed with full-size 2R / 2.5R / 3R price-distance targets. |

Each chronological segment starts with independent initial equity and no position; positions are closed at its boundary. Earlier candles may provide indicator warmup, but future candles never provide a decision feature. Segment returns therefore do not mechanically compound to the complete-period return.

The paired exit diagnostic excludes funding, permits counterfactual trade overlap and does not compound a feasible portfolio. It helps isolate exit behavior from different entry sets. Follow any promising exit hypothesis with a whole-system replay and fresh validation. The software does not automatically select a winner.

## Uncertainty and untouched evidence

With at least 30 trades, `uncertainty.json` reports a circular moving-block bootstrap of trade-order net R: 2,000 samples, seed 7, and a default block length approximately the square root of trade count. It reports the bootstrap mean's 95% percentile range and the fraction of resampled means no greater than zero. This fraction is **not a calibrated probability that the next trade wins or that the strategy has an edge**.

Below 30 trades, interval/probability fields are null with `INSUFFICIENT_TRADES`. Thirty is only a reporting floor; dependence, tail risk and regime coverage can require much more evidence. The bootstrap conditions on the selected strategy/sample and does not correct repeated model selection, survivorship or future regime change.

A final chronological slice is genuinely untouched only if rules, costs, market selection and acceptance criteria were frozen before its outcomes were inspected. Repeatedly tuning on the same "test" period consumes that evidence. This tool cannot establish the researcher's prior exposure, so it always records `independent_out_of_sample: false` and `validated_profitable: false`.

For stronger evidence, record a hypothesis and acceptance criteria before opening a genuinely reserved period, retain every attempted study, examine sensitivity without choosing a single sharp optimum, and then collect forward paper observations. A later authorized live pilot addresses execution differences; its existence alone does not establish positive expectancy.

## Output directory and artifact map

Every invocation creates a new UTC timestamp plus random identifier under `data/kucoin/research/` or `--output-root`. Existing runs are not overwritten. The returned `path` identifies the exact run. Keep the complete directory with the matching source revision and environment.

| Artifact | Contents |
|---|---|
| `manifest.json` | RUNNING/COMPLETE/FAILED state, dates, full settings/hash, instrument/hash, input hashes/ranges, Python/dependency versions, Git revision/dirty state, source-file hashes and evidence limitations. |
| `input-15m.csv`, `input-60m.csv`, `input-240m.csv` | Exact supplied candle snapshots, including warmup; names follow configured timeframes. |
| `funding-events.json` | Exact supplied events when funding was provided. |
| `summary.csv` | Each whole-system pass, trade counts, returns, close-sampled drawdown, fees, funding, R statistics and actual cost assumptions. |
| `<pass>-trades.csv` | Contract counts, fills, planned risk, gross/net PnL, fees/funding, exit reasons/windows and ambiguity flags. Empty if there were no trades. |
| `<pass>-equity.csv` | Candle-close marked equity, cash and open-position count. |
| `<pass>-diagnostics.json` | Signal states, admission rejections, ambiguity/funding coverage, direction breakdown and modeling assumptions. |
| `chronological.json` | Segment boundaries/results and explicit reset, warmup and independence disclosures. |
| `uncertainty.json` | Exploratory block-bootstrap output or insufficient-trade status. |
| `paired-exit-diagnostic.csv`, `paired-exit-notes.json` | Frozen-entry exit comparisons and their non-portfolio limitations. |

## Read results in this order

First check completion, input identity/coverage and execution assumptions. Then inspect trade count, cost/funding coverage, net expectancy, drawdown, chronology, ambiguity and rejection reasons. Check whether returns depend on a few outliers or one side/regime. Zero trades may mean a quiet sample or restrictive/invalid data; inspect diagnostics before relaxing rules. A failed run or a profitable report with important omitted costs is evidence to investigate, not a deployment approval.
