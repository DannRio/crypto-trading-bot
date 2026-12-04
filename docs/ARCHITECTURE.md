# Architecture and invariants

The rebuild separates market decisions, portfolio admission, simulation and real execution. The application supports one explicitly defined venue scope: KuCoin Classic USDT linear perpetuals with isolated margin and one-way positions. Venue transport and order parsing live in the adapter; signals and risk calculations use shared domain objects. New exchange support would require a separately verified adapter and execution policy, not a spot-symbol substitution.

## Data and execution boundaries

```mermaid
flowchart TD
    A["Closed futures data and quotes"] --> B["Signals and risk plans"]
    B --> C["Paper runtime"]
    B --> D["Explicit live runner"]
    C <--> E["Namespaced SQLite journal"]
    D <--> E
```

The diagram shows the decision and persistence boundaries. Both execution paths use the native KuCoin data adapter. Only the explicitly commissioned live path can construct a mutation-enabled authenticated client and consume a one-use order permit. The browser/API path instantiates a public client and a paper broker. It exposes no live-order routes.

| Module | Responsibility and boundary |
|---|---|
| `domain.py` | Decimal monetary values, contracts, quotes, signals, plans, risk snapshots, stable serialization/fingerprints. |
| `config.py` | Strict supported-scope and finite/range validation; configuration fingerprint and immutable account policy inputs. |
| `kucoin.py` | Fixed Classic Futures origin, signing, bounded read retries, quota pacing, timestamp normalization, paging, contract/data validation, explicitly gated mutations. |
| `signals.py` | Completed-candle trend context and event setups, structural invalidation, stable event identities and human-readable rejection reasons. |
| `risk.py` | Contract-lot sizing and tick rounding, fees/slippage, mark/spread/liquidity gates, margin/exposure/stop-risk limits and expiring plans. |
| `paper.py` | Later-quote hypothetical fills, mark-triggered stops, executable exits, reserved margin, atomic P&L/fees/funding, gap and loss latches. |
| `storage.py` | Schema-versioned SQLite journal, account namespaces, OS writer lease, idempotent transitions, bounded diagnostics, verified online backups. |
| `service.py` | One serial paper worker; management precedes admission, pauses cancel pending plans, commands queue separately from HTTP handling. |
| `api.py` and `web/` | Local paper workstation, protected mutation routes, isolated research jobs and read-only status presentation. |
| `history.py`, `backtest.py`, `research.py` | Checksummed histories, chronological research, cost/funding provenance and reproducible reports with explicit limitations. |
| `execution.py` | Exact-plan staging/arming, durable order intents, IOC entry, native exits, original-ID reconciliation and attributable emergency closes. |
| `live.py` | Explicit session authorization, one-position orchestration, management-first polling, durable equity checkpoints, time exits, shutdown and manual recovery. |

## 1. A signal is a hypothesis; a plan is an admission decision

A signal describes a completed-data event, direction, entry reference, stop, target, expiry and diagnostic reasons. It is not a probability of profit. A plan adds the current executable quote, contract units, rounded prices, capital limits and estimated transaction costs. Neither object asserts that the trade has filled or that a tested edge exists.

Signal IDs represent the setup event. Plan IDs additionally capture the reviewed configuration, price/size and decision time. Entry consumes the signal's identity at the execution boundary. A restart, repeated scan or new plan fingerprint cannot turn the same consumed event into another entry.

Multi-timeframe inputs use completed bars only. Open-bar values, missing intervals, inconsistent duplicates, bad timestamps and invalid OHLC geometry cannot silently become valid decision data. Warmup history is separate from the evaluation interval. Venue metadata and public funding forecasts are screening inputs; a forecast is not a realized ledger settlement.

Workflow timestamps share a venue-corrected clock. Scans refresh their signal decision time after data retrieval and their plan time after quote retrieval. An explicit historical `at_ms` remains fixed for deterministic as-of evaluation. The paper worker refreshes the correction when scanning or managing exposure, then supplies a cached clock to broker/status reads; a paused, flat startup has no time-sync request. The live runner shares its corrected clock with its scanner and execution permits. Clock failures prevent admission rather than accepting future or stale quotes as fresh.

## 2. Contract and cost arithmetic

For the supported linear contract:

```text
base quantity = integer contracts × contract multiplier
notional      = base quantity × execution price
initial margin reserve = notional / chosen leverage
gross price P&L = direction sign × base quantity × (exit price − entry price)
```

Quantity rounds down to the venue lot increment. A risk budget below one lot is rejected. Entry/stop/target precision respects the tick. The fee assumption is the effective conservative fee for the plan and is frozen into a paper position for both sides of its trade. Live preflight also checks the actual authenticated fee tier and rejects a plan whose reviewed cost budget is no longer adequate.

Paper opening reserves margin and subtracts the entry fee; it does not subtract full contract notional from cash. On close it releases the position reserve and books gross P&L less exit fee. Entry fees and previously settled funding are not charged again. Late-delivered actual funding can update the correct historical trade exactly once using a stable settlement identity.

Equity includes observed unrealized P&L. Open paper risk therefore measures loss from current marked equity to the adverse stop fill, including its unpaid exit fee. The stored original trade risk remains the denominator for its R multiple. This prevents accrued unrealized profit from disguising how much current equity can be lost before the stop.

The margin-reserve screen is not an exact liquidation model. The live coordinator inspects the actual reported liquidation price before trusting protection. Gaps, funding, fee changes, venue failures and slippage can still cause losses beyond the intended stop budget.

## 3. Persistence and process ownership

One SQLite database contains explicit `paper` and `live` namespaces. A namespace is never inferred from a UI toggle. An OS lock permits one writer process per database/account; another writer fails rather than silently competing. Read-only status opens do not create a directory, database, schema or account. Local filesystems with functioning locks are required.

SQLite uses WAL mode and full synchronous commits. Account, pending plan, position, trade, signal identity and event changes occur inside transactions. State and lifecycle events can be committed atomically through `Journal.transition`. A database exception fences the writer until it is reopened and reconciled; code does not continue after an ambiguous persistence outcome.

An existing unrelated or unsupported schema is rejected. Legacy spot/paper records are not imported as futures fills. The previous application and its data are a separate historical artifact.

Events have bounded payloads and identities. High-frequency scans, heartbeat/quote diagnostics and recurring data failures retain a bounded recent window. Unchanged live protection observations refresh status timestamps without duplicating financial transitions. Financial histories and consumed event identities remain durable; deleting them would undermine idempotence and order attribution.

Online backups use SQLite's backup API so committed WAL content is included. Before publishing a snapshot the code verifies integrity, schema and account presence, closes the destination connection, flushes the file and atomically renames it. It returns a streaming SHA-256 receipt. Backup consistency does not establish that restoring an older live snapshot is safe relative to subsequent venue activity.

## 4. Paper management is an honest sampled simulation

Submitting a plan reserves its risk, margin and capacity. A fill requires a fresh executable quote observed strictly after submission and before expiry. Price, stop geometry, top-of-book capacity, spread, cost and current account limits are checked again at that moment. A failed attempt is canceled and its signal stays consumed. There is no pyramiding into an existing symbol.

Each management transaction handles existing exits before pending entries. Halting admissions does not disable exits. A stop observed beyond its level closes at the observed executable side with adverse slippage, not at an invented ideal stop price. Missing or late position observations persist a reconciliation requirement. Later outcomes retain the monitoring-gap flag even after an operator acknowledges the gap.

Status identifies stale mark coverage. Displayed last-known equity is not presented as a continuously observed account. Flat accounts do not receive false gap halts simply because a lengthy scan occurred. Funding coverage is marked unverified unless a separate complete provenance process establishes it; the live-data paper service does not fill missing settlements with the next advertised rate.

## 5. Live order state is distinct from account state

The coordinator persists an intent and deterministic client ID before making a remote mutation. A network acknowledgement is neither a fill nor proof of protection. Entry uses an IOC limit at the reviewed price. Its terminal cumulative fill quantity must be reconciled with the account before protective quantities are chosen.

| Lifecycle family | Meaning |
|---|---|
| `STAGED`, `ARMED` | Local reviewed plan/permit; an unused prior-process permit is disarmed on runner startup. |
| `ENTRY_PENDING`, `ENTRY_CONFIRMED`, `PROTECTING` | Entry or protection work is in progress; another entry is prohibited. |
| `PROTECTED`, `PROTECTED_STOP_ONLY` | Attributable live exposure remains; protection was checked at the latest observation. |
| `UNKNOWN`, `HALTED`, `EXITING`, `FLAT_PENDING_CLEANUP` | Further reconciliation is required; a timeout is never resolved by repeating an entry. |
| `FLAT`, `NO_FILL`, `REJECTED` | A terminal lifecycle; an independent persistent account halt can still block another plan. |

Native stop and target orders are separate reduce-only market orders triggered by mark price. The adapter does not claim atomic OCO. Once an owned exit fills, sibling cleanup acts only on the bot's own persisted IDs. Exact attribution requires current position quantity to equal confirmed entry fills less confirmed owned exit fills. Unexplained manual reductions, same-direction additions or missing exit evidence block automatic closing by guesswork.

A stop installation/verification failure permits one durable reduce-only emergency-close intent only for attributable exposure. If its outcome is unknown, the coordinator reconciles that same identity; it does not create an unbounded sequence of closes. The position can nevertheless remain exposed during networking or exchange failures. The design records uncertainty and restricts further risk rather than claiming a local process can guarantee venue execution.

## 6. Live session, limits and recovery

Each meaningful execution transition retains the complete lifecycle snapshot in its financial audit event. The first `FLAT`, `NO_FILL` or `REJECTED` terminal snapshot is archived per plan, atomically with the active state and event. Archives are write-once, survive subsequent plans and support stable pagination. They preserve original contract rules and native identifiers; they do not claim that cumulative order observations independently establish paid fees, funding or per-trade net profit.

`LiveRunner` requires an exclusive live writer lease. A new-entry session additionally requires explicit credentials, a mutation-enabled client and the exact acknowledgement. Watch mode never admits entries; optional safety writes require their own acknowledgement. The GUI has no route into this mechanism.

Reconciliation occurs before account observation or candidate analysis. The runner holds at most one live position, starts only from a globally flat/no-order account, and rechecks actual account/quote/fee data in the coordinator immediately before sending an entry. It records live account equity, daily start and peak through flat periods and restarts. UTC day boundaries match paper accounting. A persistent halt never automatically clears because data reappeared, the clock crossed midnight or a new process started.

The original plan's holding deadline is persisted separately from current settings. Restarting with a changed configuration latches admissions while continuing the original protection and deadline. A safe shutdown removes future admissions, performs one final reconciliation and retains verified native exits for a remaining position. No process can perform a time exit while it is stopped.

Explicit recovery performs remote reads only. It requires a resolved flat lifecycle, no global exposure/orders, compatible account settings, the applicable original configuration and current equity within the retained limits. It records the operator's reason and preserves both peak history and consumed IDs. The recovered runner remains stopped; recovery does not authorize a new trading session.

Equity limits are not cash-flow-adjusted. Use a dedicated account without unrelated transfers or manual trading during operation. The release uses REST polling, not a WebSocket order/market stream. Native price protection reduces dependence on the process but does not eliminate network, venue, liquidation or mark/last-price differences.

## 7. Validation and the limits of the implementation

Tests target financial invariants and failure boundaries: multiplier/lot/tick handling, net-cost sizing, later-quote entry, reserved margin, fee/funding accounting, crash-safe state, exactly-once events, writer ownership, persistent halts, partial IOC fills, unknown outcomes, stop failure, exact position attribution, remaining sibling orders, one-position orchestration, native-exit retention and read-only recovery.

Research is a separate evidence-producing process. Its chronological splits and cost sensitivities do not turn a small sample into a proven edge. Missing settlement marks, survivorship from today's listed contracts, uncertain intrabar ordering, trade/mark differences, fee tier changes and real fill friction must remain visible in the resulting report. A functioning execution engine and a profitable strategy are separate claims.

The current release has not been commissioned on the user's authenticated venue account. No live positions were opened during this rebuild. See [OPERATIONS.md](OPERATIONS.md) for the concrete commands, backup/restore rules and deployment checks, and [KUCOIN_API.md](KUCOIN_API.md) for the primary API references and remaining venue uncertainties.
