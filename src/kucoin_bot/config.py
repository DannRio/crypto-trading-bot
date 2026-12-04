"""Validated configuration; unsupported modes are errors, never fallbacks."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
import json
import math
import os
from pathlib import Path
import re
import tempfile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from kucoin_bot.domain import fingerprint


@dataclass(frozen=True)
class StrategyConfig:
    entry_minutes: int = 15
    context_minutes: tuple[int, ...] = (60, 240)
    history_bars: int = 300
    ema_fast: int = 50
    ema_slow: int = 200
    atr_period: int = 14
    breakout_lookback: int = 20
    volume_ratio: float = 1.2
    max_extension_atr: float = 3.0
    stop_atr_buffer: float = 0.25
    max_stop_atr: float = 3.0
    min_stop_atr: float = 1.0
    target_r: float = 2.5
    expiry_bars: int = 1
    max_hold_bars: int = 96


@dataclass(frozen=True)
class RiskConfig:
    risk_per_trade: float = 0.0025
    max_open_risk: float = 0.01
    max_positions: int = 3
    leverage: int = 3
    max_gross_notional: float = 1.5
    max_margin_fraction: float = 0.5
    daily_loss_limit: float = 0.02
    max_drawdown: float = 0.10
    fee_rate: float = 0.0006
    slippage_bps: float = 5.0
    max_spread_bps: float = 15.0
    max_quote_age_seconds: float = 10.0
    max_mark_divergence_bps: float = 50.0
    min_net_reward_risk: float = 1.5
    max_entry_drift_atr: float = 0.25
    max_book_participation: float = 0.10
    min_turnover_usdt: float = 5_000_000
    max_funding_rate: float = 0.001


@dataclass(frozen=True)
class Settings:
    venue: str = "kucoin_futures_classic"
    settlement: str = "USDT"
    margin_mode: str = "ISOLATED"
    position_mode: str = "ONE_WAY"
    symbols: tuple[str, ...] = ("XBTUSDTM", "ETHUSDTM", "SOLUSDTM")
    auto_universe: bool = False
    max_markets: int = 20
    poll_seconds: float = 5.0
    scan_interval_seconds: float = 60.0
    initial_equity: float = 10000.0
    data_dir: str = "data/kucoin"
    timezone: str = "America/Halifax"
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)

    @property
    def config_hash(self) -> str:
        return fingerprint(self)

    def validate(self) -> Settings:
        if (self.venue, self.settlement, self.margin_mode, self.position_mode) != (
            "kucoin_futures_classic",
            "USDT",
            "ISOLATED",
            "ONE_WAY",
        ):
            raise ValueError(
                "Supported scope: KuCoin Classic USDT perpetuals, isolated margin, one-way positions"
            )
        for group in (self.strategy, self.risk):
            for f in fields(group):
                val = getattr(group, f.name)
                if f.name == "context_minutes":
                    continue
                if f.type == "int" and type(val) is not int:
                    raise ValueError(f"{f.name} must be an integer")
                if type(val) not in (int, float) or not math.isfinite(val):
                    raise ValueError(f"{f.name} must be a finite number")
                if val < 0 or (val == 0 and f.name not in {"fee_rate", "slippage_bps"}):
                    raise ValueError(f"{f.name} must be finite and positive")
        if type(self.auto_universe) is not bool or type(self.max_markets) is not int:
            raise ValueError("auto_universe must be boolean and max_markets must be an integer")
        for name in ("poll_seconds", "scan_interval_seconds", "initial_equity"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and positive")
        if (
            not 1 <= self.max_markets <= 50
            or not 3 <= self.poll_seconds <= 300
            or not self.poll_seconds <= self.scan_interval_seconds <= 3600
        ):
            raise ValueError("Invalid universe size or polling intervals")
        if not math.isfinite(self.initial_equity) or self.initial_equity <= 0:
            raise ValueError("initial_equity must be finite and positive")
        if not isinstance(self.symbols, tuple) or not self.symbols or len(self.symbols) > 50:
            raise ValueError("Provide one to fifty unique contract symbols")
        if any(not isinstance(s, str) or not re.fullmatch(r"[A-Z0-9]{2,40}", s) for s in self.symbols):
            raise ValueError("Use exact KuCoin contract IDs from market discovery, e.g. XBTUSDTM")
        if len(set(self.symbols)) != len(self.symbols):
            raise ValueError("Contract symbols must be unique")
        if not isinstance(self.data_dir, str) or not self.data_dir.strip():
            raise ValueError("data_dir must be a nonempty local path")
        if not isinstance(self.timezone, str):
            raise ValueError("timezone must be an IANA zone name")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("timezone must be an available IANA zone name") from exc
        s, r = self.strategy, self.risk
        if (
            not isinstance(s.context_minutes, tuple)
            or not s.context_minutes
            or any(type(t) is not int for t in s.context_minutes)
        ):
            raise ValueError("context_minutes must contain integer timeframes")
        if len(set(s.context_minutes)) != len(s.context_minutes):
            raise ValueError("Context timeframes must be unique")
        if s.entry_minutes not in (5, 15, 30, 60) or any(
            t not in (15, 30, 60, 120, 240, 480, 720, 1440) or t <= s.entry_minutes or t % s.entry_minutes
            for t in s.context_minutes
        ):
            raise ValueError("Context timeframes must be supported multiples of entry timeframe")
        if (
            s.ema_fast >= s.ema_slow
            or s.history_bars < max(s.ema_slow + 30, s.atr_period + 30, s.breakout_lookback + 2, 32)
            or s.history_bars > 1500
        ):
            raise ValueError("Invalid indicator history configuration")
        if not 0 < r.risk_per_trade <= r.max_open_risk <= 0.05 or r.risk_per_trade > 0.01:
            raise ValueError("Trade risk must be <=1%; portfolio stop risk <=5%")
        if (
            not 1 <= r.leverage <= 5
            or not 1 <= r.max_positions <= 10
            or r.max_gross_notional > 3
            or not 0 < r.max_margin_fraction <= 0.8
        ):
            raise ValueError("Leverage/exposure settings exceed supported safety limits")
        if (
            not 0 < r.daily_loss_limit <= 0.1
            or not 0 < r.max_drawdown <= 0.3
            or r.fee_rate >= 0.01
            or r.slippage_bps > 100
            or r.max_book_participation > 0.25
        ):
            raise ValueError("Invalid loss or transaction-cost settings")
        if not 0 < s.min_stop_atr <= s.max_stop_atr or s.target_r <= r.min_net_reward_risk:
            raise ValueError("Invalid stop distance or insufficient target reward")
        return self


def _strict(cls, payload):
    if not isinstance(payload, dict):
        raise ValueError(f"{cls.__name__} must be an object")
    extra = set(payload) - {f.name for f in fields(cls)}
    if extra:
        raise ValueError(f"Unknown {cls.__name__} fields: {', '.join(sorted(extra))}")
    return cls(**payload)


def load_settings(path: str | Path | None = None) -> Settings:
    if path is None:
        return Settings().validate()
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Configuration must be a JSON object")
    data = dict(data)
    strategy = data.pop("strategy", {})
    if not isinstance(strategy, dict):
        raise ValueError("strategy must be an object")
    strategy = dict(strategy)
    if "context_minutes" in strategy:
        if not isinstance(strategy["context_minutes"], list):
            raise ValueError("context_minutes must be an array")
        strategy["context_minutes"] = tuple(strategy["context_minutes"])
    data["strategy"] = _strict(StrategyConfig, strategy)
    data["risk"] = _strict(RiskConfig, data.pop("risk", {}))
    if "symbols" in data:
        if not isinstance(data["symbols"], list):
            raise ValueError("symbols must be an array of exact contract IDs")
        data["symbols"] = tuple(data["symbols"])
    return _strict(Settings, data).validate()


def save_settings(settings: Settings, path: Path) -> None:
    settings.validate()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(asdict(settings), indent=2, allow_nan=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
