"""Contract-rounded admission. Risk includes adverse fill and exit costs."""

from __future__ import annotations

from decimal import Decimal, ROUND_CEILING

from kucoin_bot.config import Settings
from kucoin_bot.domain import (
    Instrument,
    Quote,
    RiskSnapshot,
    Signal,
    TradePlan,
    dec,
    fingerprint,
    floor_step,
    now_ms,
)


class RiskRejected(ValueError):
    pass


def _ceil(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


def make_plan(
    signal: Signal,
    instrument: Instrument,
    quote: Quote,
    snapshot: RiskSnapshot,
    settings: Settings,
    at_ms: int | None = None,
    *,
    require_book: bool = True,
) -> TradePlan:
    settings.validate()
    at = now_ms() if at_ms is None else at_ms
    r = settings.risk
    if (
        signal.status != "READY"
        or signal.direction is None
        or any(x is None for x in (signal.entry, signal.stop, signal.target, signal.atr))
    ):
        raise RiskRejected("No complete entry event")
    if signal.symbol != instrument.symbol or quote.symbol != instrument.symbol:
        raise RiskRejected("Instrument, signal and quote do not match")
    if at < signal.observed_ms or at >= signal.expires_ms:
        raise RiskRejected("Signal is expired or not yet observable")
    if not -1500 <= at - quote.timestamp <= r.max_quote_age_seconds * 1000:
        raise RiskRejected("Quote is stale or its clock is ahead")
    if quote.spread_bps > dec(r.max_spread_bps):
        raise RiskRejected("Bid/ask spread exceeds limit")
    mid = (quote.bid + quote.ask) / 2
    if abs(mid - quote.mark) / quote.mark * 10000 > dec(r.max_mark_divergence_bps):
        raise RiskRejected("Mark and executable prices diverge too far")
    equity, available = dec(snapshot.equity), dec(snapshot.available_margin)
    if equity <= 0 or available <= 0 or snapshot.halted:
        raise RiskRejected("Account halted or no free margin")
    if snapshot.positions >= r.max_positions or instrument.symbol in snapshot.symbols:
        raise RiskRejected("Position limit reached or contract already has exposure")
    if dec(snapshot.daily_start_equity) > 0 and equity <= dec(snapshot.daily_start_equity) * (
        1 - dec(r.daily_loss_limit)
    ):
        raise RiskRejected("Daily loss limit reached")
    if dec(snapshot.peak_equity) > 0 and equity <= dec(snapshot.peak_equity) * (1 - dec(r.max_drawdown)):
        raise RiskRejected("Drawdown limit reached")
    if dec(r.leverage) > instrument.max_leverage:
        raise RiskRejected("Requested leverage exceeds contract limit")
    paying_rate = instrument.funding_rate * signal.direction.sign
    if paying_rate > dec(r.max_funding_rate):
        raise RiskRejected("Adverse funding rate exceeds limit")
    side = signal.direction.sign
    raw_entry = quote.ask if side == 1 else quote.bid
    if abs(raw_entry - dec(signal.entry)) > dec(signal.atr) * dec(r.max_entry_drift_atr):
        raise RiskRejected("Entry moved beyond the allowed chase distance")
    slip = dec(r.slippage_bps) / 10000
    entry = raw_entry * (1 + side * slip)
    entry = _ceil(entry, instrument.tick_size) if side == 1 else floor_step(entry, instrument.tick_size)
    stop = (
        floor_step(dec(signal.stop), instrument.tick_size)
        if side == 1
        else _ceil(dec(signal.stop), instrument.tick_size)
    )
    target = (
        floor_step(dec(signal.target), instrument.tick_size)
        if side == 1
        else _ceil(dec(signal.target), instrument.tick_size)
    )
    if min(entry, stop, target) <= 0 or side * (entry - stop) <= 0 or side * (target - entry) <= 0:
        raise RiskRejected("Invalid executable stop/target geometry")
    if side * (quote.mark - stop) <= 0:
        raise RiskRejected("Mark-price stop would already be triggered")
    distance = abs(entry - stop)
    # A reserve screen, not a venue liquidation-price calculation. The live
    # preflight and post-fill position checks must still inspect actual margin.
    if distance / entry + instrument.maintenance_margin >= Decimal("0.5") / r.leverage:
        raise RiskRejected("Stop distance leaves insufficient margin reserve")
    fee = max(dec(r.fee_rate), instrument.taker_fee)
    stop_fill = stop * (1 - side * slip)
    target_fill = target * (1 - side * slip)
    loss_per_base = side * (entry - stop_fill) + fee * (entry + stop_fill)
    gain_per_base = side * (target_fill - entry) - fee * (entry + target_fill)
    if loss_per_base <= 0 or gain_per_base / loss_per_base < dec(r.min_net_reward_risk):
        raise RiskRejected("Net reward/risk is insufficient after estimated costs")
    budget = min(equity * dec(r.risk_per_trade), equity * dec(r.max_open_risk) - dec(snapshot.open_risk))
    notional_room = equity * dec(r.max_gross_notional) - dec(snapshot.gross_notional)
    margin_room = min(available, equity * dec(r.max_margin_fraction) - dec(snapshot.margin_used))
    per_contract = instrument.multiplier * entry
    cost_per_base = abs(entry - raw_entry) + abs(stop - stop_fill) + fee * (entry + stop_fill)
    if budget <= 0 or notional_room <= 0 or margin_room <= 0:
        raise RiskRejected("Portfolio risk, gross exposure or margin budget is exhausted")
    limits = [
        budget / (loss_per_base * instrument.multiplier),
        notional_room / per_contract,
        margin_room / (per_contract / r.leverage + instrument.multiplier * cost_per_base),
        dec(instrument.market_max_order_qty),
        dec(instrument.max_order_qty),
    ]
    if require_book:
        if min(quote.ask_size, quote.bid_size) <= 0:
            raise RiskRejected("Executable bid and ask sizes are unavailable")
        limits.append(dec(min(quote.ask_size, quote.bid_size)) * dec(r.max_book_participation))
    contracts = int(floor_step(min(limits), dec(instrument.lot_size)))
    if contracts < instrument.lot_size:
        raise RiskRejected("Risk budget or visible liquidity is below one contract lot")
    quantity = instrument.quantity(contracts)
    notional = quantity * entry
    risk = quantity * loss_per_base
    costs = quantity * cost_per_base
    plan_key = {
        "signal": signal.signal_id,
        "config": settings.config_hash,
        "contracts": contracts,
        "entry": str(entry),
        "stop": str(stop),
        "target": str(target),
        "at": at,
    }
    return TradePlan(
        plan_id=fingerprint(plan_key)[:32],
        signal_id=signal.signal_id,
        symbol=instrument.symbol,
        direction=signal.direction,
        contracts=contracts,
        multiplier=instrument.multiplier,
        entry=entry,
        stop=stop,
        target=target,
        leverage=r.leverage,
        risk_usdt=risk,
        notional_usdt=notional,
        margin_usdt=notional / r.leverage,
        estimated_cost_usdt=costs,
        net_reward_risk=gain_per_base / loss_per_base,
        created_ms=at,
        expires_ms=signal.expires_ms,
        config_hash=settings.config_hash,
        setup=signal.setup,
        fee_rate=fee,
    )
