"""Native KuCoin Classic Futures REST adapter.

Public/read-only by default. Trading mutations require ``allow_mutations=True``;
the execution coordinator supplies the independent durable, plan-specific permit.
No request with an ambiguous mutation outcome is automatically retried.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from decimal import Decimal
import hashlib
import hmac
import json
import math
import os
import re
import threading
import time
from typing import Any, Callable, Mapping
from urllib.parse import quote, urlencode

import httpx

from kucoin_bot.domain import Candle, Instrument, Quote, dec, now_ms


BASE_URL = "https://api-futures.kucoin.com"
_SYMBOL = re.compile(r"^[A-Z0-9_]{2,40}$")
_CLIENT_OID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_GRANULARITIES = {1, 5, 15, 30, 60, 120, 240, 480, 720, 1440, 10080}
# Stay below Classic's documented 500-row upper bound so a server that
# caps responses at 200 cannot truncate an otherwise complete page.
_CANDLE_PAGE_SLOTS = 200


class KucoinError(RuntimeError):
    """Sanitized exchange or transport failure; response bodies are not logged."""

    def __init__(self, message: str, *, code: str = "", status: int = 0):
        super().__init__(message)
        self.code = code
        self.status = status


class DataIntegrityError(KucoinError):
    pass


class MutationDisabled(KucoinError):
    pass


class UnknownOutcome(KucoinError):
    """A mutation may have reached the exchange. Reconcile its original clientOid."""


@dataclass(frozen=True)
class Credentials:
    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)
    api_passphrase: str = field(repr=False)
    key_version: str = "2"

    def __post_init__(self):
        if not all(
            isinstance(x, str) and x.strip() for x in (self.api_key, self.api_secret, self.api_passphrase)
        ):
            raise ValueError("All three KuCoin credentials are required")
        if self.key_version != "2":
            raise ValueError("This adapter supports KuCoin API key version 2")

    @classmethod
    def from_env(cls, *, required: bool = False) -> Credentials | None:
        names = ("KUCOIN_API_KEY", "KUCOIN_API_SECRET", "KUCOIN_API_PASSPHRASE")
        values = [os.environ.get(name, "") for name in names]
        if not any(values):
            if required:
                raise ValueError("Set KUCOIN_API_KEY, KUCOIN_API_SECRET and KUCOIN_API_PASSPHRASE")
            return None
        return cls(*values)

    def headers(self, method: str, endpoint: str, body: str, timestamp_ms: int) -> dict[str, str]:
        timestamp = str(timestamp_ms)
        digest = hmac.new(
            self.api_secret.encode(), (timestamp + method.upper() + endpoint + body).encode(), hashlib.sha256
        ).digest()
        passphrase = hmac.new(self.api_secret.encode(), self.api_passphrase.encode(), hashlib.sha256).digest()
        return {
            "KC-API-KEY": self.api_key,
            "KC-API-SIGN": base64.b64encode(digest).decode(),
            "KC-API-TIMESTAMP": timestamp,
            "KC-API-PASSPHRASE": base64.b64encode(passphrase).decode(),
            "KC-API-KEY-VERSION": self.key_version,
            "Content-Type": "application/json",
        }


class RateLimiter:
    """Conservative weighted pacing shared by clients in this process.

    Server reset headers take precedence over fixed quota guesses. Workers on
    separate hosts must use a single gateway or a shared distributed limiter.
    """

    def __init__(
        self,
        *,
        seconds_per_weight: float = 0.025,
        sleeper: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.seconds_per_weight = seconds_per_weight
        self.sleeper = sleeper
        self.monotonic = monotonic
        self._next: dict[str, float] = {}
        self._lock = threading.Lock()

    def acquire(self, pool: str, weight: int) -> None:
        with self._lock:
            current = self.monotonic()
            start = max(current, self._next.get(pool, current))
            delay = start - current
            if delay > 30:
                raise KucoinError("Rate limit reset exceeds bounded request wait", code="429000")
            self._next[pool] = start + self.seconds_per_weight * weight
        if delay > 0:
            self.sleeper(delay)

    def observe(self, pool: str, headers: Mapping[str, str]) -> None:
        try:
            remaining = int(headers.get("gw-ratelimit-remaining", "-1"))
            reset = float(headers.get("gw-ratelimit-reset", "0")) / 1000
        except (TypeError, ValueError):
            return
        if remaining == 0 and reset > 0:
            with self._lock:
                self._next[pool] = max(self._next.get(pool, 0), self.monotonic() + min(reset, 120))


_SHARED_LIMITER = RateLimiter()


def _symbol(value: str) -> str:
    if not isinstance(value, str) or not _SYMBOL.fullmatch(value):
        raise ValueError("Use an exact KuCoin contract symbol")
    return value


def _integer(value: Any, name: str, *, minimum: int = 0) -> int:
    parsed = dec(value)
    if parsed != parsed.to_integral_value() or parsed < minimum:
        raise DataIntegrityError(f"Invalid integer field: {name}")
    return int(parsed)


def _object(value: Any, where: str) -> dict:
    if not isinstance(value, dict):
        raise DataIntegrityError(f"Unexpected exchange response for {where}")
    return value


def _array(value: Any, where: str) -> list:
    if not isinstance(value, list):
        raise DataIntegrityError(f"Unexpected exchange response for {where}")
    return value


class KucoinClient:
    def __init__(
        self,
        credentials: Credentials | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], int] = now_ms,
        sleeper: Callable[[float], None] = time.sleep,
        limiter: RateLimiter | None = None,
        max_retries: int = 2,
        timeout: float = 10.0,
        allow_mutations: bool = False,
    ):
        if not 0 <= max_retries <= 5 or not 0 < timeout <= 30:
            raise ValueError("Invalid bounded retry/timeout settings")
        self.credentials = credentials
        self.clock = clock
        self.sleeper = sleeper
        self.limiter = limiter or _SHARED_LIMITER
        self.max_retries = max_retries
        self.allow_mutations = allow_mutations
        self._offset_ms = 0
        self._synced_at_ms: int | None = None
        self._http = httpx.Client(
            base_url=BASE_URL,
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
            headers={"User-Agent": "kucoin-futures-bot/3.0.0", "Accept": "application/json"},
        )

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self) -> None:
        self._http.close()

    def __repr__(self) -> str:
        return f"KucoinClient(venue='classic_futures', authenticated={self.credentials is not None}, allow_mutations={self.allow_mutations})"

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        body: dict | None = None,
        private: bool = False,
        mutation: bool = False,
        weight: int = 1,
        pool: str | None = None,
    ) -> Any:
        method = method.upper()
        if not path.startswith("/api/") or "?" in path or "#" in path:
            raise ValueError("Invalid API path")
        if mutation and not self.allow_mutations:
            raise MutationDisabled("Live mutations are disabled; use the guarded execution coordinator")
        if private and self.credentials is None:
            raise KucoinError("Private API access requires credentials")
        if private and path != "/api/v1/timestamp":
            self.ensure_clock()
        query = {
            k: str(v).lower() if isinstance(v, bool) else str(v)
            for k, v in (params or {}).items()
            if v is not None
        }
        encoded = urlencode(query, quote_via=quote)
        url = path + ("?" + encoded if query else "")
        # KuCoin signs the unencoded query values, but sends a URL-encoded URL.
        sign_endpoint = path + ("?" + "&".join(f"{k}={v}" for k, v in query.items()) if query else "")
        payload = (
            ""
            if body is None
            else json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        )
        pool = pool or ("Futures" if private else "Public")
        for attempt in range((0 if mutation else self.max_retries) + 1):
            self.limiter.acquire(pool, weight)
            headers = {"Content-Type": "application/json"}
            if private:
                headers.update(
                    self.credentials.headers(method, sign_endpoint, payload, self.clock() + self._offset_ms)
                )
            try:
                response = self._http.request(
                    method, url, content=payload if payload else None, headers=headers
                )
            except httpx.TransportError:
                if mutation:
                    raise UnknownOutcome(
                        "Mutation transport failed; original clientOid must be reconciled"
                    ) from None
                if attempt == self.max_retries:
                    raise KucoinError("KuCoin transport failed after bounded read retries") from None
                self.sleeper(min(2.0, 0.25 * 2**attempt))
                continue
            self.limiter.observe(pool, response.headers)
            try:
                envelope = response.json()
            except (ValueError, UnicodeDecodeError):
                envelope = None
            code = str(envelope.get("code", "")) if isinstance(envelope, dict) else ""
            transient = (
                response.status_code in (408, 425, 429)
                or response.status_code >= 500
                or code in {"429000", "500000", "200002", "1015"}
            )
            if mutation and (transient or code == "300018" or envelope is None or not code):
                raise UnknownOutcome(
                    "Mutation outcome is uncertain; reconcile original clientOid",
                    code=code,
                    status=response.status_code,
                )
            if transient and not mutation and attempt < self.max_retries:
                try:
                    retry_after = max(
                        float(response.headers.get("Retry-After", "0")),
                        float(response.headers.get("gw-ratelimit-reset", "0")) / 1000,
                    )
                except ValueError:
                    retry_after = 0
                if retry_after > 30:
                    raise KucoinError(
                        "Exchange requested a longer cooldown; retry on a later cycle",
                        code=code,
                        status=response.status_code,
                    )
                self.sleeper(max(min(2.0, 0.25 * 2**attempt), retry_after))
                continue
            if response.status_code < 200 or response.status_code >= 300 or code != "200000":
                raise KucoinError(
                    "KuCoin rejected request" if code else "Unexpected KuCoin response",
                    code=code,
                    status=response.status_code,
                )
            if "data" not in envelope:
                if mutation:
                    raise UnknownOutcome(
                        "Mutation acknowledgement omitted data; reconcile original clientOid"
                    )
                raise DataIntegrityError("KuCoin response omitted data")
            return envelope["data"]
        raise KucoinError("Read retries exhausted")

    def sync_clock(self) -> int:
        before = self.clock()
        server = _integer(self._request("GET", "/api/v1/timestamp", weight=2), "server timestamp", minimum=1)
        after = self.clock()
        if after < before or after - before > 2000:
            raise KucoinError("Clock synchronization round trip exceeded two seconds")
        offset = server - (before + after) // 2
        if abs(offset) > 30_000:
            raise KucoinError("Local clock is more than 30 seconds from exchange; correct system time")
        self._offset_ms = offset
        self._synced_at_ms = after
        return server

    def ensure_clock(self) -> None:
        current = self.clock()
        if (
            self._synced_at_ms is None
            or current < self._synced_at_ms
            or current - self._synced_at_ms > 60_000
        ):
            self.sync_clock()

    def exchange_now_ms(self) -> int:
        self.ensure_clock()
        return self.clock() + self._offset_ms

    def contracts(self) -> dict[str, Instrument]:
        rows = _array(self._request("GET", "/api/v1/contracts/active", weight=3), "contract discovery")
        observed = self.clock()
        result = {}
        for raw in rows:
            row = _object(raw, "contract")
            if (
                row.get("settleCurrency") != "USDT"
                or row.get("quoteCurrency") != "USDT"
                or row.get("isInverse") is not False
                or row.get("status") != "Open"
                or row.get("expireDate") is not None
            ):
                continue
            try:
                instrument = Instrument(
                    symbol=_symbol(row["symbol"]),
                    base_currency=row["baseCurrency"],
                    multiplier=dec(row["multiplier"]),
                    lot_size=_integer(row["lotSize"], "lotSize", minimum=1),
                    tick_size=dec(row["tickSize"]),
                    max_order_qty=_integer(row["maxOrderQty"], "maxOrderQty", minimum=1),
                    market_max_order_qty=_integer(row["marketMaxOrderQty"], "marketMaxOrderQty", minimum=1),
                    max_leverage=dec(row["maxLeverage"]),
                    maintenance_margin=dec(row["maintainMargin"]),
                    taker_fee=dec(row["takerFeeRate"]),
                    maker_fee=dec(row["makerFeeRate"]),
                    turnover_24h=dec(row.get("turnoverOf24h", 0)),
                    mark_price=dec(row.get("markPrice", 0)),
                    funding_rate=dec(row.get("fundingFeeRate", 0)),
                    next_funding_ms=_integer(row["nextFundingRateDateTime"], "next funding")
                    if row.get("nextFundingRateDateTime")
                    else None,
                    funding_interval_ms=_integer(
                        row.get("currentFundingRateGranularity") or row.get("fundingRateGranularity"),
                        "funding interval",
                        minimum=1,
                    )
                    if row.get("currentFundingRateGranularity") or row.get("fundingRateGranularity")
                    else None,
                    observed_ms=observed,
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise DataIntegrityError("Malformed metadata for a supported contract") from exc
            if instrument.symbol in result:
                raise DataIntegrityError("Duplicate contract metadata")
            result[instrument.symbol] = instrument
        return result

    discover_contracts = contracts

    def quote(self, symbol: str) -> Quote:
        symbol = _symbol(symbol)
        ticker = _object(
            self._request("GET", "/api/v1/ticker", params={"symbol": symbol}, weight=2), "ticker"
        )
        mark = _object(self._request("GET", f"/api/v1/mark-price/{symbol}/current", weight=3), "mark price")
        if ticker.get("symbol") != symbol or mark.get("symbol") != symbol:
            raise DataIntegrityError("Quote symbol mismatch")
        try:
            # REST ticker ts is nanoseconds; mark timePoint is milliseconds.
            ticker_ms = _integer(ticker["ts"], "ticker timestamp", minimum=1) // 1_000_000
            mark_ms = _integer(mark["timePoint"], "mark timestamp", minimum=1)
            return Quote(
                symbol,
                dec(ticker["bestBidPrice"]),
                dec(ticker["bestAskPrice"]),
                dec(mark["value"]),
                min(ticker_ms, mark_ms),
                _integer(ticker["bestBidSize"], "bid size"),
                _integer(ticker["bestAskSize"], "ask size"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise DataIntegrityError("Invalid ticker/mark response") from exc

    def candles(
        self, symbol: str, minutes: int, start_ms: int, end_ms: int, *, require_contiguous: bool = False
    ) -> list[Candle]:
        symbol = _symbol(symbol)
        if isinstance(minutes, bool) or minutes not in _GRANULARITIES or start_ms < 0 or end_ms <= start_ms:
            raise ValueError("Invalid futures candle range/timeframe")
        interval = minutes * 60_000
        cutoff = min(end_ms, self.exchange_now_ms())
        cursor = start_ms
        result: dict[int, Candle] = {}
        if (end_ms - start_ms) / interval > 500_000:
            raise ValueError("Download at most 500,000 candles in one job")
        while cursor < cutoff:
            page_end = min(cutoff - 1, cursor + _CANDLE_PAGE_SLOTS * interval - 1)
            rows = _array(
                self._request(
                    "GET",
                    "/api/v1/kline/query",
                    params={"symbol": symbol, "granularity": minutes, "from": cursor, "to": page_end},
                    weight=3,
                ),
                "candles",
            )
            if len(rows) > 500:
                raise DataIntegrityError("Candle page exceeds documented limit")
            for row in rows:
                if not isinstance(row, list) or len(row) < 6:
                    raise DataIntegrityError("Invalid candle row")
                timestamp = _integer(row[0], "candle timestamp")
                if not start_ms <= timestamp < end_ms or timestamp + interval > cutoff:
                    continue
                try:
                    opening, high, low, closing, volume = [float(dec(x)) for x in row[1:6]]
                except (TypeError, ValueError) as exc:
                    raise DataIntegrityError("Invalid candle values") from exc
                if (
                    not all(math.isfinite(x) for x in (opening, high, low, closing, volume))
                    or min(opening, high, low, closing) <= 0
                    or volume < 0
                    or low > min(opening, closing)
                    or high < max(opening, closing)
                    or high < low
                ):
                    raise DataIntegrityError("Invalid OHLC candle geometry")
                candle = Candle(timestamp, opening, high, low, closing, volume)
                if timestamp in result and result[timestamp] != candle:
                    raise DataIntegrityError("Conflicting duplicate candle")
                result[timestamp] = candle
            cursor = page_end + 1
        candles = [result[t] for t in sorted(result)]
        if require_contiguous:
            first_expected = ((start_ms + interval - 1) // interval) * interval
            last_expected = ((cutoff - interval) // interval) * interval
            expected = max(0, (last_expected - first_expected) // interval + 1)
            if len(candles) != expected or any(
                b.timestamp - a.timestamp != interval for a, b in zip(candles, candles[1:])
            ):
                raise DataIntegrityError(
                    "Missing closed candle intervals; signals must wait for continuous history"
                )
        return candles

    def funding_history(self, symbol: str, start_ms: int, end_ms: int) -> list[dict]:
        symbol = _symbol(symbol)
        if start_ms < 0 or end_ms <= start_ms:
            raise ValueError("Invalid funding range")
        result: dict[int, dict] = {}
        # Small time windows avoid undocumented long-range truncation.
        cursor = start_ms
        while cursor < end_ms:
            until = min(end_ms - 1, cursor + 7 * 86_400_000 - 1)
            rows = _array(
                self._request(
                    "GET",
                    "/api/v1/contract/funding-rates",
                    params={"symbol": symbol, "from": cursor, "to": until},
                    weight=5,
                ),
                "funding history",
            )
            for row in rows:
                row = _object(row, "funding settlement")
                timestamp = _integer(row.get("timepoint"), "funding timestamp")
                if row.get("symbol") != symbol:
                    raise DataIntegrityError("Funding symbol mismatch")
                if start_ms <= timestamp < end_ms:
                    event = {
                        "symbol": symbol,
                        "timepoint": timestamp,
                        "fundingRate": str(dec(row["fundingRate"])),
                    }
                    if timestamp in result and result[timestamp] != event:
                        raise DataIntegrityError("Conflicting funding event")
                    result[timestamp] = event
            cursor = until + 1
        return [result[t] for t in sorted(result)]

    def account(self) -> dict:
        data = _object(
            self._request(
                "GET", "/api/v1/account-overview", params={"currency": "USDT"}, private=True, weight=5
            ),
            "account",
        )
        if data.get("currency") != "USDT":
            raise DataIntegrityError("Unexpected settlement currency")
        for key in ("accountEquity", "availableBalance", "positionMargin", "orderMargin"):
            dec(data[key])
        return data

    def positions(self, symbol: str | None = None) -> list[dict]:
        path = "/api/v2/position" if symbol else "/api/v1/positions"
        params = {"symbol": _symbol(symbol)} if symbol else {}
        result = _array(self._request("GET", path, params=params, private=True, weight=2), "positions")
        for row in result:
            _object(row, "position")
            dec(row["currentQty"])
            if symbol and row.get("symbol") != symbol:
                raise DataIntegrityError("Position symbol mismatch")
        return result

    def position_mode(self) -> int:
        data = _object(
            self._request("GET", "/api/v2/position/getPositionMode", private=True, weight=2), "position mode"
        )
        return _integer(data["positionMode"], "position mode")

    def margin_mode(self, symbol: str) -> str:
        data = _object(
            self._request(
                "GET",
                "/api/v2/position/getMarginMode",
                params={"symbol": _symbol(symbol)},
                private=True,
                weight=2,
            ),
            "margin mode",
        )
        if data.get("symbol") != symbol or data.get("marginMode") not in {"ISOLATED", "CROSS"}:
            raise DataIntegrityError("Invalid margin mode")
        return data["marginMode"]

    def actual_fees(self, symbol: str) -> dict:
        data = _object(
            self._request(
                "GET", "/api/v1/trade-fees", params={"symbol": _symbol(symbol)}, private=True, weight=3
            ),
            "actual fees",
        )
        if data.get("symbol") != symbol or not Decimal("0") <= dec(data.get("takerFeeRate")) < Decimal("0.1"):
            raise DataIntegrityError("Invalid actual fee response")
        dec(data.get("makerFeeRate"))
        return data

    def _paged(self, path: str, params: dict, *, weight: int = 2) -> list[dict]:
        output: list[dict] = []
        ids: set[str] = set()
        for page in range(1, 101):
            data = _object(
                self._request(
                    "GET",
                    path,
                    params={**params, "currentPage": page, "pageSize": 100},
                    private=True,
                    weight=weight,
                ),
                "paginated list",
            )
            rows = _array(data.get("items"), "list items")
            total_pages = _integer(data.get("totalPage", 1), "total pages")
            if total_pages > 100:
                raise DataIntegrityError("Too many pages to establish bounded account reconciliation")
            for row in rows:
                _object(row, "list row")
                identity = str(row.get("tradeId") or row.get("id") or row.get("orderId") or "")
                if not identity:
                    raise DataIntegrityError("List row has no durable identifier")
                if identity in ids:
                    raise DataIntegrityError("Account changed during pagination; repeat reconciliation")
                ids.add(identity)
                output.append(row)
            if page >= total_pages:
                return output
        raise DataIntegrityError("Pagination did not terminate")

    def open_orders(self, symbol: str | None = None) -> list[dict]:
        return self._paged(
            "/api/v1/orders", {"status": "active", "symbol": _symbol(symbol) if symbol else None}, weight=2
        )

    def stop_orders(self, symbol: str | None = None) -> list[dict]:
        return self._paged("/api/v1/stopOrders", {"symbol": _symbol(symbol) if symbol else None}, weight=2)

    def fills(
        self,
        symbol: str | None = None,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        order_id: str | None = None,
    ) -> list[dict]:
        return self._paged(
            "/api/v1/fills",
            {
                "symbol": _symbol(symbol) if symbol else None,
                "startAt": start_ms,
                "endAt": end_ms,
                "orderId": order_id,
            },
            weight=5,
        )

    def get_order(self, client_oid: str) -> dict | None:
        if not _CLIENT_OID.fullmatch(client_oid):
            raise ValueError("Invalid clientOid")
        result = self._request(
            "GET", "/api/v1/orders/byClientOid", params={"clientOid": client_oid}, private=True, weight=5
        )
        return None if result is None else _object(result, "order lookup")

    def preflight(self, symbols: list[str] | tuple[str, ...]) -> dict:
        self.sync_clock()
        account = self.account()
        mode = self.position_mode()
        margins = {symbol: self.margin_mode(symbol) for symbol in symbols}
        positions = self.positions()
        orders, stops = self.open_orders(), self.stop_orders()
        reasons = []
        if mode != 0:
            reasons.append("ONE_WAY_MODE_REQUIRED")
        if any(mode != "ISOLATED" for mode in margins.values()):
            reasons.append("ISOLATED_MARGIN_REQUIRED")
        if any(dec(p["currentQty"]) != 0 for p in positions):
            reasons.append("EXISTING_ACCOUNT_POSITIONS")
        if any(p.get("symbol") in symbols and p.get("autoDeposit") is True for p in positions):
            reasons.append("AUTOMATIC_MARGIN_DEPOSIT_ENABLED")
        if orders or stops:
            reasons.append("EXISTING_ACCOUNT_ORDERS")
        if dec(account["availableBalance"]) <= 0:
            reasons.append("NO_AVAILABLE_USDT_MARGIN")
        return {
            "ready": not reasons,
            "reasons": reasons,
            "account": account,
            "position_mode": mode,
            "margin_modes": margins,
            "positions": positions,
            "open_orders": orders,
            "stop_orders": stops,
            "observed_ms": self.exchange_now_ms(),
            "scope": "classic_usdt_isolated_one_way",
        }

    @staticmethod
    def validate_order(payload: dict, instrument: Instrument) -> None:
        if payload.get("symbol") != instrument.symbol or not _CLIENT_OID.fullmatch(
            str(payload.get("clientOid", ""))
        ):
            raise ValueError("Order symbol/clientOid mismatch")
        if payload.get("marginMode") != "ISOLATED" or payload.get("positionSide") != "BOTH":
            raise ValueError("Only isolated one-way orders are supported")
        if payload.get("side") not in {"buy", "sell"} or payload.get("type") not in {"market", "limit"}:
            raise ValueError("Invalid order side/type")
        size = _integer(payload.get("size"), "order size", minimum=1)
        maximum = instrument.market_max_order_qty if payload["type"] == "market" else instrument.max_order_qty
        if size % instrument.lot_size or size > maximum:
            raise ValueError("Order violates contract lot or maximum size")
        leverage = dec(payload.get("leverage"))
        if leverage < 1 or leverage > min(instrument.max_leverage, Decimal(5)):
            raise ValueError("Order leverage exceeds configured scope")
        if not isinstance(payload.get("reduceOnly"), bool):
            raise ValueError("Order must explicitly declare reduceOnly")
        if payload["type"] == "limit":
            price = dec(payload.get("price"))
            if price <= 0 or price % instrument.tick_size:
                raise ValueError("Limit price violates tick size")
            if payload.get("timeInForce") not in {"GTC", "IOC", "FOK"}:
                raise ValueError("Limit order requires supported timeInForce")
        if "stop" in payload:
            price = dec(payload.get("stopPrice"))
            if (
                payload["stop"] not in {"up", "down"}
                or payload.get("stopPriceType") != "MP"
                or price <= 0
                or price % instrument.tick_size
                or payload["reduceOnly"] is not True
            ):
                raise ValueError("Protective stops must use valid mark triggers and reduceOnly")
        if any(k in payload for k in ("hidden", "iceberg", "visibleSize", "closeOrder")):
            raise ValueError("Unsupported order option")

    def submit_order(self, payload: dict, instrument: Instrument) -> dict:
        self.validate_order(payload, instrument)
        result = self._request("POST", "/api/v1/orders", body=payload, private=True, mutation=True, weight=2)
        if not isinstance(result, dict) or not result.get("orderId"):
            raise UnknownOutcome("Order acknowledgement omitted orderId; reconcile clientOid")
        return result

    def cancel_order(self, client_oid: str, symbol: str) -> dict:
        if not _CLIENT_OID.fullmatch(client_oid):
            raise ValueError("Invalid clientOid")
        return _object(
            self._request(
                "DELETE",
                f"/api/v1/orders/client-order/{client_oid}",
                params={"symbol": _symbol(symbol)},
                private=True,
                mutation=True,
                weight=1,
            ),
            "cancel acknowledgement",
        )

    def test_order(self, payload: dict, instrument: Instrument) -> dict:
        """Explicit non-matching validation endpoint, not an exchange paper fill."""
        self.validate_order(payload, instrument)
        return _object(
            self._request("POST", "/api/v1/orders/test", body=payload, private=True, weight=2), "order test"
        )
