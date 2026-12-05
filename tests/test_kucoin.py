import base64
from decimal import Decimal
import hashlib
import hmac

import httpx
import pytest

from kucoin_bot.kucoin import (
    Credentials,
    DataIntegrityError,
    KucoinClient,
    KucoinError,
    MutationDisabled,
    RateLimiter,
    UnknownOutcome,
)


NOW = 1_800_000_000_000


def metadata(**overrides):
    return (
        dict(
            symbol="XBTUSDTM",
            baseCurrency="XBT",
            quoteCurrency="USDT",
            settleCurrency="USDT",
            isInverse=False,
            isQuanto=True,
            status="Open",
            expireDate=None,
            multiplier="0.001",
            lotSize=1,
            tickSize="0.1",
            maxOrderQty=1000000,
            marketMaxOrderQty=1000000,
            maxLeverage=125,
            maintainMargin="0.004",
            takerFeeRate="0.0006",
            makerFeeRate="0.0002",
            turnoverOf24h="500000000",
            markPrice="50000",
            fundingFeeRate="0.0001",
            currentFundingRateGranularity=14400000,
            nextFundingRateDateTime=NOW + 14400000,
        )
        | overrides
    )


def response(data, status=200, code="200000", headers=None):
    return httpx.Response(status, json={"code": code, "data": data}, headers=headers)


def client(handler, **kwargs):
    def route(request):
        if request.url.path == "/api/v1/timestamp":
            return response(NOW)
        return handler(request)

    return KucoinClient(
        transport=httpx.MockTransport(route),
        clock=lambda: NOW,
        sleeper=lambda _: None,
        limiter=RateLimiter(seconds_per_weight=0, sleeper=lambda _: None),
        **kwargs,
    )


def credentials():
    return Credentials("test-key", "test-secret", "test-passphrase")


def order(instrument, **overrides):
    return (
        dict(
            clientOid="kcf-test-1",
            symbol=instrument.symbol,
            marginMode="ISOLATED",
            positionSide="BOTH",
            leverage=3,
            size=1,
            side="buy",
            type="limit",
            price="50000.1",
            timeInForce="IOC",
            reduceOnly=False,
        )
        | overrides
    )


def test_signature_uses_exact_body_and_hashed_passphrase():
    cred = credentials()
    body = '{"symbol":"XBTUSDTM","size":1}'
    headers = cred.headers("post", "/api/v1/orders", body, NOW)
    expected = base64.b64encode(
        hmac.new(b"test-secret", (str(NOW) + "POST/api/v1/orders" + body).encode(), hashlib.sha256).digest()
    ).decode()
    assert headers["KC-API-SIGN"] == expected
    assert (
        headers["KC-API-PASSPHRASE"]
        == base64.b64encode(hmac.new(b"test-secret", b"test-passphrase", hashlib.sha256).digest()).decode()
    )
    assert all(secret not in repr(cred) for secret in ("test-key", "test-secret", "test-passphrase"))


def test_contract_units_and_quanto_do_not_exclude_usdt_linear():
    with client(
        lambda r: response(
            [
                metadata(),
                metadata(symbol="XBTUSDM", settleCurrency="XBT", isInverse=True),
                metadata(symbol="EXPUSDTM", expireDate=NOW + 1000),
                metadata(symbol="CLOSEUSDTM", status="Closed"),
            ]
        )
    ) as api:
        contracts = api.contracts()
    assert list(contracts) == ["XBTUSDTM"]
    assert contracts["XBTUSDTM"].quantity(15) == Decimal("0.015")
    assert contracts["XBTUSDTM"].funding_interval_ms == 14400000


def test_broken_supported_contract_metadata_fails_closed():
    with client(lambda r: response([metadata(multiplier="NaN")])) as api:
        with pytest.raises(DataIntegrityError):
            api.contracts()


def test_quote_combines_exchange_timestamps_not_retrieval_time():
    def route(r):
        if r.url.path.endswith("ticker"):
            return response(
                dict(
                    symbol="XBTUSDTM",
                    bestBidPrice="50000",
                    bestAskPrice="50000.1",
                    bestBidSize=10,
                    bestAskSize=20,
                    ts=(NOW - 2000) * 1000000,
                )
            )
        return response(dict(symbol="XBTUSDTM", timePoint=NOW - 500, value="50000.05"))

    with client(route) as api:
        quote = api.quote("XBTUSDTM")
    assert quote.timestamp == NOW - 2000
    assert quote.bid_size == 10
    assert quote.mark == Decimal("50000.05")


def test_candle_pagination_closed_ohlc_order_and_reversed_pages():
    minutes, interval = 5, 300000
    end = NOW - NOW % interval
    start = end - 501 * interval
    calls = []

    def route(r):
        a, b = int(r.url.params["from"]), int(r.url.params["to"])
        calls.append((a, b))
        rows = [[t, 100, 110, 90, 105, 5, 500] for t in range(a, b + 1, interval)]
        return response(list(reversed(rows)))

    with client(route) as api:
        rows = api.candles("XBTUSDTM", minutes, start, end, require_contiguous=True)
    assert len(calls) == 3
    assert len(rows) == 501 and rows[0].timestamp == start
    assert (rows[0].open, rows[0].high, rows[0].low, rows[0].close) == (100, 110, 90, 105)
    assert rows[-1].timestamp + interval == end


@pytest.mark.parametrize("bars", [300, 501])
@pytest.mark.parametrize("return_latest", [False, True])
def test_candle_history_survives_server_cap_of_200_rows(bars, return_latest):
    minutes, interval = 15, 900000
    end = NOW - NOW % interval
    start = end - bars * interval
    calls = []

    def route(request):
        first, last = int(request.url.params["from"]), int(request.url.params["to"])
        calls.append((first, last))
        available = [[t, 100, 110, 90, 105, 5, 500] for t in range(first, last + 1, interval)]
        capped = available[-200:] if return_latest else available[:200]
        return response(list(reversed(capped)))

    with client(route) as api:
        rows = api.candles("XBTUSDTM", minutes, start, end, require_contiguous=True)

    assert [row.timestamp for row in rows] == list(range(start, end, interval))
    assert len(calls) == (bars + 199) // 200
    assert all(last - first + 1 <= 200 * interval for first, last in calls)
    assert calls[0][0] == start and calls[-1][1] == end - 1
    assert all(next_first == last + 1 for (_, last), (next_first, _) in zip(calls, calls[1:]))


def test_candle_pagination_keeps_a_real_gap_at_page_boundary_visible():
    minutes, interval = 15, 900000
    end = NOW - NOW % interval
    start = end - 501 * interval
    missing = start + 200 * interval

    def route(request):
        first, last = int(request.url.params["from"]), int(request.url.params["to"])
        available = [[t, 100, 110, 90, 105, 5, 500] for t in range(first, last + 1, interval) if t != missing]
        return response(available[:200])

    with client(route) as api:
        rows = api.candles("XBTUSDTM", minutes, start, end)
        assert len(rows) == 500
        assert missing not in {row.timestamp for row in rows}
        with pytest.raises(DataIntegrityError, match="Missing closed candle intervals"):
            api.candles("XBTUSDTM", minutes, start, end, require_contiguous=True)


def test_unclosed_candle_excluded_and_gap_rejected_when_requested():
    interval = 300000
    current = NOW - NOW % interval
    rows = [[current - 2 * interval, 100, 102, 98, 101, 1], [current, 100, 102, 98, 101, 1]]
    with client(lambda r: response(rows)) as api:
        assert len(api.candles("XBTUSDTM", 5, current - 2 * interval, current + interval)) == 1
        with pytest.raises(DataIntegrityError, match="Missing closed"):
            api.candles("XBTUSDTM", 5, current - 2 * interval, current + interval, require_contiguous=True)


def test_read_retries_bounded_and_auth_failure_not_retried():
    calls = []

    def route(r):
        calls.append(r)
        return response([], status=503, code="500000") if len(calls) < 3 else response([metadata()])

    with client(route) as api:
        assert api.contracts()
    assert len(calls) == 3
    calls.clear()
    with client(
        lambda r: calls.append(r) or response(None, status=401, code="400005"), credentials=credentials()
    ) as api:
        with pytest.raises(KucoinError) as exc:
            api.get_order("hello")
    assert exc.value.code == "400005" and len(calls) == 1


def test_mutation_timeout_duplicate_or_5xx_never_retries():
    for mode in ("timeout", "duplicate", "server"):
        submitted = []

        def route(r):
            if r.method == "GET":
                return response([metadata()])
            submitted.append(r)
            if mode == "timeout":
                raise httpx.ReadTimeout("request may have succeeded")
            return response(
                None,
                status=200 if mode == "duplicate" else 500,
                code="300018" if mode == "duplicate" else "500000",
            )

        with client(route, credentials=credentials(), allow_mutations=True) as api:
            spec = api.contracts()["XBTUSDTM"]
            with pytest.raises(UnknownOutcome):
                api.submit_order(order(spec), spec)
        assert len(submitted) == 1


def test_default_read_only_guard_and_tick_rejection_happen_before_network():
    calls = []
    with client(lambda r: calls.append(r) or response([metadata()]), credentials=credentials()) as api:
        spec = api.contracts()["XBTUSDTM"]
        with pytest.raises(MutationDisabled):
            api.submit_order(order(spec), spec)
        with pytest.raises(ValueError, match="tick"):
            api.submit_order(order(spec, price="50000.15"), spec)
    assert len(calls) == 1


def test_serialized_body_matches_signature_and_query_signing():
    requests = []

    def route(r):
        requests.append(r)
        if r.method == "GET":
            return response([metadata()])
        return response({"orderId": "123", "clientOid": "kcf-test-1"})

    with client(route, credentials=credentials(), allow_mutations=True) as api:
        spec = api.contracts()["XBTUSDTM"]
        api.submit_order(order(spec), spec)
    sent = requests[-1]
    assert b'"size":1' in sent.content and b": " not in sent.content
    headers = credentials().headers("POST", "/api/v1/orders", sent.content.decode(), NOW)
    assert sent.headers["KC-API-SIGN"] == headers["KC-API-SIGN"]
    assert sent.url.host == "api-futures.kucoin.com"


def test_funding_normalizes_ms_and_keeps_actual_interval_without_mark():
    events = [
        {"symbol": "XBTUSDTM", "fundingRate": -0.0001, "timepoint": NOW - 1000},
        {"symbol": "XBTUSDTM", "fundingRate": 0.0002, "timepoint": NOW - 3600000},
    ]
    with client(lambda r: response(events)) as api:
        result = api.funding_history("XBTUSDTM", NOW - 7200000, NOW)
    assert [e["timepoint"] for e in result] == [NOW - 3600000, NOW - 1000]
    assert result[-1]["fundingRate"] == "-0.0001"
    assert "mark_price" not in result[-1]


def test_private_order_pagination_cannot_silently_drop_second_page():
    pages = []

    def route(r):
        page = int(r.url.params["currentPage"])
        pages.append(page)
        return response({"items": [{"id": str(page)}], "currentPage": page, "totalPage": 2})

    with client(route, credentials=credentials()) as api:
        result = api.open_orders()
    assert pages == [1, 2] and len(result) == 2


def test_position_v2_array_and_finite_quantity_validation():
    with client(
        lambda r: response([{"symbol": "XBTUSDTM", "currentQty": "3"}]), credentials=credentials()
    ) as api:
        assert api.positions("XBTUSDTM")[0]["currentQty"] == "3"
    with client(
        lambda r: response({"symbol": "XBTUSDTM", "currentQty": 3}), credentials=credentials()
    ) as api:
        with pytest.raises(DataIntegrityError):
            api.positions("XBTUSDTM")


def test_clock_large_skew_blocks_private_requests():
    api = KucoinClient(
        credentials(),
        transport=httpx.MockTransport(lambda r: response(NOW + 60000)),
        clock=lambda: NOW,
        limiter=RateLimiter(seconds_per_weight=0),
    )
    with api, pytest.raises(KucoinError, match="30 seconds"):
        api.get_order("id")
