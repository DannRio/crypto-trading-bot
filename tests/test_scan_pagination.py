"""Exercise actual REST decoding, pagination, signals and risk admission together."""

from collections import defaultdict
from dataclasses import replace

import httpx
import pytest

from kucoin_bot.config import Settings
from kucoin_bot.domain import RiskSnapshot, dec, primitive
from kucoin_bot.kucoin import KucoinClient, RateLimiter
from kucoin_bot.service import Scanner
from kucoin_bot.signals import evaluate_signal
from test_kucoin import metadata, response
from test_signals import breakout


def capped_venue(*, market_count=1, return_latest=False, missing_timeframe=None):
    """A public-only HTTP fixture with at most 200 candles in each response."""
    at, complete_history = breakout()
    histories = {minutes: list(rows) for minutes, rows in complete_history.items()}
    if missing_timeframe is not None:
        histories[missing_timeframe].pop(50)
    last = dec(complete_history[15][-1].close)
    symbols = ["XBTUSDTM", *(f"TEST{i:02d}USDTM" for i in range(1, market_count))]
    served = defaultdict(set)
    quote_calls = []

    def route(request):
        assert request.method == "GET", "Scanning must never mutate exchange state"
        path = request.url.path
        if path == "/api/v1/timestamp":
            return response(at)
        if path == "/api/v1/contracts/active":
            return response(
                [
                    metadata(
                        symbol=symbol,
                        tickSize="0.01",
                        markPrice=str(last),
                        turnoverOf24h=str(500_000_000 - index * 1_000_000),
                    )
                    for index, symbol in enumerate(symbols)
                ]
            )
        if path == "/api/v1/kline/query":
            symbol = request.url.params["symbol"]
            minutes = int(request.url.params["granularity"])
            start, end = int(request.url.params["from"]), int(request.url.params["to"])
            rows = [bar for bar in histories[minutes] if start <= bar.timestamp <= end]
            rows = rows[-200:] if return_latest else rows[:200]
            served[symbol, minutes].update(bar.timestamp for bar in rows)
            return response(
                [
                    [bar.timestamp, bar.open, bar.high, bar.low, bar.close, bar.volume]
                    for bar in reversed(rows)
                ]
            )
        if path == "/api/v1/ticker":
            symbol = request.url.params["symbol"]
            quote_calls.append(symbol)
            return response(
                dict(
                    symbol=symbol,
                    bestBidPrice=str(last - dec("0.005")),
                    bestAskPrice=str(last + dec("0.005")),
                    bestBidSize=1_000_000,
                    bestAskSize=1_000_000,
                    ts=at * 1_000_000,
                )
            )
        for symbol in symbols:
            if path == f"/api/v1/mark-price/{symbol}/current":
                return response(dict(symbol=symbol, timePoint=at, value=str(last)))
        pytest.fail(f"Unexpected exchange request: {path}")

    client = KucoinClient(
        transport=httpx.MockTransport(route),
        clock=lambda: at,
        sleeper=lambda _: None,
        limiter=RateLimiter(seconds_per_weight=0, sleeper=lambda _: None),
    )
    return client, at, complete_history, symbols, served, quote_calls


@pytest.mark.parametrize("return_latest", [False, True])
@pytest.mark.parametrize("market_count", [1, 25])
def test_scanner_retains_full_warmup_when_rest_responses_are_capped(market_count, return_latest):
    client, at, histories, symbols, served, quote_calls = capped_venue(
        market_count=market_count, return_latest=return_latest
    )
    settings = replace(Settings(), auto_universe=True, max_markets=market_count)
    snapshot = RiskSnapshot(dec(10_000), dec(10_000))
    with client:
        scanner = Scanner(client, settings)
        accepted, rejected = scanner.universe()
        assert accepted == symbols
        assert not rejected
        for symbol in accepted:
            result = scanner.analyze(symbol, snapshot, at_ms=at)
            assert result["status"] == "READY", result["reasons"]
            assert result["signal"]["regime"] == "BULLISH"
            # The complete 300-candle result must match the independent evaluator;
            # reducing warmup or changing entry gates would not repair pagination.
            expected = evaluate_signal(scanner.instruments[symbol], histories, settings, at)
            assert result["signal"] == primitive(expected)
            assert result["plan"] is not None
            assert dec(result["plan"]["risk_usdt"]) <= dec(25)
            for minutes, bars in histories.items():
                assert served[symbol, minutes] == {bar.timestamp for bar in bars}
    assert quote_calls == symbols


@pytest.mark.parametrize("missing_timeframe", [15, 60, 240])
def test_pagination_does_not_turn_genuinely_missing_history_into_an_entry(missing_timeframe):
    client, at, _, _, _, quote_calls = capped_venue(missing_timeframe=missing_timeframe)
    with client:
        scanner = Scanner(client, replace(Settings(), symbols=("XBTUSDTM",)))
        assert scanner.universe() == (["XBTUSDTM"], [])
        result = scanner.analyze("XBTUSDTM", RiskSnapshot(dec(10_000), dec(10_000)), at_ms=at)
    assert result["status"] == "BLOCKED"
    assert result["signal"]["regime"] == "UNKNOWN"
    assert result["plan"] is None
    assert result["reasons"] == [f"Need 300 {missing_timeframe}m candles; received 299"]
    assert not quote_calls
