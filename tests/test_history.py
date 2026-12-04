import json

import pytest

from kucoin_bot.config import Settings
from kucoin_bot.domain import Candle
from kucoin_bot.history import HistoryStore, prepare_history
from test_signals import instrument


def bars(first, last, minutes):
    return [Candle(t, 100, 101, 99, 100, 100) for t in range(first, last, minutes * 60000)]


def test_history_round_trip_with_exact_venue_identity(tmp_path):
    store = HistoryStore(tmp_path)
    rows = bars(0, 900000 * 3, 15)
    metadata = store.save("XBTUSDTM", 15, rows, instrument())
    assert store.load("XBTUSDTM", 15) == rows
    assert metadata["venue"] == "kucoin_futures_classic"
    assert metadata["settlement"] == "USDT"
    assert (
        metadata["instrument_snapshot"]["multiplier"] == ".001"
        or metadata["instrument_snapshot"]["multiplier"] == "0.001"
    )


def test_history_tampering_rejected(tmp_path):
    store = HistoryStore(tmp_path)
    store.save("XBTUSDTM", 15, bars(0, 900000 * 3, 15))
    blob = next(tmp_path.rglob("*.csv"))
    blob.write_bytes(blob.read_bytes().replace(b"100", b"999", 1))
    with pytest.raises(ValueError, match="checksum"):
        store.load("XBTUSDTM", 15)


def test_spot_or_other_exchange_manifest_cannot_be_used(tmp_path):
    store = HistoryStore(tmp_path)
    store.save("XBTUSDTM", 15, bars(0, 900000 * 3, 15))
    pointer = next(tmp_path.rglob("latest.json"))
    meta = json.loads(pointer.read_text())
    meta["venue"] = "kucoin_spot"
    pointer.write_text(json.dumps(meta))
    with pytest.raises(ValueError, match="identity"):
        store.load("XBTUSDTM", 15)


def test_unsafe_symbol_is_not_a_filesystem_path(tmp_path):
    with pytest.raises(ValueError):
        HistoryStore(tmp_path).load("../../config", 15)


def test_prepare_downloads_warmup_and_reuses_complete_history(tmp_path):
    start = 1_800_000_000_000
    end = start + 14400000
    calls = []

    class Client:
        def candles(self, symbol, minutes, first, last):
            calls.append((minutes, first, last))
            return bars(first, last, minutes)

    store = HistoryStore(tmp_path)
    result = prepare_history(Client(), store, instrument(), Settings(), start, end, at_ms=end)
    assert len(calls) == 3
    assert calls[2][1] == start - 300 * 240 * 60000
    prepare_history(Client(), store, instrument(), Settings(), start, end, at_ms=end)
    assert len(calls) == 3
    assert result["start_ms"] == start


def test_prepare_refuses_partial_exchange_response(tmp_path):
    start, end = 1_800_000_000_000, 1_800_014_400_000

    class Client:
        def candles(self, symbol, minutes, first, last):
            return bars(first, last, minutes)[1:]

    with pytest.raises(ValueError):
        prepare_history(Client(), HistoryStore(tmp_path), instrument(), Settings(), start, end, at_ms=end)


def test_prepare_refuses_unclosed_end(tmp_path):
    class Client:
        def candles(self, *args):
            raise AssertionError("must reject before network")

    start, end = 1_800_000_000_000, 1_800_014_400_000
    with pytest.raises(ValueError, match="latest completed"):
        prepare_history(Client(), HistoryStore(tmp_path), instrument(), Settings(), start, end, at_ms=end - 1)


def test_duplicate_input_is_not_silently_deduplicated(tmp_path):
    rows = bars(0, 900000 * 3, 15)
    with pytest.raises(ValueError):
        HistoryStore(tmp_path).save("XBTUSDTM", 15, [*rows, rows[-1]])
