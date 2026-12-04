# Strategy specification: trend events

**Objective:** establish positive net expectancy with controlled loss and credible evidence. A functioning scanner and a passing test suite do not establish a profitable trading edge. `READY` means the rules have matched; it is never a probability of winning.

The authoritative implementation is [signals.py](../src/kucoin_bot/signals.py), with defaults in [config.py](../src/kucoin_bot/config.py), executable admission in [risk.py](../src/kucoin_bot/risk.py), and replay methodology in [RESEARCH.md](RESEARCH.md). These are fixed hypotheses, not parameters selected by an optimizer.

## Data and decision time

The default entry interval is **15 minutes**, with **60-minute and 240-minute** context. A decision uses only candles that have closed by the most recent 15-minute boundary. Each timeframe must contain its latest expected closed candle and exactly the required continuous trailing history. Duplicates, gaps, unordered rows, invalid OHLC relationships, nonfinite values, nonpositive prices, and negative volume block evaluation.

The default trailing window is **300 candles per timeframe**. The scanner and backtest both recompute indicators on that same bounded window; adding older history does not change a decision. EMA initialization can therefore differ from a chart that seeds from years of history. Four-hour warmup alone needs 1,200 hours before the requested evaluation period.

KuCoin's [REST candle documentation](https://www.kucoin.com/docs-new/rest/futures-trading/market-data/get-klines) limits each response to 500 rows and warns that intervals without ticks can be absent. The adapter pages requests; this strategy rejects required gaps instead of manufacturing bars.

| Feature | Exact default calculation or use |
|---|---|
| EMA fast / slow | Exponential averages of close with spans 50 / 200, `adjust=False`, requiring their respective minimum periods. |
| ATR | True range smoothed exponentially with alpha `1/14`, requiring 14 periods. |
| RSI | Positive and negative close changes smoothed with alpha `1/14`; zero loss with gains gives 100, zero gains and losses gives 50. |
| Volume ratio | Current volume divided by the mean of the **preceding 20** volumes; current volume is excluded from its baseline. |
| Context slope | Current fast EMA compared with its value 10 context candles earlier. |
| Extension | Directional distance from the entry timeframe's fast EMA divided by current ATR. |
| Published diagnostics | Context regimes, RSI, ATR, volume ratio, both entry EMAs, decision-close timestamp, and extension when evaluated. Missing indicators are recorded as null and block the signal. |

## Shared gates for either entry setup

Both context timeframes must agree. A bullish context requires `close > EMA50 > EMA200` and a rising EMA50 over 10 bars. A bearish context requires the reversed inequalities and a falling EMA50. Otherwise there is no directional entry.

| Gate | Long | Short |
|---|---|---|
| Context agreement | Both bullish | Both bearish |
| Entry extension | `0 <= (close − EMA50) / ATR <= 3` | `0 <= (EMA50 − close) / ATR <= 3` |
| Momentum | `50 < RSI <= 68`, RSI at least its previous value | `32 <= RSI < 50`, RSI no greater than its previous value |
| Data availability | Finite positive ATR and finite RSI, EMAs and volume baseline | Same |

These are hard conditions. Other indicators cannot compensate for a failed condition. The entry timeframe does not independently require the full context EMA ordering.

## Entry A: fresh breakout

For a long, the level is the highest high of the 20 candles immediately preceding the latest closed candle. All conditions must hold:

1. Latest close is at least **0.1 current ATR above** that level.
2. Previous close had not exceeded the highest high of its **own** preceding 20 candles. A continuing sequence of new highs is not a new breakout event on every bar.
3. Current volume ratio is at least **1.2**.
4. Latest close is above its open.

For a short, use the lowest preceding low, close at least 0.1 ATR below it, previous close at or above its own preceding low, the same volume threshold, and a bearish latest candle. Both sides still need every shared gate.

## Entry B: completed pullback resumption

For a long, all conditions must hold:

1. Among the six candles before the previous candle, at least one high exceeded its own fast EMA by **0.75 current ATR**.
2. The previous candle's range intersects the band **±0.5 current ATR around its own fast EMA**.
3. That candle closed below its open and made a lower low than the candle before it.
4. Its close remained at or above its own slow EMA.
5. The latest close exceeds the previous high and the latest open.

For a short, use an earlier low at least 0.75 current ATR below its fast EMA, a bullish retracement with a higher high, a close at or below its slow EMA, and a latest bearish close below the previous low. Pullbacks have no additional 1.2 volume-ratio gate, although the volume baseline must exist. If both setups qualify, the event is classified as `BREAKOUT`.

## Invalidation, target and time exit

For a long, structural invalidation is the lowest low of the latest four candles minus **0.25 ATR**; reverse this for a short. Widen a closer stop to at least **1 ATR**. Reject a stop more than **3 ATR** away; do not tighten a structurally distant stop to force admission. Price geometry uses Decimal arithmetic before exchange tick rounding.

The initial full-position target is **2.5 times the signal stop distance**. For a pullback with an opposing preceding-20-bar level ahead, cap the target one tick before that level. Reject if the remaining gross reward/stop-distance ratio is no greater than the configured minimum net ratio; the separate admission step then checks costs and actual executable geometry.

The maximum holding period is **96 entry bars**, or 24 hours at the default interval. There are no automatic partial exits, breakeven moves, ATR trailing exits or opposite-signal reversals in this version. The maximum holding period depends on a running manager in paper/live operation.

## Status and event identity

| Status | Meaning and action |
|---|---|
| `NO_TRADE` | Higher-timeframe direction is absent or conflicting. No entry plan. |
| `WATCH` | Context direction exists, but momentum, a fresh event, extension, stop geometry or target room has not passed. |
| `READY` | Signal rules passed. Executable risk/liquidity checks and durable admission are still required. |
| `BLOCKED` | Required data/indicators failed validation, or scanner admission rejected an otherwise ready signal. Read the reasons. |
| `ERROR` | Scanner/provider failure reported by the service. This is not a directional signal. |

A ready event hashes the contract, direction, setup, closed entry candle, strategy version and strategy policy. Polling the same event does not create a fresh opportunity. Default expiry is the next entry boundary after its decision close. Paper and live journals retain attempted signal identities across restarts.

## Executable risk and costs

The [risk planner](../src/kucoin_bot/risk.py) uses bid/ask, mark, tick size, lot size, contract multiplier and limits. Those contract fields come from [KuCoin contract metadata](https://www.kucoin.com/docs-new/rest/futures-trading/market-data/get-all-symbols); a contract count is not a base-coin quantity.

Let `s` be +1 for a long and −1 for a short; `q = contracts × multiplier`; `f` the modeled taker fee; and `a` adverse slippage. Entry is the executable ask/bid adjusted by `1 + s×a`, then rounded adversely to a tick. Stop/target trigger prices are rounded conservatively. With `Sfill = stop × (1 − s×a)` and `Tfill = target × (1 − s×a)`:

```text
planned loss   = q × [s × (entry − Sfill) + f × (entry + Sfill)]
planned reward = q × [s × (Tfill − entry) − f × (entry + Tfill)]
notional       = q × entry
initial margin estimate = notional / configured leverage
```

The admission floor is **planned reward / planned loss >= 1.5**. Integer contracts are rounded down to a valid lot and capped by the smallest available risk, gross exposure, margin, venue order-size and visible-book allowance. Risk includes entry and exit fees and modeled stop slippage. Funding is an additional cost/credit; its current adverse rate has a separate admission gate. A gap can exceed the planned loss.

| Default control | Value |
|---|---|
| New-trade / total open stop-risk budget | 0.25% / 1% of equity |
| Paper positions including pending plans | Maximum 3; commissioned live coordinator is stricter at one attributable position |
| Leverage / gross notional / margin allowance | 3× / 1.5× equity / 50% equity |
| Daily loss / peak drawdown admission stop | 2% / 10%; day boundaries are UTC |
| Modeled taker-fee floor / adverse slippage | 0.06% per side / 5 basis points per side |
| Quote age / spread / mark-mid divergence | 10 seconds / 15 basis points / 50 basis points |
| Entry drift / visible top-of-book participation | 0.25 ATR / 10% of the smaller displayed bid/ask size |
| Universe turnover / adverse funding-rate gate | At least 5 million USDT per 24 hours / no more than 0.1% paying rate |

Planning uses the greater of configured and contract taker fees; live preflight also checks the authenticated actual fee. Leverage does not multiply the risk budget. The margin-reserve screen is not an exchange liquidation-price calculation.

## What each execution mode observes

| Mode | Entry | Stop and target observation |
|---|---|---|
| Historical research | Next entry-candle open, with adverse costs | Trade-price OHLC barriers; explicit ambiguity handling and no historical mark path. |
| Paper worker | A fresh bid/ask observation after plan submission, with adverse costs | Stop uses observed mark; target uses executable bid/ask; paths between polls remain unknown. |
| Commissioned live runner | Bounded IOC limit order | Separate native reduce-only stop and target orders using mark-price triggers; lifecycle reconciliation and time exits require the runner. |

KuCoin supports latest, mark and index trigger sources; see its [order-type guide](https://www.kucoin.com/support/26686562304793) and [API order endpoint](https://www.kucoin.com/docs-new/rest/futures-trading/orders/add-order). Consequently, a trade-candle backtest is not an exact replay of this live mark-trigger policy. See [KUCOIN_API.md](KUCOIN_API.md) for execution mechanics and commissioning limits.

## What would justify keeping these rules

Evaluate **net trade expectancy**: average winning net outcome × win frequency minus average losing magnitude × loss frequency, including costs and settled funding where available. Favor repeatability across chronological periods, reasonable neighboring parameter choices, acceptable drawdown and real observed execution. A high win rate, attractive indicator alignment or one profitable backtest is insufficient. Follow [RESEARCH.md](RESEARCH.md) before changing the policy or interpreting it as an established edge.
