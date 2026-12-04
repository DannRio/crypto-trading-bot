"""Causal single-contract futures research with explicit execution limitations."""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field, replace
from decimal import Decimal, ROUND_CEILING
from typing import Callable

from kucoin_bot.config import Settings
from kucoin_bot.domain import (
    Candle,
    Direction,
    Instrument,
    Quote,
    RiskSnapshot,
    TradePlan,
    dec,
    floor_step,
    primitive,
)
from kucoin_bot.signals import evaluate_signal, validate_candles


@dataclass(frozen=True)
class FundingEvent:
    timestamp: int
    rate: Decimal
    mark_price: Decimal
    source: str

    def __post_init__(self):
        object.__setattr__(self, "rate", dec(self.rate))
        object.__setattr__(self, "mark_price", dec(self.mark_price))
        if (
            isinstance(self.timestamp, bool)
            or not isinstance(self.timestamp, int)
            or self.timestamp < 0
            or self.mark_price <= 0
            or not isinstance(self.source, str)
            or not self.source.strip()
        ):
            raise ValueError("Funding needs settlement timestamp, positive historical mark price and source")
        if abs(self.rate) >= Decimal("0.1"):
            raise ValueError("Funding settlement rate is outside the supported sanity range")


@dataclass
class BacktestResult:
    summary: dict
    trades: list[dict]
    equity_curve: list[dict]
    diagnostics: dict
    assumptions: list[str]
    entry_events: list[dict] = field(default_factory=list)


def _fill_price(raw: Decimal, direction: Direction, slip: Decimal, entry: bool) -> Decimal:
    sign = direction.sign if entry else -direction.sign
    return raw * (1 + sign * slip)


def _exit(
    bar: Candle, plan: TradePlan, bars_held: int, max_hold: int
) -> tuple[Decimal | None, str | None, bool]:
    sign = plan.direction.sign
    opening, high, low = dec(bar.open), dec(bar.high), dec(bar.low)
    stop_hit = low <= plan.stop if sign == 1 else high >= plan.stop
    target_hit = high >= plan.target if sign == 1 else low <= plan.target
    if sign * (opening - plan.stop) <= 0:
        return opening, "GAP_STOP", False
    if sign * (opening - plan.target) >= 0:
        return plan.target, "GAP_TARGET", False
    if stop_hit:
        return plan.stop, "STOP", target_hit
    if target_hit:
        # No favorable opening improvement is assumed for resting target exits.
        return plan.target, "TARGET", False
    if bars_held >= max_hold:
        return dec(bar.close), "TIME_EXIT", False
    return None, None, False


def _metrics(trades: list[dict], initial: Decimal, final: Decimal, max_drawdown: Decimal) -> dict:
    pnl = [dec(t["net_pnl"]) for t in trades]
    wins = [x for x in pnl if x > 0]
    losses = [x for x in pnl if x < 0]
    denominator = -sum(losses, Decimal(0))
    r = [dec(t["net_r"]) for t in trades]
    return {
        "trades": len(trades),
        "initial_equity": float(initial),
        "final_equity": float(final),
        "return_pct": float((final / initial - 1) * 100),
        "max_drawdown_pct": float(max_drawdown * 100),
        "win_rate_pct": 100 * len(wins) / len(pnl) if pnl else None,
        "profit_factor": float(sum(wins, Decimal(0)) / denominator) if denominator > 0 else None,
        "average_net_r": float(sum(r, Decimal(0)) / len(r)) if r else None,
        "net_pnl": float(sum(pnl, Decimal(0))),
        "fees": float(sum((dec(t["fees"]) for t in trades), Decimal(0))),
        "funding_pnl": float(sum((dec(t["funding_pnl"]) for t in trades), Decimal(0))),
        "average_win": float(sum(wins, Decimal(0)) / len(wins)) if wins else None,
        "average_loss": float(sum(losses, Decimal(0)) / len(losses)) if losses else None,
    }


def run_backtest(
    instrument: Instrument,
    datasets: dict[int, list[Candle]],
    settings: Settings,
    start_ms: int,
    end_ms: int,
    *,
    funding: list[FundingEvent] | None = None,
    decision_fn: Callable = evaluate_signal,
) -> BacktestResult:
    """Replay closed-bar decisions and next-open execution on one contract.

    Book participation cannot be backtested from candles and is explicitly
    disabled. All other configured risk checks run. Contract metadata is a
    fixed snapshot, not falsely advertised as point-in-time exchange history.
    """
    from kucoin_bot.risk import make_plan

    settings.validate()
    if not isinstance(start_ms, int) or not isinstance(end_ms, int) or start_ms >= end_ms:
        raise ValueError("Backtest requires an increasing UTC millisecond interval")
    s = settings.strategy
    interval = s.entry_minutes * 60_000
    if start_ms % interval or end_ms % interval:
        raise ValueError("Backtest boundaries must align to entry candles")
    prepared = {}
    close_times = {}
    for minutes in (s.entry_minutes, *s.context_minutes):
        if minutes not in datasets:
            raise ValueError(f"Missing {minutes}m dataset")
        prepared[minutes] = validate_candles(datasets[minutes], minutes, min_rows=s.history_bars)
        close_times[minutes] = [c.timestamp + minutes * 60_000 for c in prepared[minutes]]
        if prepared[minutes][0].timestamp > start_ms - s.history_bars * minutes * 60_000:
            raise ValueError(f"Insufficient {minutes}m pre-period warmup history")
        last_needed_close = (end_ms - interval) // (minutes * 60_000) * (minutes * 60_000)
        if close_times[minutes][-1] < last_needed_close:
            raise ValueError(f"Truncated {minutes}m confirmation history")
    primary = [c for c in prepared[s.entry_minutes] if start_ms <= c.timestamp < end_ms]
    if not primary or primary[0].timestamp != start_ms or primary[-1].timestamp + interval != end_ms:
        raise ValueError("Primary dataset does not cover the entire requested period")
    if funding is not None and any(not isinstance(event, FundingEvent) for event in funding):
        raise ValueError("Funding must include sourced historical settlement mark prices")
    supplied_funding = sorted(funding or [], key=lambda e: e.timestamp)
    if len({x.timestamp for x in supplied_funding}) != len(supplied_funding):
        raise ValueError("Duplicate funding settlement timestamp")

    cash = dec(settings.initial_equity)
    initial = cash
    peak, day_start, day = cash, cash, None
    max_drawdown = Decimal(0)
    fee_rate = max(dec(settings.risk.fee_rate), instrument.taker_fee)
    slip = dec(settings.risk.slippage_bps) / 10000
    trades, equity_curve, entry_events = [], [], []
    rejections = Counter()
    states = Counter()
    position = None
    attempted = set()
    funding_cursor = bisect_right([x.timestamp for x in supplied_funding], start_ms - 1)
    ambiguous = 0
    ambiguous_funding = 0
    first_signal_close = start_ms

    def snapshot(at_ms):
        return {
            m: prepared[m][max(0, (n := bisect_right(close_times[m], at_ms)) - s.history_bars) : n]
            for m in prepared
        }

    def close_position(bar: Candle, raw: Decimal, reason: str, uncertain: bool):
        nonlocal cash, position, ambiguous
        plan = position["plan"]
        qty = instrument.quantity(plan.contracts)
        executed = _fill_price(raw, plan.direction, slip, entry=False)
        gross = (executed - plan.entry) * plan.direction.sign * qty
        exit_fee = executed * qty * fee_rate
        cash += gross - exit_fee
        net = gross - position["entry_fee"] - exit_fee + position["funding_pnl"]
        if uncertain:
            ambiguous += 1
        trades.append(
            {
                "signal_id": plan.signal_id,
                "symbol": instrument.symbol,
                "direction": plan.direction.value,
                "setup": plan.setup,
                "signal_close_ms": position["signal_close_ms"],
                "entry_ms": position["entry_ms"],
                "exit_bar_open_ms": bar.timestamp,
                "exit_bar_close_ms": bar.timestamp + interval,
                "entry": str(plan.entry),
                "exit": str(executed),
                "stop": str(plan.stop),
                "target": str(plan.target),
                "contracts": plan.contracts,
                "multiplier": str(instrument.multiplier),
                "risk_usdt": str(plan.risk_usdt),
                "gross_pnl": str(gross),
                "fees": str(position["entry_fee"] + exit_fee),
                "funding_pnl": str(position["funding_pnl"]),
                "net_pnl": str(net),
                "net_r": str(net / plan.risk_usdt),
                "exit_reason": reason,
                "bars_held": position["bars_held"],
                "ambiguous_bar": uncertain,
                "mfe_r_upper_estimate": str(position["mfe"] / plan.risk_usdt),
                "mae_r_upper_estimate": str(position["mae"] / plan.risk_usdt),
            }
        )
        position = None

    for bar in primary:
        # Funding settles before new entries at this timestamp. If an event is
        # inside an exiting OHLC bar, debit is conservative, credit is omitted.
        at_open_funding = []
        while (
            funding_cursor < len(supplied_funding)
            and supplied_funding[funding_cursor].timestamp <= bar.timestamp
        ):
            at_open_funding.append(supplied_funding[funding_cursor])
            funding_cursor += 1
        if position is not None:
            plan = position["plan"]
            for event in at_open_funding:
                if event.timestamp > position["entry_ms"]:
                    adjustment = (
                        -plan.direction.sign
                        * instrument.quantity(plan.contracts)
                        * event.mark_price
                        * event.rate
                    )
                    cash += adjustment
                    position["funding_pnl"] += adjustment
        mark_at_open = cash
        if position is not None:
            p = position["plan"]
            mark_at_open += p.direction.sign * (dec(bar.open) - p.entry) * instrument.quantity(p.contracts)
        day_key = bar.timestamp // 86_400_000
        if day != day_key:
            day, day_start = day_key, mark_at_open

        if position is None:
            signal = decision_fn(instrument, snapshot(bar.timestamp), settings, bar.timestamp)
            states[signal.status] += 1
            first_signal_close = bar.timestamp
            if signal.status == "READY" and signal.signal_id not in attempted:
                attempted.add(signal.signal_id)
                quote = Quote(instrument.symbol, dec(bar.open), dec(bar.open), dec(bar.open), bar.timestamp)
                # Current funding and turnover must not leak into historical
                # eligibility; a historical simulation cannot observe them.
                historical_instrument = replace(
                    instrument, funding_rate=Decimal(0), observed_ms=bar.timestamp
                )
                risk_snapshot = RiskSnapshot(
                    equity=cash, available_margin=cash, daily_start_equity=day_start, peak_equity=peak
                )
                try:
                    plan = make_plan(
                        signal,
                        historical_instrument,
                        quote,
                        risk_snapshot,
                        settings,
                        at_ms=bar.timestamp,
                        require_book=False,
                    )
                except ValueError as exc:
                    rejections[str(exc)] += 1
                else:
                    entry_fee = plan.entry * instrument.quantity(plan.contracts) * fee_rate
                    cash -= entry_fee
                    position = {
                        "plan": plan,
                        "entry_ms": bar.timestamp,
                        "signal_close_ms": first_signal_close,
                        "entry_fee": entry_fee,
                        "funding_pnl": Decimal(0),
                        "bars_held": 0,
                        "mfe": Decimal(0),
                        "mae": Decimal(0),
                    }
                    entry_events.append(
                        {"plan": primitive(plan), "entry_ms": bar.timestamp, "entry_fee": str(entry_fee)}
                    )

        if position is not None:
            plan = position["plan"]
            position["bars_held"] += 1
            qty = instrument.quantity(plan.contracts)
            favorable = dec(bar.high) if plan.direction is Direction.LONG else dec(bar.low)
            adverse = dec(bar.low) if plan.direction is Direction.LONG else dec(bar.high)
            position["mfe"] = max(position["mfe"], plan.direction.sign * (favorable - plan.entry) * qty)
            position["mae"] = max(position["mae"], -plan.direction.sign * (adverse - plan.entry) * qty)
            raw_exit, reason, uncertain = _exit(bar, plan, position["bars_held"], s.max_hold_bars)
            if raw_exit is None and bar.timestamp + interval == end_ms:
                raw_exit, reason = dec(bar.close), "END_OF_DATA"
            while (
                funding_cursor < len(supplied_funding)
                and supplied_funding[funding_cursor].timestamp < bar.timestamp + interval
            ):
                event = supplied_funding[funding_cursor]
                funding_cursor += 1
                if reason in ("GAP_STOP", "GAP_TARGET"):
                    # This exit occurs at the known opening timestamp. A later
                    # settlement cannot belong to the already-flat position.
                    continue
                adjustment = -plan.direction.sign * qty * event.mark_price * event.rate
                if reason in ("STOP", "TARGET"):
                    uncertain = True
                    ambiguous_funding += 1
                    adjustment = min(Decimal(0), adjustment)
                cash += adjustment
                position["funding_pnl"] += adjustment
            # Time/end exits are modeled at this close. Settlement ordering at
            # exactly the same millisecond is unknown: debit, but no credit.
            if (
                reason in ("TIME_EXIT", "END_OF_DATA")
                and funding_cursor < len(supplied_funding)
                and supplied_funding[funding_cursor].timestamp == bar.timestamp + interval
            ):
                event = supplied_funding[funding_cursor]
                funding_cursor += 1
                adjustment = min(Decimal(0), -plan.direction.sign * qty * event.mark_price * event.rate)
                cash += adjustment
                position["funding_pnl"] += adjustment
                uncertain = True
                ambiguous_funding += 1
            if raw_exit is not None:
                close_position(bar, raw_exit, reason, uncertain)

        marked = cash
        if position is not None:
            plan = position["plan"]
            marked += (
                plan.direction.sign * (dec(bar.close) - plan.entry) * instrument.quantity(plan.contracts)
            )
        peak = max(peak, marked)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - marked) / peak)
        equity_curve.append(
            {
                "timestamp": bar.timestamp + interval,
                "equity": float(marked),
                "cash": float(cash),
                "open_positions": int(position is not None),
            }
        )

    summary = _metrics(trades, initial, cash, max_drawdown)
    diagnostics = {
        "states": dict(states),
        "entry_rejections": dict(rejections),
        "ambiguous_bars": ambiguous,
        "ambiguous_funding_settlements": ambiguous_funding,
        "funding_events_supplied": len(supplied_funding),
        "funding_model": "sourced_events_only" if funding is not None else "omitted",
        "funding_completeness_verified": False,
        "policy_hash": settings.config_hash,
        "stop_trigger_history": "last_price_ohlc_proxy_for_live_mark_trigger",
        "drawdown_basis": "entry-candle close equity; intrabar drawdown can be worse",
        "modeled_taker_fee_rate": str(fee_rate),
        "modeled_slippage_bps": settings.risk.slippage_bps,
        "by_direction": {
            d: {
                k: v
                for k, v in _metrics(
                    [t for t in trades if t["direction"] == d], initial, initial, Decimal(0)
                ).items()
                if k not in ("initial_equity", "final_equity", "return_pct", "max_drawdown_pct")
            }
            for d in ("LONG", "SHORT")
        },
    }
    assumptions = [
        "Single-market independent capital; this is not a shared portfolio backtest.",
        "Signals use closed candles and next-bar opens. Same-bar stop/target ambiguity uses stop priority.",
        "Recorded exit timestamps are candle windows, not observed tick timestamps. Excursion bounds include full exit candles.",
        "Stop barriers use last-price OHLC, a proxy for live mark-price triggers; historical mark-trigger paths are unavailable.",
        "Drawdown is sampled at entry-timeframe candle closes; unobserved intrabar drawdown can be worse.",
        "No historical order book: spread, queue priority, depth/participation and latency are not replayed.",
        "Contract and fee metadata are fixed snapshots; historical specification changes are not reconstructed.",
        "Current turnover and current funding admission filters are disabled in historical replay; no present-day values are treated as past observations.",
        "Liquidation, risk-tier changes, insurance/ADL and exchange outages are not simulated.",
        "Funding is omitted."
        if funding is None
        else "Only supplied sourced funding settlements are applied; completeness is not independently certified. Ambiguous intrabar or same-time close/settlement ordering charges debits and omits credits. A known gap exit never pays later settlements.",
        "Parameters are hypotheses. No real-time or out-of-sample edge is certified by this report.",
    ]
    return BacktestResult(summary, trades, equity_curve, diagnostics, assumptions, entry_events)


def paired_exit_replay(
    instrument: Instrument,
    entry_events: list[dict],
    candles: list[Candle],
    settings: Settings,
) -> list[dict]:
    """Counterfactual fixed-entry, fixed-size replay of three full-position exits.

    Trades can overlap in this diagnostic. It deliberately does not compound or
    claim feasible portfolio returns; use whole-system runs for that question.
    """
    from kucoin_bot.domain import plan_from_dict

    validate_candles(candles, settings.strategy.entry_minutes)
    indices = {bar.timestamp: i for i, bar in enumerate(candles)}
    slip = dec(settings.risk.slippage_bps) / 10000
    fee = max(dec(settings.risk.fee_rate), instrument.taker_fee)
    rows = []
    for event in entry_events:
        original = plan_from_dict(event["plan"])
        index = indices.get(event["entry_ms"])
        if index is None:
            raise ValueError("Frozen entry has no matching candle")
        price_risk = abs(original.entry - original.stop)
        for target_r in (2, 2.5, 3):
            target = original.entry + original.direction.sign * dec(target_r) * price_risk
            target = (
                floor_step(target, instrument.tick_size)
                if original.direction is Direction.LONG
                else (target / instrument.tick_size).to_integral_value(rounding=ROUND_CEILING)
                * instrument.tick_size
            )
            plan = replace(original, target=target)
            exit_bar = candles[-1]
            raw, reason, ambiguous = dec(exit_bar.close), "END_OF_DATA", False
            for held, bar in enumerate(candles[index:], start=1):
                candidate, cause, uncertainty = _exit(bar, plan, held, settings.strategy.max_hold_bars)
                if candidate is not None:
                    raw, reason, ambiguous, exit_bar = candidate, cause, uncertainty, bar
                    break
            price = _fill_price(raw, plan.direction, slip, entry=False)
            qty = instrument.quantity(plan.contracts)
            net = (
                plan.direction.sign * (price - plan.entry) * qty - dec(event["entry_fee"]) - price * qty * fee
            )
            rows.append(
                {
                    "signal_id": plan.signal_id,
                    "entry_ms": event["entry_ms"],
                    "contracts": plan.contracts,
                    "target_r": target_r,
                    "exit_bar_open_ms": exit_bar.timestamp,
                    "exit_reason": reason,
                    "ambiguous": ambiguous,
                    "net_r_excluding_funding": float(net / plan.risk_usdt),
                    "diagnostic_only": True,
                }
            )
    return rows
