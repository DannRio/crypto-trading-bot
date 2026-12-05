# KuCoin Futures integration and commissioning boundary

API research checked December 4, 2026. This document describes this repository's implemented adapter and execution coordinator. Mock tests verify software behavior; they do not establish live exchange compatibility, actual fill quality, strategy profitability, or venue eligibility.

## Supported scope

The native adapter uses **KuCoin Classic Futures**, with a fixed `https://api-futures.kucoin.com` REST origin. It deliberately supports open **USDT-settled linear perpetuals**, **one-way positions** (`positionMode=0`, `positionSide=BOTH`) and **isolated margin**. Spot, inverse contracts, delivery futures, hedge mode, cross margin and UTA are outside this implementation. The strategy/research/risk modules operate on domain objects; venue-specific signing, parsing and contract mechanics stay in the adapter.

KuCoin now documents separate Classic and Unified Trading Account API families. A deployment must confirm its account family and regional permission. The code does not migrate an account, switch position/margin modes, enable automatic margin top-ups, transfer funds, or request withdrawal permission. A dedicated futures account/subaccount is strongly recommended: exact attribution is impossible if a user or another program simultaneously trades the same contract.

The documented margin-mode endpoint queries a per-symbol setting. Its reference does not state an open-position prerequisite or guarantee a default for a never-used symbol. An absent or non-isolated result blocks entry; setup must be verified explicitly.

Sources: [API introduction/domain table](https://www.kucoin.com/docs-new), [API changelog](https://www.kucoin.com/docs-new/change-log), [position mode](https://www.kucoin.com/docs-new/rest/futures-trading/positions/get-position-mode), [margin mode](https://www.kucoin.com/docs-new/rest/futures-trading/positions/get-margin-mode).

## Public contract and data handling

| REST operation | Endpoint | Implemented behavior |
|---|---|---|
| Contract discovery | `GET /api/v1/contracts/active` | Filters open, non-inverse, unexpired USDT quote/settlement contracts. Reads multiplier, integer lot, tick, order limits, leverage limit, maintenance margin, declared fees, turnover, funding metadata. |
| Exchange time | `GET /api/v1/timestamp` | Bounds synchronization round trip to two seconds and local offset to 30 seconds. Private signing refreshes synchronization at most once per minute. |
| Executable quote | `GET /api/v1/ticker` | Uses best bid/ask and displayed contract sizes; explicitly converts `ts` nanoseconds to milliseconds. |
| Mark price | `GET /api/v1/mark-price/{symbol}/current` | Fetches mark separately for each quote. Quote freshness uses the older of ticker and mark timestamps, never the HTTP receive time. |
| Candles | `GET /api/v1/kline/query` | Uses minute granularity and millisecond ranges. Downloads conservative windows of at most 200 candle slots, sorts, checks OHLC geometry, deduplicates consistently, removes still-open bars. The current Classic documentation states a 500-row upper bound; smaller requests also work when responses are capped at 200. |
| Public funding | `GET /api/v1/contract/funding-rates` | Returns actual event timestamps and signed rates. It does **not** provide a historical mark price or fabricate one. |

**Contract size is not coin size.** `base_quantity = contracts × multiplier`. For a linear contract, `notional_USDT = contracts × multiplier × price`, and directional price P&L is `sign × contracts × multiplier × (exit − entry)`. Use Decimal for monetary arithmetic and floor contract size to the lot increment. Reject budgets smaller than one lot. Price values must lie on the contract's tick grid.

KuCoin's own `XBTUSDTM` example has `isQuanto=true` and `isInverse=false`. Filtering out every quanto-labelled contract would accidentally discard the intended USDT market. The implementation uses settlement currency, quote currency, inverse flag, expiry and trading status instead.

REST futures candle rows are `[timestamp_ms, open, high, low, close, volume, turnover]`. KuCoin explicitly says intervals with no ticks may be absent. The adapter leaves gaps visible; research and signal validation must reject incomplete required history. It never forward-fills candles or marks an incomplete current candle final.

Classic futures WebSocket candle messages use a different ordering (`open, close, high, low`) and seconds for the candle start. KuCoin's current documentation labels that channel's volume incorrect. This rebuild uses REST for decision candles and their volume. Do not introduce a shared REST/WebSocket candle parser or substitute streamed volume without a verified schema change.

Funding intervals can vary. Read current funding interval metadata; do not assume every contract always settles every eight hours. Public funding returns `{symbol, timepoint, fundingRate}`. Backtesting with exact funding needs the settlement mark/notional as well as the event rate. An omitted funding series must remain an explicit limitation of the report.

Sources: [contract metadata](https://www.kucoin.com/docs-new/rest/futures-trading/market-data/get-all-symbols), [ticker](https://www.kucoin.com/docs-new/rest/futures-trading/market-data/get-ticker), [mark price](https://www.kucoin.com/docs-new/rest/futures-trading/market-data/get-mark-price), [REST candles](https://www.kucoin.com/docs-new/rest/futures-trading/market-data/get-klines), [WebSocket candles](https://www.kucoin.com/en-au/docs-new/3470086w0), [public funding history](https://www.kucoin.com/docs-new/rest/futures-trading/funding-fees/get-public-funding-history).

## Authentication, throttling and read failures

Credentials are read from `KUCOIN_API_KEY`, `KUCOIN_API_SECRET` and `KUCOIN_API_PASSPHRASE`. They are not configuration-file fields, dashboard input fields, journal values or log messages. Credentials' representation is redacted. The adapter uses API-key version 2.

For a private request, the signature is base64(HMAC-SHA256(secret, timestamp + uppercase HTTP method + endpoint-with-query + exact-body)). The transmitted compact JSON body is exactly the string that was signed. Query values are signed in the unencoded form specified by KuCoin, while the actual URL is encoded. The version-2 passphrase header is itself HMAC-SHA256(secret, passphrase), base64 encoded. Redirects are disabled to keep private headers on the fixed exchange origin.

KuCoin error `400002` means its timestamp is over five seconds from exchange time. Correct system time when synchronization fails rather than widening a signature tolerance. Authentication/permission/parameter errors are not retried.

A process-wide weighted limiter paces requests and respects `gw-ratelimit-remaining` and `gw-ratelimit-reset`. Bounded read retries handle transport failures and transient errors. Responses requesting a cooldown longer than 30 seconds fail the current cycle instead of blocking indefinitely. Shared-IP or multi-host installations require one gateway or a distributed limiter; the in-process limiter is not a distributed quota coordinator.

The current Classic rate-limit document contains both one-second wording and a 30-second VIP quota table. The implementation therefore does not pretend one fixed window is a reliable contract. Server reset headers take precedence. HTTP 429 / exchange `429000` and server overload can also occur without quota headers.

Sources: [authentication](https://www.kucoin.com/docs-new/authentication), [Classic rate limits](https://www.kucoin.com/docs-new/rate-limit-rule-classic), [Futures errors](https://www.kucoin.com/docs-new/error-code/futures).

## Order lifecycle and native protection

`KucoinClient` starts with `allow_mutations=False`. The local `ExecutionCoordinator` adds a durable second gate: an exact staged plan, its fingerprint, a matching configuration hash, a one-use permit and a maximum five-minute permit lifetime. A commissioned autonomous runner may issue exact-plan permits only within an explicit locally authorized live session. A dashboard or paper scan cannot arm the account.

Before admission the coordinator reads account equity/free margin, actual fee rate, current position and margin modes, all active orders and stop orders, fresh contract rules, fresh bid/ask/mark and current positions. First-live scope admits one position at a time from a globally flat account without existing orders. Mode mismatch, stale data, changed precision, other exposure, excessive effective fees, loss limits or inadequate liquidity blocks entry. Daily risk boundaries use **UTC** consistently and the equity checkpoint survives restarts.

The entry is a **limit IOC** at the approved plan's price. `make_plan` has already reserved adverse slippage; execution does not add a second price allowance. This deliberately accepts no-fill/partial-fill outcomes. The remaining entry is canceled and reconciled to a terminal order before installing exit quantities for the confirmed fill.

An order intent and stable `clientOid` are committed locally **before** transmission. The ID is derived from plan and role. ACK is not a fill. HTTP timeout, lost acknowledgement, server error or duplicate-client-ID response becomes `UNKNOWN`; the adapter does not retransmit that mutation. Reads by the original ID establish whether it exists. A single not-found result does not justify another entry or a new ID.

Protective exits use `POST /api/v1/orders` with `reduceOnly=true`, `type=market`, `stopPriceType=MP`, and explicit rounded stop price and contract size. Long stop: `stop=down`; long target: `stop=up`; reversed for shorts. In KuCoin's field vocabulary **TP means trade price**, not take-profit. The code uses **MP**, mark-price triggers. This means the production trigger source differs from ordinary trade-price OHLC; research results are not an exact mark-trigger fill simulation unless matching mark data are supplied.

Protection is sequential, **not atomic/OCO**. After terminal entry, a native stop and native target are submitted and independently verified. The actual liquidation level must remain beyond the planned stop. Stop failure or missing verification halts admissions and attempts one reduce-only emergency close for a position positively attributed to that plan. Attribution requires the current position to equal original entry fills minus all observed owned exit fills; a smaller same-direction position alone is insufficient evidence. Unknown exit histories or unexplained manual position changes prevent an automatic close. A target failure retains a verified stop and halts admissions. Emergency-close uncertainty is also persisted; it never causes an unbounded repeat-close loop. Exit orders are reduce-only so a surviving sibling cannot open a reverse position. Once flat is confirmed, cleanup cancels only this journal's own sibling IDs.

The process can still be exposed between an entry fill and installation of a native stop. Network failure, venue malfunction, liquidation, price gaps and partial liquidity can defeat the intended stop price. A native stop is a risk-control instruction, not a loss guarantee. The implementation does not claim zero exposure during outages.

KuCoin currently documents 100 active limit orders and 200 stop orders per contract/account. The implemented single-position scope is far below those limits. Hidden/iceberg/visible-size order options were removed in the current API changelog and are rejected by the adapter.

Sources: [add order](https://www.kucoin.com/docs-new/rest/futures-trading/orders/add-order), [take-profit/stop-loss endpoint](https://www.kucoin.com/docs-new/rest/futures-trading/orders/add-take-profit-and-stop-loss-order), [order types/reduce-only behavior](https://www.kucoin.com/support/26686562304793), [cancel by client ID](https://www.kucoin.com/docs-new/rest/futures-trading/orders/cancel-order-by-clientoid), [changelog](https://www.kucoin.com/docs-new/change-log).

## Reconciliation interface

| Method | Effect |
|---|---|
| `stage(plan, instrument)` | Persists an exact reviewed plan. No exchange writes. |
| `arm(plan_id, expires_ms, acknowledgement=...)` | Persists a one-plan permit. No exchange writes. |
| `preflight(plan, instrument)` | Reads exchange state and returns `ready`, `reasons`, account and cost/quote evidence. No exchange writes. |
| `execute(plan, instrument)` | Consumes the matching permit and executes one IOC entry plus protection. |
| `reconcile(..., allow_safety_writes=False)` | Reads original IDs and positions, updates local lifecycle, latches anomalies. No exchange writes. |
| `reconcile(..., allow_safety_writes=True)` | May cancel an owned entry remainder, install a missing first native stop, reduce-only flatten attributable unprotected exposure, or clean owned stale exits. Never retransmits an entry. |
| `close_position(reason, ...)` | Uses one durable reduce-only close intent for an attributable position, then reconciles owned exits. |
| `disarm()` | Removes a staged permit. It cannot erase unresolved orders or exposure. |

Terminal lifecycle states are `FLAT`, `NO_FILL`, `REJECTED`; the journal account may still be halted and must not be automatically resumed. `PROTECTED` and `PROTECTED_STOP_ONLY` carry exposure. `UNKNOWN`, `HALTED`, `ENTRY_PENDING`, `PROTECTING`, `EXITING` and `FLAT_PENDING_CLEANUP` require further reconciliation before another entry.

Private endpoints used include `/api/v1/account-overview`, `/api/v1/positions`, `/api/v2/position`, `/api/v2/position/getPositionMode`, `/api/v2/position/getMarginMode`, `/api/v1/trade-fees`, `/api/v1/orders`, `/api/v1/stopOrders`, `/api/v1/fills` and `/api/v1/orders/byClientOid`. The v2 position endpoint returns an **array** even for a single symbol, with decimal values commonly encoded as strings. Order and fill list pagination must complete; duplicate IDs across pages trigger a fresh reconciliation rather than silently dropping rows.

Repeated unchanged protection polls update the local observation timestamp without creating another financial transition event. Actual lifecycle, order, quantity and halt changes remain durable audit events.

Every meaningful execution transition carries the complete execution snapshot in its audit payload: original plan, contract metadata, submitted order bodies, client IDs, acknowledged native IDs, cumulative fill observations and lifecycle state. The first terminal `FLAT`, `NO_FILL` or `REJECTED` snapshot is also retained under `execution:archive:<plan_id>`. Creating that archive, replacing the active record and recording the financial event happen in one database transaction. The archive is write-once through the journal API; a later plan cannot overwrite it or reuse its completed plan ID. Regular backups preserve both archive and event history.

Read historical terminal plans with `journal.execution_history(limit=100, before=None)`. The result is `{items, next_cursor}`; each item contains `plan_id`, `archived_ms` and the full `execution` snapshot. Pass `next_cursor` back as `before` to read older records. The timestamp/plan-ID pair provides stable ordering when several plans complete at the same timestamp. The active unresolved plan remains available separately through `coordinator.status()`.

This archive records cumulative fill quantities and average prices returned by order lookups. It is **not a verified net live P&L report**: individual fill fee/tax attribution, actual funding settlements and external account cash flows have not been reconciled into per-trade accounting. Account-equity changes must not be presented as a strategy return without that attribution.

The client-ID order lookup currently limits filled/canceled history to seven days. Keep the durable local ledger and backups. A lookup's retention window must never be treated as evidence that an old order never existed. Cancel acknowledgement also does not establish zero remaining fills; query the terminal order and position.

Sources: [account overview](https://www.kucoin.com/docs-new/rest/account-info/account-funding/get-account-futures), [position details](https://www.kucoin.com/docs-new/rest/futures-trading/positions/get-position-details), [position list](https://www.kucoin.com/docs-new/rest/futures-trading/positions/get-position-list), [actual fee](https://www.kucoin.com/en-au/docs-new/rest/account-info/trade-fee/get-actual-fee-futures), [lookup by client ID](https://www.kucoin.com/docs-new/rest/futures-trading/get-stop-order-by-clientoid), [untriggered stop list](https://www.kucoin.com/docs-new/rest/futures-trading/orders/get-stop-order-list).

## Streaming and current implementation boundary

This release uses bounded REST polling; it does not ship a falsely advertised streaming engine. Native stop and target orders remain on KuCoin when the process stops. Process-side time exits, signal exits, reconciliation and alerts require the process and network to be running.

A later Classic WebSocket implementation must obtain the futures token from `/api/v1/bullet-public` or the authenticated private-token endpoint, use the returned server and heartbeat timings, wait for `welcome`, acknowledge subscriptions, and send KuCoin JSON ping messages. Tokens last 24 hours and connections can be deliberately disconnected by the exchange. Reconnect must renew credentials/tokens as required, restore subscriptions and reconcile gaps through REST before new entries. Deduplicate trade IDs; cumulative filled quantities are not incremental fills. Do not mix Classic and UTA tokens, topics or schemas.

Sources: [Futures public token](https://www.kucoin.com/docs-new/websocket-api/base-info/get-public-token-futures), [WebSocket introduction](https://www.kucoin.com/docs-new/websocket-api/base-info/introduction), [private orders stream](https://www.kucoin.com/docs-new/3470090w0), [private positions stream](https://www.kucoin.com/docs-new/3470093w0).

## Validation and unverified items

The mock-transport adapter and fake-venue/real-journal coordinator tests exercise exact-body HMAC signing, credential redaction, quote timestamp conversion, candle paging and gaps, contract units, bounded reads, no mutation replay, pagination, position parsing, stage/arm guards, no-fill/partial IOC results, restart reconciliation, stop rejection/timeout, close races, target failure, sibling cleanup, foreign exposure refusal, fees and liquidation gates.

`POST /api/v1/orders/test` can validate an authenticated order request without placing it into the matching engine. It cannot be queried as a filled paper trade and does not prove the entire execution lifecycle. The provided implementation has not been exercised with this user's credentials or real orders. Venue eligibility, account family, permissions/IP allowlist, native protection behavior, delayed position reads, actual fee tier, cancellation races, reconnect conditions, funding marks, queue/fill behavior and measured end-to-end latency remain deployment commissioning work. Start with local simulation and paper observation, then separately authorize and bound any live pilot.

Source: [KuCoin order test](https://www.kucoin.com/docs-new/rest/futures-trading/orders/add-order-test).
