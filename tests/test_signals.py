from dataclasses import replace
import json
import math

import pytest

from kucoin_bot.config import Settings
from kucoin_bot.domain import Candle, Direction, Instrument, dec
from kucoin_bot.signals import evaluate_signal, validate_candles


def instrument():
    return Instrument(
        "XBTUSDTM",
        "XBT",
        dec(".001"),
        1,
        dec(".01"),
        1_000_000,
        1_000_000,
        dec(100),
        dec(".005"),
        dec(".0006"),
        dec(".0002"),
    )


def frames(direction=1):
    at = 1_800_000_000_000
    datasets = {}
    for minutes in (15, 60, 240):
        rows = []
        for i in range(300):
            price = 100 + direction * (i * 0.02 + (0.4 * math.sin(i * 1.9) if minutes == 15 else 0))
            rows.append(
                Candle(
                    at - (300 - i) * minutes * 60_000,
                    price - direction * 0.03,
                    price + 0.5,
                    price - 0.5,
                    price,
                    100,
                )
            )
        datasets[minutes] = rows
    return at, datasets


def breakout(direction=1):
    at, datasets = frames(direction)
    bars = datasets[15]
    previous = bars[-1]
    if direction == 1:
        level = max(c.high for c in bars[-21:-1])
        bars[-1] = Candle(previous.timestamp, level - 0.4, level + 0.3, level - 0.7, level + 0.2, 200)
    else:
        level = min(c.low for c in bars[-21:-1])
        bars[-1] = Candle(previous.timestamp, level + 0.4, level + 0.7, level - 0.3, level - 0.2, 200)
    return at, datasets


@pytest.mark.parametrize("direction", [1, -1])
def test_both_directions_require_and_preserve_fresh_breakout(direction):
    at, data = breakout(direction)
    result = evaluate_signal(instrument(), data, Settings(), at)
    assert result.status == "READY"
    assert result.setup == "BREAKOUT"
    assert result.direction == (Direction.LONG if direction == 1 else Direction.SHORT)
    assert direction * (result.entry - result.stop) > 0
    assert direction * (result.target - result.entry) > 0
    assert result.expires_ms > at
    assert result.signal_id == evaluate_signal(instrument(), data, Settings(), at + 100).signal_id


def test_trend_state_is_not_a_new_trade():
    at, data = frames()
    result = evaluate_signal(instrument(), data, Settings(), at)
    assert result.status == "WATCH"
    assert not result.signal_id


@pytest.mark.parametrize("direction", [1, -1])
def test_pullback_requires_retracement_and_resumption_with_room(direction):
    at, data = frames()
    bars = data[15]
    bars[-10] = replace(bars[-10], high=110.8)
    bars[-2] = Candle(bars[-2].timestamp, 106.2, 106.3, 105.05, 105.4, 100)
    bars[-1] = Candle(bars[-1].timestamp, 105.45, 106.6, 105.4, 106.5, 120)
    if direction == -1:
        data = {
            m: [
                Candle(c.timestamp, 200 - c.open, 200 - c.low, 200 - c.high, 200 - c.close, c.volume)
                for c in rows
            ]
            for m, rows in data.items()
        }
    result = evaluate_signal(instrument(), data, Settings(), at)
    assert result.status == "READY"
    assert result.setup == "PULLBACK"
    assert result.direction.sign == direction
    data[15][-1] = replace(data[15][-1], close=data[15][-1].open)
    assert evaluate_signal(instrument(), data, Settings(), at).status != "READY"


def test_restart_window_and_long_history_produce_identical_decision():
    at, data = breakout()
    before = evaluate_signal(instrument(), data, Settings(), at)
    for minutes, rows in data.items():
        rows.insert(0, Candle(rows[0].timestamp - minutes * 60000, 40, 41, 39, 40, 100))
    assert evaluate_signal(instrument(), data, Settings(), at) == before


def test_unavailable_volume_baseline_blocks_with_json_safe_features():
    at, data = breakout()
    data[15] = [replace(c, volume=0) for c in data[15]]
    result = evaluate_signal(instrument(), data, Settings(), at)
    assert result.status == "BLOCKED"
    assert result.features["volume_ratio"] is None
    json.dumps(result.features, allow_nan=False)


def test_breakout_cannot_replace_missing_volume_with_indicator_points():
    at, data = breakout()
    data[15][-1] = replace(data[15][-1], volume=10)
    result = evaluate_signal(instrument(), data, Settings(), at)
    assert result.status != "READY"


def test_mutating_future_candles_does_not_change_historical_signal():
    at, data = breakout()
    before = evaluate_signal(instrument(), data, Settings(), at)
    for minutes, bars in data.items():
        bars.append(Candle(at, 1, 1000, 0.1, 0.2, 1_000_000))
    after = evaluate_signal(instrument(), data, Settings(), at)
    assert after == before


def test_unclosed_breakout_cannot_be_used():
    at, data = breakout()
    outcome = evaluate_signal(instrument(), data, Settings(), at - 1)
    assert outcome.status != "READY"


def test_stale_context_fails_closed_even_if_internal_history_continuous():
    at, data = breakout()
    data[240] = [replace(bar, timestamp=bar.timestamp - 240 * 60_000) for bar in data[240]]
    result = evaluate_signal(instrument(), data, Settings(), at)
    assert result.status == "BLOCKED"
    assert "Stale" in result.reasons[0]


def test_context_disagreement_blocks_directional_entry():
    at, data = breakout()
    _, down = frames(-1)
    data[240] = down[240]
    outcome = evaluate_signal(instrument(), data, Settings(), at)
    assert outcome.status == "NO_TRADE"
    assert outcome.direction is None


@pytest.mark.parametrize(
    "change",
    [
        {"close": float("nan")},
        {"open": float("inf")},
        {"volume": -1},
        {"low": 0},
        {"high": 1},
        {"timestamp": 1},
        {"timestamp": True},
    ],
)
def test_invalid_candle_values_are_rejected(change):
    bars = [Candle(0, 100, 102, 98, 101, 1)]
    bars[0] = replace(bars[0], **change)
    with pytest.raises(ValueError):
        validate_candles(bars, 15)


@pytest.mark.parametrize("timestamps", [[0, 0], [900000, 0], [0, 1800000]])
def test_duplicate_out_of_order_and_missing_candles_fail(timestamps):
    with pytest.raises(ValueError):
        validate_candles([Candle(t, 100, 102, 98, 101, 1) for t in timestamps], 15)


def test_still_open_candle_fails_explicit_validator():
    with pytest.raises(ValueError, match="Unclosed"):
        validate_candles([Candle(0, 100, 101, 99, 100, 1)], 15, at_ms=1)


def test_continuing_breakout_does_not_get_fresh_event_each_new_high():
    at, data = breakout()
    bars = data[15]
    # Move the current breakout into the previous slot, and add a new high.
    prior = replace(bars[-1], timestamp=bars[-2].timestamp)
    bars[-2] = prior
    bars[-1] = Candle(at - 900000, prior.close, prior.high + 0.3, prior.low + 0.1, prior.close + 0.2, 200)
    outcome = evaluate_signal(instrument(), data, Settings(), at)
    assert outcome.status != "READY"


def test_excessive_structural_distance_is_rejected_not_tightened():
    at, data = breakout()
    data[15][-3] = replace(data[15][-3], low=90)
    outcome = evaluate_signal(instrument(), data, Settings(), at)
    assert outcome.status != "READY"
