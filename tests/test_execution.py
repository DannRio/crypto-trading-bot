from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest

from kucoin_bot.config import Settings
from kucoin_bot.domain import Direction, Instrument, Quote, RiskSnapshot, Signal
from kucoin_bot.execution import ARM_ACKNOWLEDGEMENT, ExecutionBlocked, ExecutionCoordinator, client_oid
from kucoin_bot.kucoin import KucoinClient, KucoinError, UnknownOutcome
from kucoin_bot.risk import make_plan
from kucoin_bot.storage import Journal


NOW = 1_800_000_000_000
D = Decimal


def spec():
    return Instrument(
        "XBTUSDTM",
        "XBT",
        D("0.001"),
        1,
        D("0.1"),
        1000000,
        1000000,
        D(125),
        D("0.004"),
        D("0.0006"),
        D("0.0002"),
        turnover_24h=D(500000000),
        mark_price=D(50000),
        observed_ms=NOW,
    )


def make_test_plan():
    signal = Signal(
        "XBTUSDTM",
        "READY",
        Direction.LONG,
        "TREND_UP",
        "breakout",
        "signal-001",
        NOW,
        NOW + 900000,
        D(50000),
        D(49000),
        D(53000),
        D(1000),
    )
    quote = Quote("XBTUSDTM", D("49999.9"), D(50000), D(50000), NOW, 100000, 100000)
    return make_plan(signal, spec(), quote, RiskSnapshot(D(10000), D(10000)), Settings(), NOW)


class FakeVenue:
    validate_order = staticmethod(KucoinClient.validate_order)

    def __init__(
        self,
        *,
        allow_mutations=True,
        partial=None,
        unknown_entry=False,
        reject_stop=False,
        unknown_stop=False,
        reject_target=False,
    ):
        self.allow_mutations = allow_mutations
        self.sleeper = lambda _: None
        self.orders = {}
        self.writes = []
        self.quantity = 0
        self.partial = partial
        self.unknown_entry = unknown_entry
        self.reject_stop = reject_stop
        self.unknown_stop = unknown_stop
        self.reject_target = reject_target
        self.calls = []
        self.external = False
        self.liquidation = "35000"
        self.fee = "0.0006"

    def exchange_now_ms(self):
        return NOW

    def contracts(self):
        return {"XBTUSDTM": spec()}

    def quote(self, symbol):
        return Quote(symbol, D("49999.9"), D(50000), D(50000), NOW, 100000, 100000)

    def actual_fees(self, symbol):
        return {"symbol": symbol, "takerFeeRate": self.fee, "makerFeeRate": "0.0002"}

    def preflight(self, symbols):
        return {
            "ready": not self.external,
            "reasons": ["EXISTING_ACCOUNT_POSITIONS"] if self.external else [],
            "account": {"accountEquity": "10000", "availableBalance": "10000"},
            "position_mode": 0,
            "margin_modes": {"XBTUSDTM": "ISOLATED"},
            "positions": [],
            "open_orders": [],
            "stop_orders": [],
        }

    def positions(self, symbol=None):
        if not self.quantity:
            return []
        return [
            {
                "symbol": "XBTUSDTM",
                "currentQty": self.quantity,
                "marginMode": "ISOLATED",
                "positionSide": "BOTH",
                "liquidationPrice": self.liquidation,
                "autoDeposit": False,
            }
        ]

    def get_order(self, client_oid):
        return deepcopy(self.orders.get(client_oid))

    def submit_order(self, payload, instrument):
        assert self.allow_mutations
        self.writes.append(deepcopy(payload))
        role = (
            "entry"
            if not payload["reduceOnly"]
            else ("stop" if payload.get("stop") == "down" else "target")
            if "stop" in payload
            else "emergency"
        )
        if (role == "stop" and self.reject_stop) or (role == "target" and self.reject_target):
            raise KucoinError("test rejection", code="300004")
        order = dict(
            payload,
            id=str(len(self.orders) + 1),
            orderId=str(len(self.orders) + 1),
            dealSize=0,
            filledSize=0,
            isActive=True,
            status="open",
            stopTriggered=False,
        )
        if role == "entry":
            qty = payload["size"] if self.partial is None else self.partial
            self.quantity = qty
            order.update(
                filledSize=qty,
                dealSize=qty,
                isActive=False,
                status="done",
                avgDealPrice=str(payload["price"]),
            )
        if role == "emergency":
            qty = min(abs(self.quantity), payload["size"])
            self.quantity -= qty
            order.update(filledSize=qty, dealSize=qty, isActive=False, status="done")
        self.orders[payload["clientOid"]] = order
        if (role == "entry" and self.unknown_entry) or (role == "stop" and self.unknown_stop):
            raise UnknownOutcome("test ambiguous transport")
        return {"orderId": order["id"], "clientOid": payload["clientOid"]}

    def cancel_order(self, client_oid, symbol):
        self.writes.append({"cancel": client_oid, "symbol": symbol})
        self.orders[client_oid].update(isActive=False, status="done", cancelExist=True)
        return {"clientOid": client_oid}


def setup(tmp_path, venue=None):
    venue = venue or FakeVenue()
    store = Journal(tmp_path / "journal.sqlite3", account="live", initial_equity=10000)
    coordinator = ExecutionCoordinator(venue, store, Settings(), clock=lambda: NOW)
    return venue, store, coordinator, make_test_plan(), spec()


def arm(coordinator, plan, instrument):
    coordinator.stage(plan, instrument)
    coordinator.arm(plan.plan_id, NOW + 60000, acknowledgement=ARM_ACKNOWLEDGEMENT)


def test_requires_staged_exact_permit_and_mutation_capability(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path)
    with store:
        with pytest.raises(ExecutionBlocked, match="permit"):
            runner.execute(plan, instrument)
        runner.stage(plan, instrument)
        with pytest.raises(ExecutionBlocked, match="acknowledgement"):
            runner.arm(plan.plan_id, NOW + 60000, acknowledgement="yes")
        runner.arm(plan.plan_id, NOW + 60000, acknowledgement=ARM_ACKNOWLEDGEMENT)
        venue.allow_mutations = False
        with pytest.raises(ExecutionBlocked, match="read-only"):
            runner.execute(plan, instrument)
    assert venue.writes == []


def test_ioc_entry_native_reduce_only_protection_and_single_use(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path)
    with store:
        arm(runner, plan, instrument)
        result = runner.execute(plan, instrument)
        assert result["status"] == "PROTECTED"
        entry, stop, target = venue.writes
        assert entry["timeInForce"] == "IOC" and entry["price"] == str(plan.entry)
        assert entry["reduceOnly"] is False
        assert stop["reduceOnly"] is target["reduceOnly"] is True
        assert stop["stop"] == "down" and target["stop"] == "up"
        assert stop["stopPriceType"] == target["stopPriceType"] == "MP"
        assert stop["size"] == target["size"] == plan.contracts
        with pytest.raises(ExecutionBlocked):
            runner.execute(plan, instrument)
        assert len(venue.writes) == 3


def test_partial_ioc_fills_get_actual_size_protection(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path, FakeVenue(partial=7))
    with store:
        arm(runner, plan, instrument)
        result = runner.execute(plan, instrument)
    assert result["status"] == "PROTECTED" and result["filled_contracts"] == 7
    assert [p["size"] for p in venue.writes[1:]] == [7, 7]


def test_zero_fill_does_not_install_exit_orders(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path, FakeVenue(partial=0))
    with store:
        arm(runner, plan, instrument)
        assert runner.execute(plan, instrument)["status"] == "NO_FILL"
        assert len(venue.writes) == 1
        with pytest.raises(ExecutionBlocked, match="already reached"):
            runner.stage(plan, instrument)


def test_ambiguous_entry_persists_and_restart_never_resubmits(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path, FakeVenue(unknown_entry=True))
    arm(runner, plan, instrument)
    assert runner.execute(plan, instrument)["status"] == "UNKNOWN"
    assert store.account_state()["halted"]
    store.close()
    with Journal(tmp_path / "journal.sqlite3", account="live") as restarted:
        resumed = ExecutionCoordinator(venue, restarted, Settings(), clock=lambda: NOW)
        with pytest.raises(ExecutionBlocked):
            resumed.arm(plan.plan_id, NOW + 60000, acknowledgement=ARM_ACKNOWLEDGEMENT)
        # An operator/commissioned runner may protect a now-confirmed old fill;
        # the old entry's clientOid is never regenerated or submitted again.
        assert resumed.reconcile(allow_safety_writes=True)["status"] == "PROTECTED"
        assert sum(p.get("reduceOnly") is False for p in venue.writes) == 1
        assert resumed.status()["intents"]["entry"]["client_oid"] == client_oid(plan.plan_id, "entry")


def test_unknown_entry_not_found_latches_and_never_retries(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path, FakeVenue(unknown_entry=True))
    with store:
        arm(runner, plan, instrument)
        runner.execute(plan, instrument)
        venue.orders.clear()
        assert runner.reconcile(allow_safety_writes=True)["status"] == "UNKNOWN"
        assert len(venue.writes) == 1


def test_stop_rejection_flattens_only_confirmed_own_size(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path, FakeVenue(reject_stop=True))
    with store:
        arm(runner, plan, instrument)
        result = runner.execute(plan, instrument)
        assert result["status"] == "FLAT_PENDING_CLEANUP"
        assert venue.quantity == 0
        emergency = venue.writes[-1]
        assert emergency["reduceOnly"] is True and emergency["type"] == "market"
        assert emergency["size"] == plan.contracts
        assert runner.reconcile(allow_safety_writes=True)["status"] == "FLAT"
        assert store.account_state()["halted"]


def test_stop_timeout_close_uses_distinct_stable_id_and_cleans_stale_stop(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path, FakeVenue(unknown_stop=True))
    with store:
        arm(runner, plan, instrument)
        result = runner.execute(plan, instrument)
        assert result["status"] == "FLAT_PENDING_CLEANUP"
        assert runner.reconcile(allow_safety_writes=True)["status"] == "FLAT"
    submissions = [p for p in venue.writes if "cancel" not in p]
    assert len({p["clientOid"] for p in submissions}) == 3
    assert sum(p.get("stop") == "down" for p in submissions) == 1


def test_target_rejection_keeps_verified_native_stop(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path, FakeVenue(reject_target=True))
    with store:
        arm(runner, plan, instrument)
        assert runner.execute(plan, instrument)["status"] == "PROTECTED_STOP_ONLY"
        assert venue.quantity == plan.contracts
        assert venue.orders[client_oid(plan.plan_id, "stop")]["isActive"]
        assert store.account_state()["halted"]


def test_readonly_reconcile_does_not_cancel_exit_siblings(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path)
    with store:
        arm(runner, plan, instrument)
        runner.execute(plan, instrument)
        venue.quantity = 0
        venue.orders[client_oid(plan.plan_id, "target")].update(
            isActive=False, status="done", filledSize=plan.contracts, dealSize=plan.contracts
        )
        count = len(venue.writes)
        assert runner.reconcile()["status"] == "FLAT_PENDING_CLEANUP"
        assert len(venue.writes) == count
        assert runner.reconcile(allow_safety_writes=True)["status"] == "FLAT"
        cancels = [p["cancel"] for p in venue.writes if "cancel" in p]
        assert cancels == [client_oid(plan.plan_id, "stop")]


def test_disappeared_stop_cannot_reuse_stale_previous_observation(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path)
    with store:
        arm(runner, plan, instrument)
        runner.execute(plan, instrument)
        del venue.orders[client_oid(plan.plan_id, "stop")]
        assert runner.reconcile()["status"] == "UNKNOWN"
        assert runner.status()["intents"]["stop"]["observed"] is None


def test_unknown_extra_position_is_never_automatically_closed(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path)
    with store:
        arm(runner, plan, instrument)
        runner.execute(plan, instrument)
        venue.quantity += 1
        count = len(venue.writes)
        assert runner.close_position("operator exit")["status"] == "UNKNOWN"
        assert len(venue.writes) == count


def test_time_exit_is_reduce_only_and_cancels_only_owned_siblings(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path)
    with store:
        arm(runner, plan, instrument)
        runner.execute(plan, instrument)
        venue.orders["manual-order"] = {"id": "manual", "symbol": "XBTUSDTM", "isActive": True}
        result = runner.close_position("maximum holding period")
        assert result["status"] == "FLAT"
        assert venue.quantity == 0
        assert venue.orders["manual-order"]["isActive"] is True
        assert all(p["cancel"] != "manual-order" for p in venue.writes if "cancel" in p)


def test_actual_fee_hike_or_other_exposure_blocks_before_submit(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path)
    with store:
        arm(runner, plan, instrument)
        venue.fee = "0.001"
        with pytest.raises(ExecutionBlocked, match="ACTUAL_COST_RISK_LIMIT"):
            runner.execute(plan, instrument)
        venue.fee = "0.0006"
        venue.external = True
        with pytest.raises(ExecutionBlocked, match="EXISTING_ACCOUNT_POSITIONS"):
            runner.execute(plan, instrument)
        assert not venue.writes


def test_liquidation_buffer_invalid_triggers_confirmed_reduce_only_close(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path)
    venue.liquidation = "49500"
    with store:
        arm(runner, plan, instrument)
        result = runner.execute(plan, instrument)
        assert result["status"] == "FLAT_PENDING_CLEANUP"
        assert venue.quantity == 0
        assert [p.get("reduceOnly") for p in venue.writes] == [False, True]


def test_expired_permit_and_changed_plan_fail_without_submission(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path)
    with store:
        arm(runner, plan, instrument)
        with pytest.raises(ExecutionBlocked, match="exact plan"):
            runner.execute(replace(plan, stop=plan.stop - instrument.tick_size), instrument)
        runner.clock = lambda: NOW + 60001
        with pytest.raises(ExecutionBlocked, match="expired"):
            runner.execute(plan, instrument)
        assert not venue.writes


def test_cancel_partial_ioc_race_reconciles_final_larger_fill_before_stop(tmp_path):
    class CancelRaceVenue(FakeVenue):
        def submit_order(self, payload, instrument):
            result = super().submit_order(payload, instrument)
            if payload["reduceOnly"] is False:
                self.orders[payload["clientOid"]].update(
                    isActive=True, status="open", filledSize=3, dealSize=3
                )
                self.quantity = 3
            return result

        def cancel_order(self, client_oid, symbol):
            result = super().cancel_order(client_oid, symbol)
            # Another fill lands after cancellation was requested, before terminal.
            self.orders[client_oid].update(filledSize=8, dealSize=8)
            self.quantity = 8
            return result

    venue, store, runner, plan, instrument = setup(tmp_path, CancelRaceVenue())
    with store:
        arm(runner, plan, instrument)
        result = runner.execute(plan, instrument)
        assert result["status"] == "PROTECTED" and result["filled_contracts"] == 8
        exit_sizes = [p["size"] for p in venue.writes if p.get("stop")]
        assert exit_sizes == [8, 8]


def test_crash_after_exchange_acceptance_before_ack_persistence_reconciles(tmp_path):
    class ProcessCrash(BaseException):
        pass

    class CrashVenue(FakeVenue):
        def submit_order(self, payload, instrument):
            result = super().submit_order(payload, instrument)
            if payload["reduceOnly"] is False:
                raise ProcessCrash()
            return result

    venue, store, runner, plan, instrument = setup(tmp_path, CrashVenue())
    arm(runner, plan, instrument)
    with pytest.raises(ProcessCrash):
        runner.execute(plan, instrument)
    assert runner.status()["intents"]["entry"]["state"] == "SUBMITTING"
    store.close()
    with Journal(tmp_path / "journal.sqlite3", account="live") as reopened:
        fresh = ExecutionCoordinator(venue, reopened, Settings(), clock=lambda: NOW)
        with pytest.raises(ExecutionBlocked, match="unresolved"):
            fresh.stage(plan, instrument)
        assert fresh.reconcile(allow_safety_writes=True)["status"] == "PROTECTED"
        assert sum(p.get("reduceOnly") is False for p in venue.writes) == 1


def test_short_stop_target_direction_and_reduce_only_are_inverted(tmp_path):
    venue, store, runner, _, instrument = setup(tmp_path)
    signal = Signal(
        "XBTUSDTM",
        "READY",
        Direction.SHORT,
        "TREND_DOWN",
        "breakout",
        "short-001",
        NOW,
        NOW + 900000,
        D(50000),
        D(51000),
        D(47000),
        D(1000),
    )
    plan = make_plan(
        signal, instrument, venue.quote("XBTUSDTM"), RiskSnapshot(D(10000), D(10000)), Settings(), NOW
    )
    with store:
        entry = runner._payload(plan, "entry", plan.contracts)
        stop = runner._payload(plan, "stop", plan.contracts)
        target = runner._payload(plan, "target", plan.contracts)
        assert entry["side"] == "sell"
        assert stop["side"] == target["side"] == "buy"
        assert stop["stop"] == "up" and target["stop"] == "down"
        assert stop["reduceOnly"] is target["reduceOnly"] is True
        assert runner._valid_stop(dict(stop, isActive=True, status="open"), plan, plan.contracts)
        assert runner._valid_stop(
            dict(target, isActive=True, status="open"), plan, plan.contracts, target=True
        )


def test_fully_exited_bot_position_followed_by_smaller_foreign_position_not_closed(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path)
    with store:
        arm(runner, plan, instrument)
        runner.execute(plan, instrument)
        # Bot target already closed its entire entry. A different actor creates
        # a new smaller position with the same symbol/direction.
        venue.orders[client_oid(plan.plan_id, "target")].update(
            isActive=False, status="done", filledSize=plan.contracts, dealSize=plan.contracts
        )
        venue.quantity = 5
        count = len(venue.writes)
        assert runner.close_position("time exit")["status"] == "UNKNOWN"
        assert len(venue.writes) == count
        assert runner.reconcile(allow_safety_writes=True)["status"] == "UNKNOWN"
        assert len(venue.writes) == count


def test_manual_unattributed_position_reduction_does_not_authorize_further_close(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path)
    with store:
        arm(runner, plan, instrument)
        runner.execute(plan, instrument)
        venue.quantity -= 1  # No corresponding owned exit fill.
        count = len(venue.writes)
        assert runner.close_position("time exit")["status"] == "UNKNOWN"
        assert len(venue.writes) == count


def test_partial_owned_target_fill_leaves_exact_attributable_residual(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path)
    with store:
        arm(runner, plan, instrument)
        runner.execute(plan, instrument)
        venue.orders[client_oid(plan.plan_id, "target")].update(filledSize=4, dealSize=4)
        venue.quantity -= 4
        assert runner.reconcile()["remaining_contracts"] == plan.contracts - 4
        assert runner.close_position("time exit")["status"] == "FLAT"
        close = [p for p in venue.writes if p.get("type") == "market" and "stop" not in p]
        assert close[-1]["size"] == plan.contracts - 4


def test_auto_margin_enabled_after_fill_closes_attributed_size(tmp_path):
    class AutoMarginVenue(FakeVenue):
        def positions(self, symbol=None):
            return [dict(p, autoDeposit=True) for p in super().positions(symbol)]

    venue, store, runner, plan, instrument = setup(tmp_path, AutoMarginVenue())
    with store:
        arm(runner, plan, instrument)
        assert runner.execute(plan, instrument)["status"] == "FLAT_PENDING_CLEANUP"
        assert venue.quantity == 0
        assert venue.writes[-1]["reduceOnly"] is True


def test_delayed_position_snapshot_is_bounded_then_protected(tmp_path):
    class DelayedPositionVenue(FakeVenue):
        reads = 0

        def positions(self, symbol=None):
            self.reads += 1
            if self.reads <= 2:
                return []
            return super().positions(symbol)

    venue, store, runner, plan, instrument = setup(tmp_path, DelayedPositionVenue())
    with store:
        arm(runner, plan, instrument)
        assert runner.execute(plan, instrument)["status"] == "PROTECTED"
        assert [p["size"] for p in venue.writes[1:]] == [plan.contracts, plan.contracts]


def test_unchanged_protection_polls_update_timestamp_without_audit_growth(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path)
    with store:
        arm(runner, plan, instrument)
        runner.execute(plan, instrument)
        runner.reconcile()
        before = len(store.events(1000))
        runner.clock = lambda: NOW + 5000
        for _ in range(3):
            assert runner.reconcile()["status"] == "PROTECTED"
        assert len(store.events(1000)) == before
        assert runner.status()["updated_ms"] == NOW + 5000
        # Real execution evidence changes continue to be audited.
        venue.orders[client_oid(plan.plan_id, "target")].update(filledSize=2, dealSize=2)
        venue.quantity -= 2
        runner.reconcile()
        assert len(store.events(1000)) > before


def test_repeated_identical_unknown_halts_do_not_grow_audit_log(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path, FakeVenue(unknown_entry=True))
    with store:
        arm(runner, plan, instrument)
        runner.execute(plan, instrument)
        venue.orders.clear()
        runner.reconcile()
        before = len(store.events(1000))
        for _ in range(3):
            assert runner.reconcile()["status"] == "UNKNOWN"
        assert len(store.events(1000)) == before


def test_completed_execution_full_archive_survives_staging_next_plan(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path)
    with store:
        arm(runner, plan, instrument)
        runner.execute(plan, instrument)
        assert runner.close_position("reviewed time exit")["status"] == "FLAT"
        archive_key = "execution:archive:" + plan.plan_id
        first = store.get(archive_key)
        assert first["plan"]["stop"] == str(plan.stop)
        assert first["instrument"]["multiplier"] == str(instrument.multiplier)
        assert first["intents"]["entry"]["client_oid"] == client_oid(plan.plan_id, "entry")
        assert first["intents"]["entry"]["observed"]["filledSize"] == plan.contracts
        assert first["intents"]["entry"]["observed"]["avgDealPrice"] == str(plan.entry)
        assert first["intents"]["emergency"]["exchange_order_id"]
        second = replace(plan, plan_id="plan-two", signal_id="signal-two")
        runner.stage(second, instrument)
        assert runner.status()["plan"]["plan_id"] == second.plan_id
        assert store.get(archive_key) == first
        history = store.execution_history()
        assert history["items"][0]["execution"] == first
        assert history["next_cursor"] is None
        lifecycle = [
            event["payload"]["execution"]
            for event in store.events(1000)
            if event["kind"] == "execution_transition" and event["payload"]["plan_id"] == plan.plan_id
        ]
        assert any(record["status"] == "PROTECTED" for record in lifecycle)
        assert any(record["status"] == "FLAT" and record["remaining_contracts"] == 0 for record in lifecycle)
    with Journal(tmp_path / "journal.sqlite3", account="live", read_only=True) as reopened:
        assert reopened.execution_history()["items"][0]["execution"] == first


def test_terminal_archive_is_write_once_and_archived_plan_id_cannot_reenter(tmp_path):
    venue, store, runner, plan, instrument = setup(tmp_path, FakeVenue(partial=0))
    with store:
        arm(runner, plan, instrument)
        runner.execute(plan, instrument)
        key = "execution:archive:" + plan.plan_id
        original = store.get(key)
        before = store.execution_history()["items"][0]["archived_ms"]
        store.set(key, original, NOW + 10000)  # Identical replay preserves archive time.
        assert store.execution_history()["items"][0]["archived_ms"] == before
        with pytest.raises(ValueError, match="immutable"):
            store.set(key, dict(original, status="ALTERED"), NOW + 20000)
        with pytest.raises(ExecutionBlocked, match="archived"):
            runner.stage(replace(plan, signal_id="different-signal-same-plan-id"), instrument)
        # A later observation may call a no-fill plan flat. Its original terminal
        # record stays immutable while the later full event preserves that view.
        assert runner.reconcile()["status"] == "FLAT"
        assert store.get(key) == original


def test_archive_conflict_rolls_back_active_update_and_audit_event(tmp_path):
    _, store, _, _, _ = setup(tmp_path)
    with store:
        key = "execution:archive:existing"
        store.set(key, {"proof": "original"}, NOW)
        store.set("execution:active", {"status": "before"}, NOW)
        events_before = store.events(1000)
        with pytest.raises(ValueError, match="immutable"):
            store.transition(
                "execution:active",
                {"status": "after"},
                "execution_transition",
                {"proof": "proposed"},
                NOW + 1000,
                immutable_state=(key, {"proof": "conflicting"}),
            )
        assert store.get("execution:active") == {"status": "before"}
        assert store.get(key) == {"proof": "original"}
        assert store.events(1000) == events_before


def test_execution_history_cursor_handles_same_timestamp_and_account_scope(tmp_path):
    _, store, runner, plan, instrument = setup(tmp_path, FakeVenue(partial=0))
    with store:
        for identifier in ("plan-a", "plan-b", "plan-c"):
            candidate = replace(plan, plan_id=identifier, signal_id="signal-" + identifier)
            arm(runner, candidate, instrument)
            assert runner.execute(candidate, instrument)["status"] == "NO_FILL"
        first = store.execution_history(2)
        assert [item["plan_id"] for item in first["items"]] == ["plan-c", "plan-b"]
        second = store.execution_history(2, before=first["next_cursor"])
        assert [item["plan_id"] for item in second["items"]] == ["plan-a"]
        assert second["next_cursor"] is None
        with pytest.raises(ValueError, match="cursor"):
            store.execution_history(before={"archived_ms": NOW})
    with Journal(tmp_path / "journal.sqlite3", account="paper") as paper:
        assert paper.execution_history()["items"] == []
