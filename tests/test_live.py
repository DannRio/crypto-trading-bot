from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from kucoin_bot.config import Settings
from kucoin_bot.domain import Direction, Signal, primitive
from kucoin_bot.execution import ARM_ACKNOWLEDGEMENT, ExecutionBlocked
from kucoin_bot.live import LiveRunner
from kucoin_bot.risk import make_plan
from kucoin_bot.storage import Journal

from test_execution import FakeVenue, NOW, spec


class RunnerVenue(FakeVenue):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.credentials = object()  # A fake transport; no real credentials/network.
        self.now = NOW
        self.equity = D("10000")
        self.observations = []

    def exchange_now_ms(self):
        return self.now

    def account(self):
        self.observations.append("account")
        return {
            "currency": "USDT",
            "accountEquity": str(self.equity),
            "availableBalance": str(self.equity - 100 if self.quantity else self.equity),
            "positionMargin": "100" if self.quantity else "0",
            "orderMargin": "0",
        }

    def preflight(self, symbols):
        self.observations.append("preflight")
        report = super().preflight(symbols)
        report["account"] = self.account()
        if self.quantity:
            report.update(ready=False, reasons=["EXISTING_ACCOUNT_POSITIONS"], positions=self.positions())
        return report

    def quote(self, symbol):
        return replace(super().quote(symbol), timestamp=self.now)

    def get_order(self, client_oid):
        self.observations.append("order_lookup")
        return super().get_order(client_oid)


class ReadyScanner:
    def __init__(self, venue, settings):
        self.venue, self.settings = venue, settings
        self.instruments = {"XBTUSDTM": spec()}
        self.calls = 0
        self.ready = True
        self.signal_id = "closed-signal-1"
        self.snapshots = []
        self.hook = None

    def universe(self):
        self.venue.observations.append("universe")
        return ["XBTUSDTM"], []

    def analyze(self, symbol, snapshot, at_ms=None):
        self.venue.observations.append("analyze")
        self.calls += 1
        self.snapshots.append(snapshot)
        if self.hook:
            self.hook()
        if not self.ready:
            return {"symbol": symbol, "status": "WAIT", "plan": None}
        at_ms = self.venue.now if at_ms is None else at_ms
        signal = Signal(
            symbol,
            "READY",
            Direction.LONG,
            "TREND_UP",
            "breakout",
            self.signal_id,
            at_ms,
            at_ms + 900000,
            D(50000),
            D(49000),
            D(53000),
            D(1000),
        )
        plan = make_plan(signal, spec(), self.venue.quote(symbol), snapshot, self.settings, at_ms)
        return {"symbol": symbol, "status": "READY", "signal": primitive(signal), "plan": primitive(plan)}


def runner(venue, journal, *, settings=None, acknowledgement=ARM_ACKNOWLEDGEMENT, **kwargs):
    settings = settings or Settings()
    scanner = ReadyScanner(venue, settings)
    live = LiveRunner(
        venue,
        journal,
        settings,
        acknowledgement=acknowledgement,
        clock=lambda: venue.now,
        scanner=scanner,
        **kwargs,
    )
    return live, scanner


@pytest.mark.parametrize("failure", ["ack", "mutations", "credentials"])
def test_live_session_needs_each_explicit_authorization(tmp_path, failure):
    venue = RunnerVenue()
    ack = ARM_ACKNOWLEDGEMENT
    if failure == "ack":
        ack = "yes"
    elif failure == "mutations":
        venue.allow_mutations = False
    else:
        venue.credentials = None
    with Journal(tmp_path / "live.db", account="live") as journal:
        live, scanner = runner(venue, journal, acknowledgement=ack)
        with pytest.raises(ExecutionBlocked):
            live.step()
        assert scanner.calls == 0
    assert venue.writes == []


def test_watch_without_safety_permission_is_remotely_readonly(tmp_path):
    venue = RunnerVenue(allow_mutations=False)
    with Journal(tmp_path / "live.db", account="live") as journal:
        live, scanner = runner(venue, journal, acknowledgement="")
        result = live.run(watch_only=True, max_cycles=1)
        assert result["status"] == "STOPPED"
        assert not result["admissions_enabled"]
        assert scanner.calls == 0
        assert journal.get("execution:risk_checkpoint")["equity"] == "10000"
    assert venue.writes == []


def test_runner_orders_management_before_scan_and_admits_one_position(tmp_path):
    venue = RunnerVenue()
    with Journal(tmp_path / "live.db", account="live") as journal:
        live, scanner = runner(venue, journal)
        result = live.step()
        assert result["execution"]["status"] == "PROTECTED"
        assert scanner.snapshots[0].equity == venue.equity
        assert venue.observations.index("account") < venue.observations.index("analyze")
        venue.observations.clear()
        venue.now += 15000
        live.step()
        assert venue.observations[0] == "order_lookup"
        assert scanner.calls == 1
        assert sum(o.get("reduceOnly") is False for o in venue.writes) == 1


def test_ambiguous_entry_is_reconciled_immediately_without_clearing_halt(tmp_path):
    venue = RunnerVenue(unknown_entry=True)
    with Journal(tmp_path / "live.db", account="live") as journal:
        live, scanner = runner(venue, journal)
        result = live.step()
        assert result["execution"]["status"] == "PROTECTED"
        assert result["halted"]
        assert len(venue.writes) == 3
        venue.now += 15000
        live.step()
        assert journal.account_state()["halted"]
        assert scanner.calls == 1


def test_halted_runner_still_reconciles_native_protection(tmp_path):
    venue = RunnerVenue()
    with Journal(tmp_path / "live.db", account="live") as journal:
        live, scanner = runner(venue, journal)
        live.step()
        journal.halt("operator halted admissions", venue.now)
        venue.observations.clear()
        live.step()
        assert venue.observations[0] == "order_lookup"
        assert scanner.calls == 1
        assert journal.account_state()["halted"]


def test_unknown_external_position_blocks_admission_without_closing_it(tmp_path):
    venue = RunnerVenue()
    venue.quantity = 7
    with Journal(tmp_path / "live.db", account="live") as journal:
        live, scanner = runner(venue, journal)
        result = live.step()
        assert result["halted"]
        assert scanner.calls == 0
        assert venue.quantity == 7
    assert venue.writes == []


def test_equity_peak_and_daily_halt_persist_across_restart(tmp_path):
    venue = RunnerVenue()
    path = tmp_path / "live.db"
    with Journal(path, account="live") as journal:
        live, scanner = runner(venue, journal)
        scanner.ready = False
        live.step()
        venue.now += 1000
        venue.equity = D("12000")
        live.step(watch_only=True)
        checkpoint = journal.get("execution:risk_checkpoint")
        assert checkpoint["peak_equity"] == "12000"
        assert checkpoint["daily_start_equity"] == "10000"
    with Journal(path, account="live") as journal:
        live, scanner = runner(venue, journal)
        venue.now += 1000
        venue.equity = D("10700")
        result = live.step()
        assert result["halted"]
        assert "drawdown" in result["halt_reason"]
        assert scanner.calls == 0
        venue.equity = D("12000")
        live.step()
        assert journal.account_state()["halted"]


def test_daily_equity_baseline_rolls_at_utc_boundary(tmp_path):
    venue = RunnerVenue()
    venue.now = int(datetime(2026, 12, 4, 23, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)
    with Journal(tmp_path / "live.db", account="live") as journal:
        live, _ = runner(venue, journal)
        live.step(watch_only=True)
        venue.now += 2000
        venue.equity = D("10100")
        live.step(watch_only=True)
        checkpoint = journal.get("execution:risk_checkpoint")
        assert checkpoint["date"] == "2026-12-05"
        assert checkpoint["daily_start_equity"] == "10100"
        assert checkpoint["peak_equity"] == "10100"


def test_time_exit_uses_one_reduce_only_close_and_cleans_owned_siblings(tmp_path):
    venue = RunnerVenue()
    settings = replace(Settings(), strategy=replace(Settings().strategy, max_hold_bars=1))
    with Journal(tmp_path / "live.db", account="live") as journal:
        live, scanner = runner(venue, journal, settings=settings)
        live.step()
        scanner.ready = False
        venue.now += 900001
        live.step()
        assert venue.quantity == 0
        closes = [
            o
            for o in venue.writes
            if o.get("reduceOnly") is True and o.get("type") == "market" and "stop" not in o
        ]
        assert len(closes) == 1
        assert all(not order["isActive"] for order in venue.orders.values())
        live.step()
        assert len([o for o in venue.writes if o.get("reduceOnly") is False]) == 1


def test_shutdown_retains_verified_native_protection_and_does_not_close_position(tmp_path):
    venue = RunnerVenue()
    emitted = []
    with Journal(tmp_path / "live.db", account="live") as journal:
        live, _ = runner(venue, journal, emit=emitted.append)
        result = live.run(max_cycles=1)
        assert result["status"] == "STOPPED"
        assert result["execution"]["status"] == "PROTECTED"
        assert not result["admissions_enabled"]
        assert venue.quantity > 0
        assert len(venue.writes) == 3
        assert len([o for o in venue.orders.values() if o["isActive"] and o["reduceOnly"]]) == 2
        assert journal.status()["writer_owned"]  # The caller retains ownership.
    assert len(emitted) == 2


def test_stop_during_analysis_prevents_any_new_entry(tmp_path):
    venue = RunnerVenue()
    with Journal(tmp_path / "live.db", account="live") as journal:
        live, scanner = runner(venue, journal)
        scanner.hook = live.request_stop
        live.step()
    assert venue.writes == []


def test_watch_safety_writes_are_independently_authorized(tmp_path):
    venue = RunnerVenue()
    with Journal(tmp_path / "live.db", account="live") as journal:
        live, _ = runner(venue, journal, acknowledgement="", safety_writes=True)
        with pytest.raises(ExecutionBlocked, match="acknowledgement"):
            live.step(watch_only=True)
    assert venue.writes == []


def test_changed_config_halts_new_entries_but_preserves_original_native_exits_and_deadline(tmp_path):
    venue = RunnerVenue()
    path = tmp_path / "live.db"
    original = replace(Settings(), strategy=replace(Settings().strategy, max_hold_bars=1))
    with Journal(path, account="live") as journal:
        live, _ = runner(venue, journal, settings=original)
        result = live.step()
        original_stop = result["execution"]["plan"]["stop"]
        original_deadline = journal.get("live_runner:hold")["exit_after_ms"]
    changed = replace(
        original,
        risk=replace(original.risk, leverage=2),
        strategy=replace(original.strategy, max_hold_bars=100),
    )
    with Journal(path, account="live") as journal:
        live, scanner = runner(venue, journal, settings=changed)
        venue.now += 5000
        result = live.step()
        assert result["halted"]
        assert result["execution"]["status"] == "PROTECTED"
        assert result["execution"]["plan"]["stop"] == original_stop
        assert journal.get("live_runner:hold")["exit_after_ms"] == original_deadline
        venue.now = original_deadline + 1
        result = live.step()
        assert venue.quantity == 0
        assert result["halted"]
        assert scanner.calls == 0
        assert sum(o.get("reduceOnly") is False for o in venue.writes) == 1


def test_recovery_is_readonly_preserves_peak_and_consumed_signals_and_does_not_arm(tmp_path):
    venue = RunnerVenue(allow_mutations=False)
    with Journal(tmp_path / "live.db", account="live") as journal:
        live, scanner = runner(venue, journal, acknowledgement="")
        live.step(watch_only=True)
        journal.set("execution:signal:past", {"plan_id": "old"}, venue.now)
        journal.halt("Reviewed connection outage", venue.now)
        result = live.recover("Verified venue flat and all orders absent")
        assert result["status"] == "RECOVERED"
        assert not result["halted"] and not result["admissions_enabled"]
        assert journal.get("execution:risk_checkpoint")["peak_equity"] == "10000"
        assert journal.get("execution:signal:past") == {"plan_id": "old"}
        assert scanner.calls == 0
    assert venue.writes == []


def test_recovery_cannot_override_loss_limits_or_external_exposure(tmp_path):
    venue = RunnerVenue(allow_mutations=False)
    with Journal(tmp_path / "live.db", account="live") as journal:
        live, _ = runner(venue, journal, acknowledgement="")
        live.step(watch_only=True)
        venue.equity = D("9700")
        journal.halt("Daily loss review", venue.now)
        with pytest.raises(ExecutionBlocked, match="daily-loss"):
            live.recover("Checked loss records and venue account")
        assert journal.account_state()["halted"]
        venue.equity = D("10000")
        venue.quantity = 1
        with pytest.raises(ExecutionBlocked, match="flat account"):
            live.recover("Position needs investigation before reset")
        assert journal.account_state()["halted"]
    assert venue.writes == []


def test_recovery_requires_owned_position_to_finish_without_sending_close(tmp_path):
    venue = RunnerVenue()
    with Journal(tmp_path / "live.db", account="live") as journal:
        live, _ = runner(venue, journal)
        live.step()
        journal.halt("Operator review", venue.now)
        before = list(venue.writes)
        venue.allow_mutations = False
        with pytest.raises(ExecutionBlocked, match="confirmed flat"):
            live.recover("Reviewing current position and its native stops")
        assert venue.writes == before
        assert journal.account_state()["halted"]


@pytest.mark.parametrize("offset_ms", [-20000, 20000])
def test_default_live_clock_and_real_scanner_handle_host_skew_and_slow_quote(
    tmp_path, monkeypatch, offset_ms
):
    from kucoin_bot import service
    from kucoin_bot.domain import Candle
    from test_signals import breakout

    at, original_frames = breakout()
    scale = 50000 / original_frames[15][-1].close
    frames = {
        minutes: [
            Candle(c.timestamp, c.open * scale, c.high * scale, c.low * scale, c.close * scale, c.volume)
            for c in bars
        ]
        for minutes, bars in original_frames.items()
    }

    class SlowVenue(RunnerVenue):
        def __init__(self):
            super().__init__()
            self.now = at
            self.quote_requests = 0

        def candles(self, symbol, minutes, start_ms, end_ms):
            assert end_ms == at
            return frames[minutes]

        def quote(self, symbol):
            self.quote_requests += 1
            if self.quote_requests == 1:
                self.now += 3000
            return super().quote(symbol)

    venue = SlowVenue()
    monkeypatch.setattr(service, "now_ms", lambda: venue.now - offset_ms)
    with Journal(tmp_path / "live.db", account="live") as journal:
        live = LiveRunner(venue, journal, Settings(), acknowledgement=ARM_ACKNOWLEDGEMENT)
        result = live.step()
        assert result["status"] == "EXECUTED", result
        assert result["execution"]["status"] == "PROTECTED", result
        assert result["execution"]["plan"]["created_ms"] == at + 3000
        assert result["execution"]["permit"]["issued_ms"] == at + 3000
        assert result["observed_ms"] == at + 3000
        assert live.clock() == venue.now
        assert sum(o.get("reduceOnly") is False for o in venue.writes) == 1
