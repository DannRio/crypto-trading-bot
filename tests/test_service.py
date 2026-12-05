from dataclasses import replace
import threading
import time
from types import SimpleNamespace

import pytest

from kucoin_bot.config import Settings
from kucoin_bot.domain import Direction, Quote, RiskSnapshot, Signal, dec, primitive
from kucoin_bot.risk import make_plan
from kucoin_bot.service import Runtime, Scanner, VenueClock, parse_date
from kucoin_bot.signals import evaluate_signal
from kucoin_bot.storage import Journal
from test_signals import breakout, instrument


def eventually(predicate, seconds=3):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.01)
    raise AssertionError("Worker did not reach the expected state before the test deadline")


class Clock:
    def __init__(self):
        self.ms = 1796000000000
        self.seconds = 0.0

    def advance(self, milliseconds=3001):
        self.ms += milliseconds
        self.seconds += milliseconds / 1000


@pytest.fixture
def worker_env(tmp_path, monkeypatch):
    from kucoin_bot import paper, service

    clock = Clock()
    monkeypatch.setattr(service, "now_ms", lambda: clock.ms)
    monkeypatch.setattr(paper, "now_ms", lambda: clock.ms)
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: clock.seconds))
    settings = replace(Settings(), data_dir=str(tmp_path), symbols=("XBTUSDTM",), poll_seconds=3)
    state = {"price": dec(100), "quotes": [], "clients": [], "scans": 0, "offset_ms": 0, "clock_reads": 0}
    market = replace(instrument(), turnover_24h=dec(20_000_000))

    class Client:
        def __init__(self):
            self.closed = False
            state["clients"].append(self)

        def quote(self, symbol):
            observed = clock.ms + state["offset_ms"]
            state["quotes"].append((symbol, observed))
            return Quote(
                symbol,
                state["price"] - dec(".01"),
                state["price"],
                state["price"],
                observed,
                1_000_000,
                1_000_000,
            )

        def exchange_now_ms(self):
            state["clock_reads"] += 1
            if state.get("clock_error"):
                raise RuntimeError("Synthetic clock synchronization failure")
            return clock.ms + state["offset_ms"]

        def close(self):
            self.closed = True

        def __getattr__(self, name):
            raise AssertionError(f"Unexpected exchange operation: {name}")

    class ControlledScanner:
        def __init__(self, client, policy, *, clock=None):
            self.client, self.settings = client, policy
            self.clock = clock or service.now_ms

        def universe(self):
            return [market.symbol], []

        def analyze(self, symbol, snapshot):
            state["scans"] += 1
            callback = state.get("before_analysis")
            if callback:
                callback()
            at = self.clock()
            signal = Signal(
                symbol,
                "READY",
                Direction.LONG,
                "BULLISH",
                "BREAKOUT",
                "frozen-runtime-event",
                at,
                at + 900000,
                dec(100),
                dec(98),
                dec(107),
                dec(2),
            )
            plan = make_plan(signal, market, self.client.quote(symbol), snapshot, self.settings, self.clock())
            return {"symbol": symbol, "status": "READY", "signal": primitive(signal), "plan": primitive(plan)}

    monkeypatch.setattr(service, "Scanner", ControlledScanner)
    runtimes = []

    def launch():
        runtime = Runtime(settings, client_factory=Client)
        runtimes.append(runtime)
        runtime.start()
        eventually(lambda: runtime.status().get("worker_online") and runtime.status().get("heartbeat_ms"))
        return runtime

    yield SimpleNamespace(settings=settings, clock=clock, state=state, launch=launch)
    for runtime in runtimes:
        runtime.stop()


def test_worker_starts_paused_and_flat_without_public_network_work(worker_env):
    runtime = worker_env.launch()
    status = runtime.status()
    assert status["admissions_enabled"] is False
    assert status["account"]["positions"] == []
    assert status["account"]["pending"] == []
    assert worker_env.state["scans"] == 0
    assert worker_env.state["quotes"] == []
    assert worker_env.state["clock_reads"] == 0
    runtime.stop()
    assert not runtime.status()["worker_online"]
    assert all(c.closed for c in worker_env.state["clients"])


def test_scan_while_paused_records_signal_without_admitting_order(worker_env):
    runtime = worker_env.launch()
    runtime.command("scan")
    eventually(lambda: (runtime.status().get("last_scan") or {}).get("complete"))
    status = runtime.status()
    assert status["last_scan"]["results"][0]["status"] == "READY"
    assert "admitted" not in status["last_scan"]["results"][0]
    assert status["account"]["pending"] == status["account"]["positions"] == []
    with Journal(runtime.journal_path, read_only=True) as journal:
        assert journal.get("latest_scan")["complete"]
        assert any(e["kind"] == "operator_command" for e in journal.events())


@pytest.mark.parametrize("action", ["pause", "halt"])
def test_pause_or_halt_arriving_during_analysis_prevents_later_admission(worker_env, action):
    entered, release = threading.Event(), threading.Event()

    def block():
        entered.set()
        assert release.wait(timeout=3)

    worker_env.state["before_analysis"] = block
    runtime = worker_env.launch()
    try:
        runtime.command("start")
        assert entered.wait(timeout=2)
        runtime.command(action, "Operator stopped entries during analysis")
        release.set()
        eventually(
            lambda: (
                not runtime.status()["admissions_enabled"]
                and not runtime.status().get("scanning")
                and (runtime.status().get("last_scan") or {}).get("complete")
            )
        )
        status = runtime.status()
        assert status["account"]["positions"] == status["account"]["pending"] == []
        assert not status["last_scan"]["results"][0].get("admitted", False)
        with Journal(runtime.journal_path, read_only=True) as journal:
            assert not any(e["kind"] == "paper_submit" for e in journal.events())
    finally:
        release.set()


def test_pausing_preserves_exit_management_and_signal_dedup_survives_restart(worker_env):
    runtime = worker_env.launch()
    runtime.command("start")
    eventually(lambda: len(runtime.status()["account"]["pending"]) == 1)
    worker_env.clock.advance()
    runtime._wake.set()
    eventually(lambda: len(runtime.status()["account"]["positions"]) == 1)
    runtime.command("pause")
    eventually(lambda: runtime.status()["admissions_enabled"] is False)
    assert len(runtime.status()["account"]["positions"]) == 1
    worker_env.state["price"] = dec(108)
    worker_env.clock.advance()
    runtime._wake.set()
    eventually(lambda: len(runtime.status()["account"]["trades"]) == 1)
    assert runtime.status()["account"]["positions"] == []
    runtime.stop()

    worker_env.state["price"] = dec(100)
    restarted = worker_env.launch()
    assert restarted.status()["admissions_enabled"] is False
    assert len(restarted.status()["account"]["trades"]) == 1
    restarted.command("start")
    eventually(lambda: (restarted.status().get("last_scan") or {}).get("complete"))
    result = restarted.status()["last_scan"]["results"][0]
    assert result["admitted"] is False
    assert "attempted" in result["admission_reason"].lower()
    assert restarted.status()["account"]["pending"] == []
    assert len(restarted.status()["account"]["trades"]) == 1


def test_restart_recovers_open_position_and_manages_stop_without_new_admissions(worker_env):
    runtime = worker_env.launch()
    runtime.command("start")
    eventually(lambda: len(runtime.status()["account"]["pending"]) == 1)
    worker_env.clock.advance()
    runtime._wake.set()
    eventually(lambda: len(runtime.status()["account"]["positions"]) == 1)
    scans_before = worker_env.state["scans"]
    runtime.stop()
    worker_env.clock.advance()
    worker_env.state["price"] = dec(97)
    restarted = worker_env.launch()
    eventually(lambda: len(restarted.status()["account"]["trades"]) == 1)
    status = restarted.status()
    assert status["admissions_enabled"] is False
    assert status["account"]["positions"] == []
    assert status["account"]["trades"][0]["exit_reason"] == "STOP"
    assert worker_env.state["scans"] == scans_before


def test_research_cannot_reserve_between_start_queue_drain_and_application(worker_env, monkeypatch):
    from kucoin_bot.paper import PaperBroker

    runtime = worker_env.launch()
    entered, release = threading.Event(), threading.Event()
    original = PaperBroker.snapshot
    armed = True

    def blocked_snapshot(self, *args, **kwargs):
        nonlocal armed
        if armed:
            armed = False
            entered.set()
            assert release.wait(timeout=3)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(PaperBroker, "snapshot", blocked_snapshot)
    try:
        runtime.command("start")
        assert entered.wait(timeout=2)
        assert not runtime._commands  # It has been dequeued but not applied.
        with pytest.raises(RuntimeError):
            runtime.reserve_research()
    finally:
        runtime.release_research()
        release.set()


@pytest.mark.parametrize("stale_by", [0, 11000])
def test_real_scanner_fetches_closed_warmup_and_rechecks_quote_age(stale_by):
    at, datasets = breakout()
    market = replace(instrument(), turnover_24h=dec(20_000_000))
    calls = []
    last = dec(datasets[15][-1].close)

    class Client:
        def contracts(self):
            return {market.symbol: market}

        def candles(self, symbol, minutes, first, end):
            assert symbol == market.symbol
            calls.append((minutes, first, end))
            return datasets[minutes]

        def quote(self, symbol):
            return Quote(
                symbol, last - dec(".005"), last + dec(".005"), last, at - stale_by, 1_000_000, 1_000_000
            )

    scanner = Scanner(Client(), Settings())
    accepted, _ = scanner.universe()
    assert accepted == [market.symbol]
    outcome = scanner.analyze(market.symbol, RiskSnapshot(dec(10000), dec(10000)), at)
    assert calls == [(m, at - 300 * m * 60000, at) for m in (15, 60, 240)]
    assert outcome["status"] == ("BLOCKED" if stale_by else "READY")
    if stale_by:
        assert outcome["plan"] is None
        assert "stale" in outcome["reasons"][-1]
    else:
        assert outcome["expires_ms"] == at + Settings().risk.max_quote_age_seconds * 1000


@pytest.mark.parametrize("received", [0, 200])
def test_scanner_history_diagnostics_describe_short_or_empty_downloads(received):
    at, datasets = breakout()
    datasets[15] = datasets[15][-received:] if received else []
    market = replace(instrument(), turnover_24h=dec(20_000_000))

    class Client:
        def contracts(self):
            return {market.symbol: market}

        def candles(self, symbol, minutes, first, end):
            return datasets[minutes]

    scanner = Scanner(Client(), Settings())
    scanner.universe()
    result = scanner.analyze(market.symbol, RiskSnapshot(dec(10000), dec(10000)), at_ms=at)

    assert result["status"] == "BLOCKED"
    assert result["signal"]["regime"] == "UNKNOWN"
    assert result["reasons"] == [f"Need 300 15m candles; received {received}"]
    assert result["history"] == [
        {
            "minutes": minutes,
            "required_bars": 300,
            "received_bars": len(rows),
            "requested_from_ms": at - 300 * minutes * 60000,
            "requested_to_ms": at,
            "first_open_ms": rows[0].timestamp if rows else None,
            "last_open_ms": rows[-1].timestamp if rows else None,
        }
        for minutes, rows in datasets.items()
    ]


def boundary_scanner(boundary_minutes, *, final_delay_ms=2):
    base, datasets = breakout()
    at = base + boundary_minutes * 60000
    datasets = {
        minutes: [
            replace(bar, timestamp=bar.timestamp + at // (minutes * 60000) * (minutes * 60000) - base)
            for bar in rows
        ]
        for minutes, rows in datasets.items()
    }
    market = replace(instrument(), turnover_24h=dec(20_000_000))
    last = dec(datasets[15][-1].close)
    clock_values = iter((at - 1, at + 1, at + final_delay_ms, at + final_delay_ms))
    clock_reads = []

    def clock():
        value = next(clock_values)
        clock_reads.append(value)
        return value

    class Client:
        def __init__(self):
            self.calls = []
            self.quote_calls = 0
            self.histories = {
                minutes: [replace(rows[0], timestamp=rows[0].timestamp - minutes * 60000), *rows]
                for minutes, rows in datasets.items()
            }

        def contracts(self):
            return {market.symbol: market}

        def candles(self, symbol, minutes, first, end):
            self.calls.append((minutes, first, end))
            return [bar for bar in self.histories[minutes] if first <= bar.timestamp < end]

        def quote(self, symbol):
            self.quote_calls += 1
            return Quote(
                symbol,
                last - dec(".005"),
                last + dec(".005"),
                last,
                at + final_delay_ms,
                1_000_000,
                1_000_000,
            )

    client = Client()
    scanner = Scanner(client, Settings(), clock=clock)
    scanner.universe()
    return SimpleNamespace(
        scanner=scanner,
        client=client,
        datasets=datasets,
        at=at,
        market=market,
        clock_reads=clock_reads,
    )


@pytest.mark.parametrize("boundary_minutes,refetched", [(15, [15]), (60, [15, 60]), (240, [15, 60, 240])])
def test_scanner_catches_up_only_frames_that_closed_during_download(boundary_minutes, refetched):
    env = boundary_scanner(boundary_minutes)
    result = env.scanner.analyze(env.market.symbol, RiskSnapshot(dec(10000), dec(10000)))
    expected = evaluate_signal(env.market, env.datasets, Settings(), env.at + 2)

    assert result["status"] == "READY", result["reasons"]
    assert result["signal"] == primitive(expected)
    assert [minutes for minutes, _, _ in env.client.calls] == [15, 60, 240, *refetched]
    assert len(env.clock_reads) == 4  # Initial, post-download, post-catch-up, and plan.
    assert env.client.quote_calls == 1
    for observation in result["history"]:
        duration = observation["minutes"] * 60000
        end = env.at // duration * duration
        assert observation["requested_to_ms"] == end
        assert observation["requested_from_ms"] == end - 300 * duration
        assert observation["received_bars"] == 300
        assert observation["first_open_ms"] == end - 300 * duration
        assert observation["last_open_ms"] == end - duration


def test_scanner_does_not_repeat_catch_up_when_another_boundary_is_crossed():
    env = boundary_scanner(15, final_delay_ms=15 * 60000 + 1)
    result = env.scanner.analyze(env.market.symbol, RiskSnapshot(dec(10000), dec(10000)))

    assert result["status"] == "BLOCKED"
    assert result["signal"]["regime"] == "UNKNOWN"
    assert result["reasons"] == ["Stale 15m history: latest expected closed candle is missing"]
    assert [minutes for minutes, _, _ in env.client.calls] == [15, 60, 240, 15]
    assert len(env.clock_reads) == 3
    assert env.client.quote_calls == 0
    assert result["history"][0]["requested_to_ms"] == env.at
    assert result["observed_ms"] == env.at + 15 * 60000 + 1


def test_scanner_catch_up_preserves_real_history_gaps():
    env = boundary_scanner(60)
    env.client.histories[60].pop(150)
    result = env.scanner.analyze(env.market.symbol, RiskSnapshot(dec(10000), dec(10000)))

    assert result["status"] == "BLOCKED"
    assert result["signal"]["regime"] == "UNKNOWN"
    assert result["reasons"] == ["Need 300 60m candles; received 299"]
    assert [minutes for minutes, _, _ in env.client.calls] == [15, 60, 240, 15, 60]
    assert result["history"][1]["received_bars"] == 299
    assert env.client.quote_calls == 0


def test_scanner_unavailable_or_illiquid_contracts_never_request_candles():
    class Client:
        def contracts(self):
            return {"XBTUSDTM": instrument()}

    scanner = Scanner(Client(), Settings())
    accepted, rejected = scanner.universe()
    assert accepted == []
    assert len(rejected) == 3
    assert all(r["status"] == "BLOCKED" for r in rejected)


def test_dates_without_offset_are_utc_and_explicit_offsets_are_preserved():
    assert parse_date("2020-01-01") == parse_date("2020-01-01T00:00:00Z")
    assert parse_date("2020-01-01T00:00:00-04:00") == parse_date("2020-01-01T04:00:00Z")


@pytest.mark.parametrize("offset_ms", [-20000, 20000])
def test_scanner_uses_venue_time_and_refreshes_plan_after_slow_quote(monkeypatch, offset_ms):
    from kucoin_bot import service

    at, datasets = breakout()
    elapsed = {"ms": 0}
    monkeypatch.setattr(service, "now_ms", lambda: at + elapsed["ms"] - offset_ms)
    market = replace(instrument(), turnover_24h=dec(20_000_000))
    last = dec(datasets[15][-1].close)

    class Client:
        def contracts(self):
            return {market.symbol: market}

        def exchange_now_ms(self):
            return at + elapsed["ms"]

        def candles(self, symbol, minutes, first, end):
            assert end == at
            return datasets[minutes]

        def quote(self, symbol):
            elapsed["ms"] += 3000  # Time actually advances during the request.
            return Quote(
                symbol, last - dec(".005"), last + dec(".005"), last, at + elapsed["ms"], 1_000_000, 1_000_000
            )

    scanner = Scanner(Client(), Settings())
    scanner.universe()
    result = scanner.analyze(market.symbol, RiskSnapshot(dec(10000), dec(10000)))
    assert result["status"] == "READY", result
    assert result["signal"]["observed_ms"] == at
    assert result["plan"]["created_ms"] == at + 3000
    assert result["quote"]["timestamp"] == result["plan"]["created_ms"]


def test_explicit_scanner_asof_remains_deterministic_without_clock_reads():
    at, datasets = breakout()
    market = replace(instrument(), turnover_24h=dec(20_000_000))
    last = dec(datasets[15][-1].close)
    candle_calls = []

    class Client:
        def contracts(self):
            return {market.symbol: market}

        def exchange_now_ms(self):
            raise AssertionError("Explicit as-of scan must not fetch current time")

        def candles(self, symbol, minutes, first, end):
            candle_calls.append((minutes, first, end))
            return datasets[minutes]

        def quote(self, symbol):
            return Quote(symbol, last - dec(".005"), last + dec(".005"), last, at, 1_000_000, 1_000_000)

    scanner = Scanner(Client(), Settings())
    scanner.universe()
    result = scanner.analyze(market.symbol, RiskSnapshot(dec(10000), dec(10000)), at_ms=at)
    assert result["status"] == "READY"
    assert result["plan"]["created_ms"] == at
    assert candle_calls == [(minutes, at - 300 * minutes * 60000, at) for minutes in (15, 60, 240)]


@pytest.mark.parametrize(
    "offset_ms,local_time,venue_day",
    [
        (20000, "2026-12-04T23:59:50Z", "2026-12-05"),
        (-20000, "2026-12-04T00:00:10Z", "2026-12-03"),
    ],
)
def test_worker_skew_uses_one_clock_for_admission_management_status_and_utc_day(
    worker_env, offset_ms, local_time, venue_day
):
    worker_env.state["offset_ms"] = offset_ms
    worker_env.clock.ms = parse_date(local_time)
    runtime = worker_env.launch()
    assert worker_env.state["clock_reads"] == 0
    runtime.command("start")
    eventually(lambda: len(runtime.status()["account"]["pending"]) == 1)
    pending = runtime.status()["account"]["pending"][0]
    assert pending["submitted_ms"] == pending["plan"]["created_ms"] == worker_env.clock.ms + offset_ms
    worker_env.clock.advance()
    runtime._wake.set()
    eventually(lambda: len(runtime.status()["account"]["positions"]) == 1)
    status = runtime.status()
    assert status["clock"]["offset_ms"] == offset_ms
    assert status["server_ms"] == worker_env.clock.ms + offset_ms
    assert status["account"]["mark_coverage"]["as_of_ms"] == status["server_ms"]
    assert status["account"]["mark_coverage"]["complete"]
    assert not status["account"]["risk_snapshot"]["halted"]
    assert status["account"]["account"]["day_utc"] == venue_day
    reads = worker_env.state["clock_reads"]
    for _ in range(10):
        assert runtime.status()["server_ms"] == worker_env.clock.ms + offset_ms
    assert worker_env.state["clock_reads"] == reads
    worker_env.state["price"] = dec(97)
    worker_env.clock.advance()
    runtime._wake.set()
    eventually(lambda: len(runtime.status()["account"]["trades"]) == 1)
    trade = runtime.status()["account"]["trades"][0]
    assert trade["closed_ms"] == worker_env.clock.ms + offset_ms
    assert not trade["monitoring_gap"]


def test_clock_failure_blocks_pending_fill_and_preserves_safe_status(worker_env):
    runtime = worker_env.launch()
    runtime.command("start")
    eventually(lambda: len(runtime.status()["account"]["pending"]) == 1)
    worker_env.state["clock_error"] = True
    worker_env.clock.advance()
    runtime._wake.set()
    eventually(lambda: runtime.status()["account"]["account"]["halted"])
    status = runtime.status()
    assert status["account"]["positions"] == status["account"]["pending"] == []
    assert not status["admissions_enabled"]
    assert "clock" in status["account"]["account"]["halt_reason"].lower()


def test_cached_clock_does_not_probe_dynamic_client_attributes_or_fetch_on_read():
    class Client:
        def __getattr__(self, name):
            raise AssertionError(f"Unexpected client attribute probe: {name}")

    clock = VenueClock(Client(), local_clock=lambda: 123456)
    assert clock.now() == clock.refresh() == 123456
    assert clock.status()["source"] == "HOST_UNSYNCHRONIZED"
