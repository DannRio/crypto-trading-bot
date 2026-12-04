"""Closed-candle trend events. Conditions are hypotheses, never win probabilities."""

from __future__ import annotations

from dataclasses import replace
import math

import numpy as np
import pandas as pd

from kucoin_bot.config import Settings
from kucoin_bot.domain import Candle, Direction, Instrument, Signal, dec, fingerprint


def validate_candles(
    candles: list[Candle],
    minutes: int,
    at_ms: int | None = None,
    min_rows: int = 1,
    require_fresh: bool = True,
) -> list[Candle]:
    """Validate a strictly ordered, continuous series of candle OPEN timestamps.

    Callers must select the desired *closed* snapshot first. Supplying a future
    or in-progress row is an error here rather than silent acceptance.
    """
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes <= 0:
        raise ValueError("Candle interval must be positive integer minutes")
    if isinstance(min_rows, bool) or not isinstance(min_rows, int) or min_rows < 1:
        raise ValueError("Minimum history rows must be a positive integer")
    if at_ms is not None and (isinstance(at_ms, bool) or not isinstance(at_ms, int) or at_ms < 0):
        raise ValueError("Decision time must be a nonnegative UTC millisecond integer")
    if len(candles) < min_rows:
        raise ValueError(f"Need {min_rows} {minutes}m candles; received {len(candles)}")
    interval = minutes * 60_000
    previous = None
    for bar in candles:
        timestamp = bar.timestamp
        if (
            isinstance(timestamp, bool)
            or not isinstance(timestamp, int)
            or timestamp < 0
            or timestamp % interval
        ):
            raise ValueError(f"Invalid or misaligned {minutes}m candle timestamp")
        if previous is not None and timestamp != previous + interval:
            raise ValueError(f"Missing, duplicate or unordered {minutes}m candle at {timestamp}")
        values = (bar.open, bar.high, bar.low, bar.close, bar.volume)
        if any(
            isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values
        ):
            raise ValueError("Candle values must be finite numbers")
        if min(bar.open, bar.high, bar.low, bar.close) <= 0 or bar.volume < 0:
            raise ValueError("Prices must be positive and volume nonnegative")
        if not bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high:
            raise ValueError("Invalid OHLC relationships")
        if at_ms is not None and timestamp + interval > at_ms:
            raise ValueError("Unclosed candle cannot be used by a decision")
        previous = timestamp
    if candles and at_ms is not None and require_fresh:
        expected_open = (at_ms // interval) * interval - interval
        if candles[-1].timestamp != expected_open:
            raise ValueError(f"Stale {minutes}m history: latest expected closed candle is missing")
    return list(candles)


def closed_candles(candles: list[Candle], minutes: int, at_ms: int) -> list[Candle]:
    """Exclude future information, preserving original order for validation."""
    return [c for c in candles if c.timestamp + minutes * 60_000 <= at_ms]


def indicators(candles: list[Candle], settings: Settings) -> pd.DataFrame:
    """Finite trailing-window indicators, identical in scanner and research."""
    s = settings.strategy
    frame = pd.DataFrame([vars(c) for c in candles[-s.history_bars :]])
    close = frame.close
    frame["ema_fast"] = close.ewm(span=s.ema_fast, adjust=False, min_periods=s.ema_fast).mean()
    frame["ema_slow"] = close.ewm(span=s.ema_slow, adjust=False, min_periods=s.ema_slow).mean()
    change = close.diff()
    gain = change.clip(lower=0).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    loss = (-change.clip(upper=0)).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    ratio = gain / loss.replace(0, np.nan)
    rsi = 100 - 100 / (1 + ratio)
    rsi = rsi.mask((loss == 0) & (gain > 0), 100).mask((loss == 0) & (gain == 0), 50)
    frame["rsi"] = rsi
    tr = pd.concat(
        [frame.high - frame.low, (frame.high - close.shift()).abs(), (frame.low - close.shift()).abs()],
        axis=1,
    ).max(axis=1)
    frame["atr"] = tr.ewm(alpha=1 / s.atr_period, adjust=False, min_periods=s.atr_period).mean()
    frame["volume_ratio"] = frame.volume / frame.volume.shift().rolling(20).mean().replace(0, np.nan)
    return frame


def _regime(frame: pd.DataFrame) -> str:
    last, prior = frame.iloc[-1], frame.iloc[-11]
    if last.close > last.ema_fast > last.ema_slow and last.ema_fast > prior.ema_fast:
        return "BULLISH"
    if last.close < last.ema_fast < last.ema_slow and last.ema_fast < prior.ema_fast:
        return "BEARISH"
    return "TRANSITION"


def evaluate_signal(
    instrument: Instrument,
    candles: dict[int, list[Candle]],
    settings: Settings,
    at_ms: int,
) -> Signal:
    """Evaluate one fresh breakout or pullback after every required candle closes.

    Validation failures produce BLOCKED, never a directional fallback. An EMA
    trend alone returns WATCH. Event identity is anchored to the entry candle;
    the service/broker retains attempted identities across restarts.
    """
    settings.validate()
    if isinstance(at_ms, bool) or not isinstance(at_ms, int) or at_ms < 0:
        raise ValueError("Decision time must be a nonnegative UTC millisecond integer")
    s = settings.strategy
    interval = s.entry_minutes * 60_000
    decision_close = (at_ms // interval) * interval
    baseline = Signal(
        symbol=instrument.symbol,
        status="NO_TRADE",
        direction=None,
        regime="UNKNOWN",
        setup="",
        signal_id="",
        observed_ms=at_ms,
        expires_ms=decision_close + interval * s.expiry_bars,
    )
    frames = {}
    try:
        for minutes in (s.entry_minutes, *s.context_minutes):
            if minutes not in candles:
                raise ValueError(f"Missing {minutes}m history")
            snapshot = closed_candles(candles[minutes], minutes, decision_close)
            # Bounded trailing windows make restarting and historical replay agree.
            snapshot = snapshot[-s.history_bars :]
            validate_candles(snapshot, minutes, decision_close, min_rows=s.history_bars)
            frames[minutes] = indicators(snapshot, settings)
    except (TypeError, ValueError, AttributeError) as exc:
        return replace(baseline, status="BLOCKED", reasons=(str(exc),))

    contexts = {str(m): _regime(frames[m]) for m in s.context_minutes}
    if all(x == "BULLISH" for x in contexts.values()):
        direction, regime = Direction.LONG, "BULLISH"
    elif all(x == "BEARISH" for x in contexts.values()):
        direction, regime = Direction.SHORT, "BEARISH"
    else:
        return replace(
            baseline,
            regime="TRANSITION",
            reasons=("Higher timeframes do not agree on a directional trend.",),
            features={"contexts": contexts},
        )

    frame = frames[s.entry_minutes]
    latest, previous = frame.iloc[-1], frame.iloc[-2]
    atr = float(latest.atr)
    numeric_features = {
        "rsi": float(latest.rsi),
        "atr": atr,
        "volume_ratio": float(latest.volume_ratio),
        "ema_fast": float(latest.ema_fast),
        "ema_slow": float(latest.ema_slow),
    }
    features = {
        "contexts": contexts,
        "decision_close_ms": decision_close,
        **{key: value if math.isfinite(value) else None for key, value in numeric_features.items()},
    }
    baseline = replace(baseline, status="WATCH", direction=direction, regime=regime, features=features)
    if atr <= 0 or any(value is None for key, value in features.items() if key in numeric_features):
        return replace(
            baseline,
            status="BLOCKED",
            reasons=("A required indicator or historical volume baseline is unavailable.",),
        )
    sign = direction.sign
    extension = sign * (float(latest.close) - float(latest.ema_fast)) / atr
    features["extension_atr"] = extension
    if not 0 <= extension <= s.max_extension_atr:
        return replace(baseline, reasons=("Entry price is outside the permitted EMA extension band.",))
    momentum = (
        (50 < latest.rsi <= 68 and latest.rsi >= previous.rsi)
        if sign == 1
        else (32 <= latest.rsi < 50 and latest.rsi <= previous.rsi)
    )
    if not momentum:
        return replace(baseline, reasons=("Directional RSI resumption is absent or overextended.",))

    lookback = s.breakout_lookback
    level = float(
        frame.iloc[-lookback - 1 : -1].high.max() if sign == 1 else frame.iloc[-lookback - 1 : -1].low.min()
    )
    previous_level = float(
        frame.iloc[-lookback - 2 : -2].high.max() if sign == 1 else frame.iloc[-lookback - 2 : -2].low.min()
    )
    breakout = (
        sign * (float(latest.close) - level) >= 0.1 * atr
        and sign * (float(previous.close) - previous_level) <= 0
        and float(latest.volume_ratio) >= s.volume_ratio
        and sign * (float(latest.close) - float(latest.open)) > 0
    )
    # A preceding impulse must exist before the pullback candle, and that candle
    # must actually retrace. Proximity to an EMA alone cannot qualify.
    preceding = frame.iloc[-8:-2]
    excursion = (preceding.high - preceding.ema_fast) if sign == 1 else (preceding.ema_fast - preceding.low)
    impulse = bool((excursion >= 0.75 * atr).any())
    touched = previous.low <= previous.ema_fast + 0.5 * atr and previous.high >= previous.ema_fast - 0.5 * atr
    retraced = (
        previous.close < previous.open and previous.low < frame.iloc[-3].low
        if sign == 1
        else previous.close > previous.open and previous.high > frame.iloc[-3].high
    )
    resumed = (
        latest.close > previous.high and latest.close > latest.open
        if sign == 1
        else latest.close < previous.low and latest.close < latest.open
    )
    held = previous.close >= previous.ema_slow if sign == 1 else previous.close <= previous.ema_slow
    pullback = impulse and touched and retraced and resumed and held
    if not breakout and not pullback:
        return replace(
            baseline,
            reasons=("Trend is aligned; waiting for a new breakout or completed pullback resumption.",),
        )

    setup = "BREAKOUT" if breakout else "PULLBACK"
    recent = frame.iloc[-4:]
    # Indicators use floating point; executable price geometry uses Decimal so
    # subtracting one tick cannot accidentally move a target by two ticks.
    entry, atr_value = dec(float(latest.close)), dec(atr)
    buffer = dec(s.stop_atr_buffer) * atr_value
    structural = (
        dec(float(recent.low.min())) - buffer if sign == 1 else dec(float(recent.high.max())) + buffer
    )
    minimum, maximum = dec(s.min_stop_atr) * atr_value, dec(s.max_stop_atr) * atr_value
    stop = min(structural, entry - minimum) if sign == 1 else max(structural, entry + minimum)
    distance = sign * (entry - stop)
    if not minimum <= distance <= maximum:
        return replace(
            baseline,
            setup=setup,
            reasons=("Structural invalidation is too distant; the stop was not tightened to force a trade.",),
        )
    target = entry + sign * dec(s.target_r) * distance
    if setup == "PULLBACK" and sign * (dec(level) - entry) > 0:
        target = (
            min(target, dec(level) - instrument.tick_size)
            if sign == 1
            else max(target, dec(level) + instrument.tick_size)
        )
        if sign * (target - entry) / distance <= dec(settings.risk.min_net_reward_risk):
            return replace(
                baseline, setup=setup, reasons=("Insufficient room before the opposing recent structure.",)
            )
    identity = fingerprint(
        {
            "symbol": instrument.symbol,
            "direction": direction.value,
            "setup": setup,
            "bar": int(latest.timestamp),
            "strategy": baseline.strategy_version,
            "policy": fingerprint(s),
        }
    )
    return replace(
        baseline,
        status="READY",
        setup=setup,
        signal_id=identity,
        entry=entry,
        stop=stop,
        target=target,
        atr=atr_value,
        reasons=(
            f"{', '.join(contexts)} minute trends align {direction.value.lower()}.",
            "Fresh volume breakout."
            if breakout
            else "Prior impulse, retracement and fresh resumption confirmed.",
            "Structural invalidation and target room satisfy the signal rules; executable sizing remains required.",
        ),
    )
