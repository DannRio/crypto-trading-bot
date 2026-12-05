# Rebuild review and readiness

## What changed and why

The earlier supported application described KuCoin **spot** as its default, retained multiple exchanges and experimental policies, and did not support complete futures accounting/execution through the normal operator workflow. That scope did not match the requirement to trade only KuCoin Futures. This replacement deliberately has one normal launcher, a venue-specific adapter, explicit contract units and a separate real-order process.

The old source is preserved by Git history. There is no attempt to convert an old spot database into futures positions or to pretend that prior spot backtests establish futures performance. The current implementation is in `src/kucoin_bot`; its entry point is `python -m kucoin_bot`.

| Problem or risk | Implemented correction | Remaining boundary |
| --- | --- | --- |
| Spot quantities interpreted as futures quantities | Explicit integer contracts multiplied by the contract multiplier; lot/tick and maximum-size enforcement | Contract metadata is verified at observation/admission; historical metadata is a snapshot |
| Trend direction mistaken for an entry | Mandatory new breakout or genuine pullback/resumption event with closed context | These rules are hypotheses, not a demonstrated edge |
| Indicator differences across restart/replay | The same evaluator uses the same trailing 300-candle windows | Real execution and historical OHLC observation remain different |
| Attractive gross reward/risk hiding costs | Risk, target reward and sizing include conservative fees/adverse fills | Future realized spread, slippage and liquidity can be worse |
| Paper fills using a lower fee than sizing | The effective per-side fee is frozen in each plan and position | Historical fee tiers and funding completeness remain unverified |
| Inconsistent margin reserve across planner/broker | Both reserve initial margin plus the full estimated cost amount | Marked portfolio risk evolves after entry |
| Repeated scans submitting the same event | Persistent consumed-signal identity, pending reservations, no pyramiding | Deliberate changes to the hypothesis require a separate experiment |
| Pause/halt arriving during slow analysis | The worker checks queued controls and shutdown immediately before admission under the same lock | An already-submitted live mutation must be reconciled, not wished away |
| Research racing a queued trading command | A reservation covers queued, dequeued and active commands, scans and exposure | Historical research deliberately requires a paused, flat paper account |
| Restart pretending an unobserved path was managed | Monitoring gaps halt paper admissions, stay on trades, and require review | Earlier intrapoll stop/target crossings cannot be reconstructed from a current quote |
| Entry timeout causing duplicate real orders | Persist intent before mutation; stable client ID; no automatic mutation retry | Unknown exchange outcomes may require manual account investigation |
| Cancel acknowledgement treated as a final fill count | Re-read order and position after cancellation; reconcile partial fills | Native settlement/visibility delays can still leave an unresolved state |
| Manual exposure mistaken for the bot's residual | Current position must exactly match owned entry fills minus owned exit fills | Dedicated account operation remains required |
| Loss halts forgotten on restart | Persistent UTC daily/peak equity and explicit recovery | Live equity is not adjusted for unrelated external transfers |
| Real execution silently changing account settings | Confirm Classic/USDT/isolated/one-way compatibility; reject other modes | UTA, cross margin, hedge mode and inverse/delivery products are unsupported |
| A successful backtest labeled profitable | Fixed-policy evidence, cost stress, descriptive chronological splits, disclosed omissions and no automatic winner | Untouched out-of-sample and forward evidence still need to be collected |

The fee, reserve, control-race and position-ownership defects above were found and corrected during independent review of this rebuild. They are documented as engineering findings, not retroactive claims that every earlier version contained each defect.

## What “professional grade” requires beyond this implementation

The repository has production-oriented boundaries: durable state, exact contract arithmetic, idempotent intents, conservative failure behavior, reproducible research and observable operating controls. That is a stronger engineering foundation. Production readiness also needs evidence from the actual deployment environment and account. Unit tests cannot prove exchange order behavior, continuous availability, profitable expectancy or a loss bound during market failure.

The required evidence is specific:

1. **Installed-system verification:** clean dependency installation; public discovery/time/quote/candle compatibility; the selected account type and per-contract margin mode; backup restoration on the intended OS/filesystem.
2. **Historical research:** matching futures histories, missing-data review, realistic fees, funding/mark-path treatment, chronological sensitivity and enough independent opportunities to assess uncertainty. The current historical engine discloses missing exact mark paths, liquidation, order-book and funding-completeness evidence.
3. **Forward paper record:** stable observation/management over meaningful market conditions; no unexplained duplicate entries, stale marks, journal failures or accounting discrepancies. Paper fills do not prove live execution quality.
4. **Controlled live commissioning:** explicitly authorized minimum-size orders on an eligible dedicated account; verify native reduce-only stops/targets, partial fills, actual fees, clock synchronization, restart recovery, sibling cleanup and unknown-outcome handling. The order-test endpoint alone cannot validate fills or protection.
5. **Operating ownership:** a reliable host, secure key handling, a reviewed recovery procedure and timely account monitoring. REST polling is implemented; a private WebSocket/event-stream layer and external alert delivery are not included in this release.

There is no universal number of backtest trades that proves safety or profitability. The research module withholds bootstrap intervals below 30 trades, but exceeding that reporting threshold is not a readiness certificate. The result must survive plausible costs, different regimes and an evaluation period that was genuinely untouched during strategy selection.

## Financial evidence to prioritize

The goal is positive **net expectancy** with tolerable drawdown, rather than the largest signal count or most attractive historical return. Evaluate realized net wins and losses after all applicable costs, their distribution and serial dependence, the stability of outcomes over time, the required margin and the tails of adverse moves.

A higher win rate can coexist with negative expectancy. A tighter stop can reduce average loss in a backtest while increasing false exits, costs, liquidation exposure or execution sensitivity. Increasing leverage does not improve the underlying entry hypothesis. None of these tradeoffs can be settled by adding an uncalibrated confidence score.

Preserve failed research runs, register the intended next evaluation before examining its result, and keep comparative exits on the same entry events. If historical and forward evidence do not support positive expectancy after costs, the correct operational decision is to keep admissions paused and revise or retire the hypothesis.

## Release decision

The default release state is **paper workstation available, real-money operation unarmed, strategy profitability unvalidated**. The live code is present for explicit commissioning; its existence should not be interpreted as approval to allocate capital. No real order or private account test was required to build this repository.

References: [strategy](STRATEGY.md), [research](RESEARCH.md), [operations](OPERATIONS.md), [architecture](ARCHITECTURE.md), [official KuCoin API references](KUCOIN_API.md), and [verification evidence](VALIDATION.md).
