"""Stable, venue-specific domain types. Money and contract arithmetic use Decimal."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, is_dataclass
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from enum import Enum
from hashlib import sha256
import json
import math
import time
from typing import Any


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def dec(value: Any) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Expected a finite number") from exc
    if not result.is_finite():
        raise ValueError("Expected a finite number")
    return result


def floor_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        raise ValueError("Step must be positive")
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def primitive(value: Any) -> Any:
    if is_dataclass(value):
        return primitive(asdict(value))
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): primitive(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [primitive(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def fingerprint(value: Any) -> str:
    return sha256(
        json.dumps(primitive(value), sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


class Direction(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"

    @property
    def sign(self) -> int:
        return 1 if self is Direction.LONG else -1

    @property
    def entry_side(self) -> str:
        return "buy" if self is Direction.LONG else "sell"

    @property
    def exit_side(self) -> str:
        return "sell" if self is Direction.LONG else "buy"


@dataclass(frozen=True)
class Instrument:
    symbol: str
    base_currency: str
    multiplier: Decimal
    lot_size: int
    tick_size: Decimal
    max_order_qty: int
    market_max_order_qty: int
    max_leverage: Decimal
    maintenance_margin: Decimal
    taker_fee: Decimal
    maker_fee: Decimal
    turnover_24h: Decimal = Decimal("0")
    mark_price: Decimal = Decimal("0")
    funding_rate: Decimal = Decimal("0")
    next_funding_ms: int | None = None
    funding_interval_ms: int | None = None
    observed_ms: int = 0
    settle_currency: str = "USDT"
    is_inverse: bool = False
    status: str = "Open"

    def __post_init__(self):
        for name in (
            "multiplier",
            "tick_size",
            "max_leverage",
            "maintenance_margin",
            "taker_fee",
            "maker_fee",
            "turnover_24h",
            "mark_price",
            "funding_rate",
        ):
            object.__setattr__(self, name, dec(getattr(self, name)))
        if self.settle_currency != "USDT" or self.is_inverse or self.status != "Open":
            raise ValueError("Only open KuCoin USDT linear perpetuals are supported")
        if not self.symbol or any(not (c.isalnum() or c == "_") for c in self.symbol):
            raise ValueError("Invalid KuCoin contract symbol")
        if any(
            type(getattr(self, name)) is not int
            for name in ("lot_size", "max_order_qty", "market_max_order_qty")
        ):
            raise ValueError("Contract lot and quantity limits must be integers")
        if self.multiplier <= 0 or self.tick_size <= 0 or self.lot_size <= 0:
            raise ValueError("Invalid contract multiplier, tick or lot")
        if (
            self.max_order_qty < self.lot_size
            or self.market_max_order_qty < self.lot_size
            or self.max_leverage < 1
        ):
            raise ValueError("Invalid contract order limits")
        if (
            not 0 <= self.maintenance_margin < 1
            or not 0 <= self.taker_fee < Decimal("0.1")
            or not 0 <= self.maker_fee < Decimal("0.1")
        ):
            raise ValueError("Invalid contract cost/margin metadata")
        if self.turnover_24h < 0 or self.mark_price < 0 or abs(self.funding_rate) >= Decimal("0.1"):
            raise ValueError("Invalid market turnover, mark or funding metadata")

    def quantity(self, contracts: int) -> Decimal:
        return dec(contracts) * self.multiplier


@dataclass(frozen=True)
class Candle:
    timestamp: int
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class Quote:
    symbol: str
    bid: Decimal
    ask: Decimal
    mark: Decimal
    timestamp: int
    bid_size: int = 0
    ask_size: int = 0

    def __post_init__(self):
        for name in ("bid", "ask", "mark"):
            object.__setattr__(self, name, dec(getattr(self, name)))
        if self.bid <= 0 or self.ask < self.bid or self.mark <= 0:
            raise ValueError("Invalid futures quote")
        if type(self.timestamp) is not int or self.timestamp < 0:
            raise ValueError("Quote timestamp must be UTC integer milliseconds")
        if any(type(x) is not int or x < 0 for x in (self.bid_size, self.ask_size)):
            raise ValueError("Quote sizes must be nonnegative integer contracts")

    @property
    def spread_bps(self) -> Decimal:
        return (self.ask - self.bid) / ((self.ask + self.bid) / 2) * 10000


@dataclass(frozen=True)
class Signal:
    symbol: str
    status: str
    direction: Direction | None
    regime: str
    setup: str
    signal_id: str
    observed_ms: int
    expires_ms: int
    entry: Decimal | None = None
    stop: Decimal | None = None
    target: Decimal | None = None
    atr: Decimal | None = None
    reasons: tuple[str, ...] = ()
    features: dict[str, Any] = field(default_factory=dict)
    strategy_version: str = "trend-events-1"


@dataclass(frozen=True)
class TradePlan:
    plan_id: str
    signal_id: str
    symbol: str
    direction: Direction
    contracts: int
    multiplier: Decimal
    entry: Decimal
    stop: Decimal
    target: Decimal
    leverage: int
    risk_usdt: Decimal
    notional_usdt: Decimal
    margin_usdt: Decimal
    estimated_cost_usdt: Decimal
    net_reward_risk: Decimal
    created_ms: int
    expires_ms: int
    config_hash: str
    setup: str = ""
    margin_mode: str = "ISOLATED"
    position_side: str = "BOTH"
    fee_rate: Decimal = Decimal("0.0006")


@dataclass(frozen=True)
class RiskSnapshot:
    equity: Decimal
    available_margin: Decimal
    open_risk: Decimal = Decimal("0")
    gross_notional: Decimal = Decimal("0")
    margin_used: Decimal = Decimal("0")
    positions: int = 0
    daily_start_equity: Decimal = Decimal("10000")
    peak_equity: Decimal = Decimal("10000")
    symbols: tuple[str, ...] = ()
    halted: bool = False


def plan_from_dict(data: dict) -> TradePlan:
    values = dict(data)
    values["direction"] = Direction(values["direction"])
    for key in (
        "multiplier",
        "entry",
        "stop",
        "target",
        "risk_usdt",
        "notional_usdt",
        "margin_usdt",
        "estimated_cost_usdt",
        "net_reward_risk",
    ):
        values[key] = dec(values[key])
    values["fee_rate"] = dec(values.get("fee_rate", "0.0006"))
    return TradePlan(**values)
