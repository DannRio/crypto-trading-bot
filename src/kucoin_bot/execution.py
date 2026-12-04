"""Durable, manually commissioned, single-position live execution.

The dashboard never calls this module. A local operator stages and arms one exact
plan; a second execution of an uncertain plan only reconciles its original IDs.
Native stops survive process shutdown, but this is not atomic exchange OCO.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from typing import Callable, Protocol

from kucoin_bot.config import Settings
from kucoin_bot.domain import (
    Direction,
    Instrument,
    TradePlan,
    dec,
    fingerprint,
    now_ms,
    plan_from_dict,
    primitive,
)
from kucoin_bot.kucoin import KucoinClient, KucoinError, UnknownOutcome


ARM_ACKNOWLEDGEMENT = "I UNDERSTAND LIVE FUTURES ORDERS"
_ACTIVE_KEY = "execution:active"
_FINAL = {"FLAT", "NO_FILL", "REJECTED"}


class ExecutionBlocked(RuntimeError):
    pass


class ExecutionStore(Protocol):
    def get(self, key: str, default=None): ...
    def set(self, key: str, value, at_ms: int | None = None): ...
    def transition(self, key, value, kind, payload, at_ms, event_id=None, *, immutable_state=None): ...
    def halt(self, reason: str, at_ms: int | None = None): ...
    def account_state(self) -> dict: ...


def client_oid(plan_id: str, role: str) -> str:
    """40-character maximum; stable across process restarts and timeout recovery."""
    return "kcf-" + fingerprint({"plan_id": plan_id, "role": role})[:32]


def _terminal(order: dict | None) -> bool:
    if order is None:
        return False
    return order.get("isActive") is False or order.get("status") in {
        "done",
        "filled",
        "canceled",
        "cancelled",
    }


def _filled(order: dict) -> int:
    values = [dec(order[k]) for k in ("filledSize", "dealSize") if order.get(k) is not None]
    if not values or any(v < 0 or v != v.to_integral_value() for v in values) or len(set(values)) > 1:
        raise ExecutionBlocked("Missing or inconsistent filled contract count")
    return int(values[0])


class ExecutionCoordinator:
    """Only one attributable live position at a time, on a dedicated account.

    ``stage``/``arm`` only write the local journal. ``execute`` can send orders,
    and requires ``KucoinClient(allow_mutations=True)`` plus a valid one-use permit.
    ``reconcile`` is read-only remotely unless ``allow_safety_writes=True``.
    """

    def __init__(
        self,
        client: KucoinClient,
        journal: ExecutionStore,
        settings: Settings,
        *,
        clock: Callable[[], int] = now_ms,
    ):
        self.client = client
        self.journal = journal
        self.settings = settings.validate()
        self.clock = clock
        if getattr(journal, "account", "live") != "live":
            raise ExecutionBlocked("Live execution requires a separate journal account named live")

    def status(self) -> dict:
        return self.journal.get(_ACTIVE_KEY, {"status": "DISARMED"})

    def _write(self, record: dict, status: str, *, detail: str = "") -> dict:
        record = deepcopy(record)
        record["status"] = status
        record["updated_ms"] = self.clock()
        if detail:
            record["detail"] = detail
        previous = self.journal.get(_ACTIVE_KEY)
        # Polling native orders is a heartbeat unless lifecycle or execution
        # evidence changed. Preserve the fresh observation without an unbounded
        # audit event every five seconds. Actual fills/status changes stay audited.
        unchanged = previous is not None and {
            key: value for key, value in previous.items() if key != "updated_ms"
        } == {key: value for key, value in record.items() if key != "updated_ms"}
        archive_key = "execution:archive:" + record["plan"]["plan_id"]
        archive = (
            (archive_key, record) if status in _FINAL and self.journal.get(archive_key) is None else None
        )
        if unchanged and archive is None:
            self.journal.set(_ACTIVE_KEY, record, record["updated_ms"])
            return record
        payload = {
            "plan_id": record["plan"]["plan_id"],
            "status": status,
            "detail": detail,
            "intent_states": {role: intent["state"] for role, intent in record["intents"].items()},
            "execution": record,
        }
        self.journal.transition(
            _ACTIVE_KEY,
            record,
            "execution_transition",
            payload,
            record["updated_ms"],
            immutable_state=archive,
        )
        return record

    def _halt(self, record: dict, reason: str, *, status: str = "HALTED") -> dict:
        # Persisting the uncertain lifecycle comes before a separate account halt;
        # either record independently prevents another entry after a crash.
        record["permit"] = None
        record["halt_reason"] = reason
        record = self._write(record, status, detail=reason)
        account = self.journal.account_state()
        if not account.get("halted") or account.get("halt_reason") != reason:
            self.journal.halt(reason, self.clock())
        return record

    def _validate_plan(self, plan: TradePlan, instrument: Instrument) -> None:
        if plan.symbol != instrument.symbol or plan.config_hash != self.settings.config_hash:
            raise ExecutionBlocked("Plan symbol/configuration changed; stage a new risk-reviewed plan")
        if plan.margin_mode != "ISOLATED" or plan.position_side != "BOTH":
            raise ExecutionBlocked("Unsupported position/margin mode")
        if (
            plan.multiplier != instrument.multiplier
            or not isinstance(plan.contracts, int)
            or isinstance(plan.contracts, bool)
            or plan.contracts <= 0
        ):
            raise ExecutionBlocked("Invalid contract units")
        if plan.contracts % instrument.lot_size or plan.contracts > min(
            instrument.max_order_qty, instrument.market_max_order_qty
        ):
            raise ExecutionBlocked("Plan violates contract quantity limits")
        if plan.leverage != self.settings.risk.leverage or dec(plan.leverage) > instrument.max_leverage:
            raise ExecutionBlocked("Plan leverage changed or exceeds contract limits")
        if any(dec(p) <= 0 or dec(p) % instrument.tick_size for p in (plan.entry, plan.stop, plan.target)):
            raise ExecutionBlocked("Plan prices violate contract precision")
        side = plan.direction.sign
        if side * (plan.entry - plan.stop) <= 0 or side * (plan.target - plan.entry) <= 0:
            raise ExecutionBlocked("Invalid stop/target geometry")
        if (
            plan.notional_usdt != instrument.quantity(plan.contracts) * plan.entry
            or plan.margin_usdt != plan.notional_usdt / plan.leverage
        ):
            raise ExecutionBlocked("Plan notional/margin arithmetic does not match its contracts")
        if plan.risk_usdt <= 0 or plan.estimated_cost_usdt < 0:
            raise ExecutionBlocked("Invalid risk estimate")

    def stage(self, plan: TradePlan, instrument: Instrument) -> dict:
        self._validate_plan(plan, instrument)
        if self.clock() >= plan.expires_ms or self.clock() < plan.created_ms:
            raise ExecutionBlocked("Cannot stage an expired or future plan")
        previous = self.status()
        if previous["status"] not in _FINAL | {"DISARMED", "STAGED", "ARMED"}:
            raise ExecutionBlocked("An unresolved execution exists; reconcile before staging another plan")
        if self.journal.account_state().get("halted"):
            raise ExecutionBlocked("Live account is halted; review and reconcile its durable state")
        if self.journal.get("execution:signal:" + plan.signal_id):
            raise ExecutionBlocked("This signal already reached the live execution boundary")
        if self.journal.get("execution:archive:" + plan.plan_id) is not None:
            raise ExecutionBlocked("This completed plan ID is archived and cannot be reused")
        record = {
            "plan": primitive(plan),
            "plan_hash": fingerprint(plan),
            "instrument": primitive(instrument),
            "config": primitive(self.settings),
            "intents": {},
            "permit": None,
            "filled_contracts": 0,
            "status": "STAGED",
        }
        return self._write(record, "STAGED")

    def arm(self, plan_id: str, expires_ms: int, *, acknowledgement: str) -> dict:
        record = self.status()
        if record["status"] not in {"STAGED", "ARMED"} or record.get("plan", {}).get("plan_id") != plan_id:
            raise ExecutionBlocked(
                "Stage the exact plan before arming; unresolved executions cannot be armed"
            )
        if acknowledgement != ARM_ACKNOWLEDGEMENT:
            raise ExecutionBlocked("Explicit live-futures acknowledgement is required")
        if self.journal.account_state().get("halted") or self.journal.get(
            "execution:signal:" + record["plan"]["signal_id"]
        ):
            raise ExecutionBlocked("Live account or signal is blocked")
        now = self.clock()
        if not now < expires_ms <= min(record["plan"]["expires_ms"], now + 300_000):
            raise ExecutionBlocked(
                "Live permit must expire within five minutes and before the signal expires"
            )
        record["permit"] = {
            "plan_id": plan_id,
            "plan_hash": record["plan_hash"],
            "config_hash": self.settings.config_hash,
            "issued_ms": now,
            "expires_ms": expires_ms,
            "used": False,
        }
        return self._write(record, "ARMED")

    def disarm(self) -> dict:
        record = self.status()
        if record["status"] == "DISARMED":
            return record
        if record["status"] not in {"STAGED", "ARMED"}:
            raise ExecutionBlocked("Disarming cannot erase pending orders or positions; reconcile them")
        record["permit"] = None
        return self._write(record, "STAGED")

    def preflight(self, plan: TradePlan, instrument: Instrument) -> dict:
        """Read-only exchange inspection; no mode/leverage changes are performed."""
        self._validate_plan(plan, instrument)
        report = self.client.preflight((plan.symbol,))
        reasons = list(report["reasons"])
        fresh = self.client.contracts().get(plan.symbol)
        if fresh is None:
            reasons.append("CONTRACT_NOT_OPEN")
        else:
            try:
                self._validate_plan(plan, fresh)
            except ExecutionBlocked:
                reasons.append("CONTRACT_RULES_CHANGED")
        now = self.client.exchange_now_ms()
        if not plan.created_ms <= now < plan.expires_ms:
            reasons.append("PLAN_EXPIRED_OR_FUTURE")
        if self.journal.account_state().get("halted"):
            reasons.append("JOURNAL_HALTED")
        account = report["account"]
        equity = dec(account["accountEquity"])
        available = dec(account.get("availableMargin", account["availableBalance"]))
        actual_fees = self.client.actual_fees(plan.symbol)
        fee = max(dec(plan.fee_rate), dec(self.settings.risk.fee_rate), dec(actual_fees["takerFeeRate"]))
        quote = self.client.quote(plan.symbol)
        age = self.client.exchange_now_ms() - quote.timestamp
        risk = self.settings.risk
        if not -1500 <= age <= risk.max_quote_age_seconds * 1000:
            reasons.append("STALE_QUOTE")
        if quote.spread_bps > dec(risk.max_spread_bps):
            reasons.append("SPREAD_LIMIT")
        if abs((quote.bid + quote.ask) / 2 - quote.mark) / quote.mark * 10000 > dec(
            risk.max_mark_divergence_bps
        ):
            reasons.append("MARK_DIVERGENCE")
        side = plan.direction.sign
        executable = quote.ask if side == 1 else quote.bid
        if side * (executable - plan.entry) > 0:
            reasons.append("PRICE_BEYOND_REVIEWED_IOC_LIMIT")
        if side * (quote.mark - plan.stop) <= 0 or side * (plan.target - quote.mark) <= 0:
            reasons.append("PROTECTIVE_TRIGGER_ALREADY_CROSSED")
        if plan.contracts > dec(min(quote.bid_size, quote.ask_size)) * dec(risk.max_book_participation):
            reasons.append("VISIBLE_LIQUIDITY_LIMIT")
        if fresh and fresh.funding_rate * side > dec(risk.max_funding_rate):
            reasons.append("FUNDING_LIMIT")
        slip = dec(risk.slippage_bps) / 10000
        stop_fill = plan.stop * (1 - side * slip)
        target_fill = plan.target * (1 - side * slip)
        quantity = instrument.quantity(plan.contracts)
        loss = quantity * (side * (plan.entry - stop_fill) + fee * (plan.entry + stop_fill))
        reward = quantity * (side * (target_fill - plan.entry) - fee * (plan.entry + target_fill))
        if loss <= 0 or loss > plan.risk_usdt or loss > equity * dec(risk.risk_per_trade):
            reasons.append("ACTUAL_COST_RISK_LIMIT")
        if loss > 0 and reward / loss < dec(risk.min_net_reward_risk):
            reasons.append("ACTUAL_COST_REWARD_RISK")
        required_margin = plan.margin_usdt + max(plan.estimated_cost_usdt, plan.notional_usdt * fee)
        if required_margin > min(available, equity * dec(risk.max_margin_fraction)):
            reasons.append("AVAILABLE_MARGIN_LIMIT")
        if plan.notional_usdt > equity * dec(risk.max_gross_notional):
            reasons.append("GROSS_EXPOSURE_LIMIT")
        date = datetime.fromtimestamp(now / 1000, timezone.utc).date().isoformat()
        checkpoint = self.journal.get("execution:risk_checkpoint", {})
        daily_start = (
            dec(checkpoint.get("daily_start_equity", equity)) if checkpoint.get("date") == date else equity
        )
        peak = max(equity, dec(checkpoint.get("peak_equity", equity)))
        if equity <= 0 or equity <= daily_start * (1 - dec(risk.daily_loss_limit)):
            reasons.append("DAILY_LOSS_LIMIT")
        if equity <= peak * (1 - dec(risk.max_drawdown)):
            reasons.append("DRAWDOWN_LIMIT")
        report.update(
            {
                "ready": not reasons,
                "reasons": list(dict.fromkeys(reasons)),
                "quote": primitive(quote),
                "actual_taker_fee": str(fee),
                "recomputed_risk_usdt": str(loss),
                "risk_checkpoint": {
                    "date": date,
                    "daily_start_equity": str(daily_start),
                    "peak_equity": str(peak),
                },
                "observed_ms": now,
            }
        )
        return report

    def _payload(self, plan: TradePlan, role: str, contracts: int) -> dict:
        payload = {
            "clientOid": client_oid(plan.plan_id, role),
            "symbol": plan.symbol,
            "marginMode": "ISOLATED",
            "positionSide": "BOTH",
            "leverage": plan.leverage,
            "size": contracts,
        }
        if role == "entry":
            # make_plan already budgets adverse slippage in entry. No second slip.
            payload.update(
                side=plan.direction.entry_side,
                type="limit",
                price=str(plan.entry),
                timeInForce="IOC",
                reduceOnly=False,
            )
        elif role == "emergency":
            payload.update(side=plan.direction.exit_side, type="market", reduceOnly=True)
        else:
            stop = role == "stop"
            trigger = plan.stop if stop else plan.target
            trigger_direction = "down" if (plan.direction is Direction.LONG) == stop else "up"
            payload.update(
                side=plan.direction.exit_side,
                type="market",
                reduceOnly=True,
                stop=trigger_direction,
                stopPrice=str(trigger),
                stopPriceType="MP",
            )
        return payload

    def _submit(
        self, record: dict, plan: TradePlan, instrument: Instrument, role: str, contracts: int
    ) -> tuple[dict, bool]:
        if role in record["intents"]:
            raise ExecutionBlocked("An existing intent may only be reconciled, never submitted again")
        payload = self._payload(plan, role, contracts)
        self.client.validate_order(payload, instrument)
        record["intents"][role] = {
            "client_oid": payload["clientOid"],
            "payload": payload,
            "state": "SUBMITTING",
        }
        record = self._write(
            record,
            "ENTRY_PENDING" if role == "entry" else "PROTECTING" if role in {"stop", "target"} else "EXITING",
        )
        try:
            acknowledgement = self.client.submit_order(payload, instrument)
        except UnknownOutcome:
            record["intents"][role]["state"] = "UNKNOWN"
            return self._halt(record, f"{role.upper()}_OUTCOME_UNKNOWN", status="UNKNOWN"), False
        except KucoinError as exc:
            record["intents"][role].update(state="REJECTED", code=exc.code)
            return self._halt(
                record, f"{role.upper()}_REJECTED", status="REJECTED" if role == "entry" else "HALTED"
            ), False
        record["intents"][role].update(
            state="ACKNOWLEDGED", exchange_order_id=str(acknowledgement["orderId"])
        )
        return self._write(record, record["status"]), True

    def _lookup(self, record: dict, role: str) -> tuple[dict, dict | None]:
        intent = record["intents"][role]
        if intent["state"] == "REJECTED":
            order = dict(intent["payload"], isActive=False, status="rejected", filledSize=0, dealSize=0)
        else:
            order = self.client.get_order(intent["client_oid"])
        if order is None:
            was_unknown = intent["state"] == "UNKNOWN" and intent.get("observed") is None
            intent["observed"] = None
            intent["state"] = "UNKNOWN"
            record = self._write(
                record,
                record["status"],
                detail="" if was_unknown else "Original order lookup returned no record",
            )
        if order is not None:
            expected = intent["payload"]
            if (
                order.get("clientOid") != expected["clientOid"]
                or order.get("symbol") != expected["symbol"]
                or order.get("side") != expected["side"]
            ):
                raise ExecutionBlocked("Order lookup does not match the persisted intent")
            # Store only reconciliation fields; no authenticated request material.
            intent["observed"] = {
                key: order[key]
                for key in (
                    "id",
                    "orderId",
                    "clientOid",
                    "symbol",
                    "side",
                    "type",
                    "size",
                    "filledSize",
                    "dealSize",
                    "status",
                    "isActive",
                    "reduceOnly",
                    "stop",
                    "stopPrice",
                    "stopPriceType",
                    "stopTriggered",
                    "avgDealPrice",
                    "cancelExist",
                )
                if key in order
            }
            if intent["state"] != "REJECTED":
                intent["state"] = "TERMINAL" if _terminal(order) else "OPEN"
        return record, order

    def _cancel(self, record: dict, role: str, plan: TradePlan) -> tuple[dict, bool]:
        intent = record["intents"][role]
        # Persist cancellation uncertainty separately; never recreate the order.
        if intent.get("cancel_state") in {"SUBMITTING", "UNKNOWN", "ACKNOWLEDGED"}:
            return record, False
        intent["cancel_state"] = "SUBMITTING"
        record = self._write(record, record["status"])
        try:
            self.client.cancel_order(intent["client_oid"], plan.symbol)
        except UnknownOutcome:
            record["intents"][role]["cancel_state"] = "UNKNOWN"
            return self._halt(record, "CANCEL_OUTCOME_UNKNOWN", status="UNKNOWN"), False
        except KucoinError as exc:
            # A filled/cancelled race is resolved by reading its final state.
            record["intents"][role].update(cancel_state="REJECTED", cancel_code=exc.code)
            return self._write(record, record["status"]), False
        record["intents"][role]["cancel_state"] = "ACKNOWLEDGED"
        return self._write(record, record["status"]), True

    def _position(self, plan: TradePlan, filled: int) -> tuple[int, dict | None]:
        rows = [p for p in self.client.positions(plan.symbol) if dec(p["currentQty"]) != 0]
        if not rows:
            return 0, None
        if len(rows) != 1:
            raise ExecutionBlocked("Multiple position legs cannot be attributed to this plan")
        position = rows[0]
        signed = dec(position["currentQty"])
        if signed != signed.to_integral_value() or signed * plan.direction.sign <= 0 or abs(signed) > filled:
            raise ExecutionBlocked("Position contains unexplained contracts; no automatic close is allowed")
        if position.get("positionSide") != "BOTH" or position.get("marginMode") != "ISOLATED":
            raise ExecutionBlocked("Position mode differs from reviewed plan")
        return int(abs(signed)), position

    def _owned_position(self, record: dict, plan: TradePlan) -> tuple[dict, int, dict | None]:
        """Reconcile exact remaining contracts from this plan's own executions.

        Merely checking quantity <= the original entry is insufficient: a previous
        bot position may have closed and a user may have opened a smaller one.
        Unknown exit execution totals cannot authorize an emergency close.
        """
        record, entry = self._lookup(record, "entry")
        if not _terminal(entry):
            raise ExecutionBlocked("Entry is not terminal; residual ownership is unknown")
        entered = _filled(entry)
        if entered > plan.contracts:
            raise ExecutionBlocked("Unexpected entry overfill")
        exited = 0
        for role in ("stop", "target", "emergency"):
            if role not in record["intents"]:
                continue
            record, order = self._lookup(record, role)
            if order is None or order.get("reduceOnly") is not True:
                raise ExecutionBlocked("Owned exit execution state is unknown")
            exited += _filled(order)
        remaining = entered - exited
        if remaining < 0:
            raise ExecutionBlocked("Owned exits exceed owned entry executions")
        actual, position = self._position(plan, entered)
        if actual != remaining:
            raise ExecutionBlocked("Position does not equal original entry minus owned exit fills")
        record["filled_contracts"] = entered
        record["remaining_contracts"] = remaining
        return record, remaining, position

    def _valid_stop(
        self, order: dict | None, plan: TradePlan, contracts: int, *, target: bool = False
    ) -> bool:
        if order is None or _terminal(order) or order.get("stopTriggered") is True:
            return False
        try:
            size = dec(order["size"])
            trigger = dec(order["stopPrice"])
        except (KeyError, TypeError, ValueError):
            return False
        expected_trigger = plan.target if target else plan.stop
        expected_direction = "up" if (plan.direction is Direction.LONG) == target else "down"
        return (
            order.get("reduceOnly") is True
            and order.get("side") == plan.direction.exit_side
            and order.get("type") == "market"
            and order.get("stopPriceType") == "MP"
            and order.get("stop") == expected_direction
            and trigger == expected_trigger
            and size >= contracts
        )

    def _emergency_close(self, record: dict, plan: TradePlan, instrument: Instrument) -> dict:
        """One close intent only, after terminal entry and attributable exposure."""
        record, entry = self._lookup(record, "entry")
        if not _terminal(entry):
            return self._halt(record, "ENTRY_NOT_TERMINAL_CANNOT_SAFELY_FLATTEN")
        record, contracts, _ = self._owned_position(record, plan)
        if not contracts:
            return self._write(record, "FLAT_PENDING_CLEANUP")
        if "emergency" in record["intents"]:
            return self._halt(record, "EXISTING_EMERGENCY_INTENT_REQUIRES_RECONCILIATION", status="UNKNOWN")
        record, acknowledged = self._submit(record, plan, instrument, "emergency", contracts)
        if not acknowledged:
            return record
        record, close = self._lookup(record, "emergency")
        record, remaining, _ = self._owned_position(record, plan)
        if _terminal(close) and remaining == 0:
            return self._write(
                record,
                "FLAT_PENDING_CLEANUP",
                detail="Emergency close confirmed; reconcile owned exit orders",
            )
        return self._halt(record, "EMERGENCY_CLOSE_NOT_CONFIRMED", status="UNKNOWN")

    def _protect(
        self, record: dict, plan: TradePlan, instrument: Instrument, contracts: int, position: dict
    ) -> dict:
        if contracts <= 0:
            return record
        if position.get("autoDeposit") is True:
            record = self._halt(record, "AUTOMATIC_MARGIN_DEPOSIT_ENABLED_AFTER_FILL")
            return self._emergency_close(record, plan, instrument)
        liquidation = dec(position.get("liquidationPrice", "0"))
        if liquidation <= 0 or plan.direction.sign * (plan.stop - liquidation) <= instrument.tick_size:
            record = self._halt(record, "STOP_NOT_SAFELY_BEFORE_LIQUIDATION")
            return self._emergency_close(record, plan, instrument)
        if "stop" not in record["intents"]:
            record, acknowledged = self._submit(record, plan, instrument, "stop", contracts)
            if not acknowledged:
                # Even a stop timeout may have created a stop. A single reduce-only
                # close cannot reverse a position; its own timeout is not retried.
                return self._emergency_close(record, plan, instrument)
        record, stop = self._lookup(record, "stop")
        if not self._valid_stop(stop, plan, contracts):
            record = self._halt(record, "NATIVE_STOP_NOT_VERIFIED")
            return self._emergency_close(record, plan, instrument)
        if "target" not in record["intents"]:
            record, acknowledged = self._submit(record, plan, instrument, "target", contracts)
            if not acknowledged:
                return self._halt(record, "TARGET_UNCONFIRMED_STOP_RETAINED", status="PROTECTED_STOP_ONLY")
        record, target = self._lookup(record, "target")
        if not self._valid_stop(target, plan, contracts, target=True):
            return self._halt(record, "TARGET_NOT_VERIFIED_STOP_RETAINED", status="PROTECTED_STOP_ONLY")
        # A protective exit can fill while its sibling is being installed.
        record, remaining, _ = self._owned_position(record, plan)
        record, stop = self._lookup(record, "stop")
        if remaining == 0:
            record = self._write(record, "FLAT_PENDING_CLEANUP")
            return self.reconcile(plan, instrument, allow_safety_writes=True)
        if not self._valid_stop(stop, plan, remaining):
            record = self._halt(record, "STOP_CHANGED_WHILE_TARGET_INSTALLING")
            return self._emergency_close(record, plan, instrument)
        return self._write(
            record,
            "PROTECTED",
            detail="Both native reduce-only exits verified; monitor and reconcile until flat",
        )

    def execute(self, plan: TradePlan, instrument: Instrument) -> dict:
        record = self.status()
        self._validate_plan(plan, instrument)
        if not self.client.allow_mutations:
            raise ExecutionBlocked("Client is read-only; no live orders were sent")
        permit = record.get("permit") or {}
        if (
            record["status"] != "ARMED"
            or record.get("plan_hash") != fingerprint(plan)
            or permit.get("used") is not False
            or permit.get("plan_hash") != fingerprint(plan)
            or permit.get("config_hash") != self.settings.config_hash
        ):
            raise ExecutionBlocked("No valid one-use permit exists for this exact plan")
        if not permit.get("issued_ms", 0) <= self.clock() < permit.get("expires_ms", 0):
            raise ExecutionBlocked("Live permit expired or local clock moved backwards")
        report = self.preflight(plan, instrument)
        if not report["ready"]:
            raise ExecutionBlocked("Preflight blocked: " + ", ".join(report["reasons"]))
        if self.clock() >= permit["expires_ms"] or self.client.exchange_now_ms() >= plan.expires_ms:
            raise ExecutionBlocked("Permit or signal expired during preflight")
        # A write failure here aborts before any exchange mutation.
        self.journal.set("execution:risk_checkpoint", report["risk_checkpoint"], self.clock())
        self.journal.set(
            "execution:signal:" + plan.signal_id,
            {"plan_id": plan.plan_id, "at_ms": self.clock()},
            self.clock(),
        )
        record["permit"]["used"] = True
        record["preflight"] = {
            "observed_ms": report["observed_ms"],
            "actual_taker_fee": report["actual_taker_fee"],
        }
        record = self._write(record, "ENTRY_PENDING")
        try:
            record, acknowledged = self._submit(record, plan, instrument, "entry", plan.contracts)
            if not acknowledged:
                return record
            order = None
            for _ in range(4):
                record, order = self._lookup(record, "entry")
                if _terminal(order):
                    break
                self.client.sleeper(0.2)
            if not _terminal(order):
                record, _ = self._cancel(record, "entry", plan)
                for _ in range(4):
                    record, order = self._lookup(record, "entry")
                    if _terminal(order):
                        break
                    self.client.sleeper(0.2)
            if not _terminal(order):
                return self._halt(record, "ENTRY_FINAL_SIZE_UNKNOWN", status="UNKNOWN")
            filled = _filled(order)
            record["filled_contracts"] = filled
            if filled > plan.contracts:
                return self._halt(record, "ENTRY_OVERFILLED_UNEXPLAINED_POSITION")
            contracts, position = self._position(plan, filled)
            # The exchange documents a short order-settlement delay. Give a fresh
            # position read bounded time to catch up; never infer a fill from ACK.
            for _ in range(3):
                if contracts == filled:
                    break
                self.client.sleeper(0.2)
                contracts, position = self._position(plan, filled)
            if filled == 0 and contracts == 0:
                record["permit"] = None
                return self._write(record, "NO_FILL")
            if contracts != filled:
                return self._halt(record, "ENTRY_POSITION_QUANTITY_NOT_RECONCILED", status="UNKNOWN")
            record = self._write(record, "ENTRY_CONFIRMED")
            return self._protect(record, plan, instrument, contracts, position)
        except (KucoinError, ExecutionBlocked, KeyError, ValueError):
            # Read failures after entry must preserve the last durable intent;
            # a stale local record must not overwrite a submitted stop/close.
            latest = self.status()
            return self._halt(latest, "EXECUTION_RECONCILIATION_FAILED", status="UNKNOWN")

    def reconcile(
        self,
        plan: TradePlan | None = None,
        instrument: Instrument | None = None,
        *,
        allow_safety_writes: bool = False,
    ) -> dict:
        record = self.status()
        if "plan" not in record or record["status"] in {"STAGED", "ARMED"}:
            return record
        actual_plan = plan_from_dict(record["plan"])
        if plan is not None and fingerprint(plan) != record["plan_hash"]:
            raise ExecutionBlocked("Reconciliation plan differs from durable intent")
        plan = actual_plan
        if instrument is None:
            instrument = Instrument(**record["instrument"])
        if instrument.symbol != plan.symbol or instrument.multiplier != plan.multiplier:
            raise ExecutionBlocked("Reconciliation instrument mismatch")
        if allow_safety_writes and not self.client.allow_mutations:
            raise ExecutionBlocked("Safety cleanup requested with a read-only exchange client")
        if "entry" not in record["intents"]:
            return self._halt(record, "ENTRY_NOT_SENT_SIGNAL_REMAINS_CONSUMED")
        try:
            record, entry = self._lookup(record, "entry")
            if entry is None:
                return self._halt(record, "ORIGINAL_ENTRY_NOT_FOUND_NO_RESUBMISSION", status="UNKNOWN")
            if not _terminal(entry):
                if allow_safety_writes:
                    record, _ = self._cancel(record, "entry", plan)
                    record, entry = self._lookup(record, "entry")
                if not _terminal(entry):
                    return self._halt(record, "ENTRY_NOT_TERMINAL", status="UNKNOWN")
            filled = _filled(entry)
            if filled > plan.contracts:
                return self._halt(record, "UNEXPLAINED_ENTRY_SIZE")
            record["filled_contracts"] = filled
            record, contracts, position = self._owned_position(record, plan)
            if contracts == 0:
                pending = False
                for role in ("stop", "target", "emergency"):
                    if role not in record["intents"]:
                        continue
                    observed = record["intents"][role].get("observed")
                    if not _terminal(observed):
                        if allow_safety_writes and observed is not None and role != "emergency":
                            record, _ = self._cancel(record, role, plan)
                            record, observed = self._lookup(record, role)
                        if not _terminal(observed):
                            pending = True
                record["permit"] = None
                return self._write(record, "FLAT_PENDING_CLEANUP" if pending else "FLAT")
            stop = record["intents"].get("stop", {}).get("observed")
            target = record["intents"].get("target", {}).get("observed")
            if self._valid_stop(stop, plan, contracts):
                status = (
                    "PROTECTED"
                    if self._valid_stop(target, plan, contracts, target=True)
                    else "PROTECTED_STOP_ONLY"
                )
                return self._write(record, status)
            if allow_safety_writes:
                if "stop" not in record["intents"]:
                    return self._protect(record, plan, instrument, contracts, position)
                # An original stop that cannot be proved active is never blindly
                # recreated under a new ID. Flatten only known, attributable size.
                return self._emergency_close(record, plan, instrument)
            return self._halt(record, "POSITION_WITHOUT_VERIFIED_NATIVE_STOP", status="UNKNOWN")
        except (KucoinError, ExecutionBlocked, KeyError, ValueError):
            return self._halt(self.status(), "RECONCILIATION_FAILED_NO_NEW_ENTRY", status="UNKNOWN")

    def close_position(
        self, reason: str, plan: TradePlan | None = None, instrument: Instrument | None = None
    ) -> dict:
        """Close only this journal's attributable position, with one durable ID.

        Intended for a commissioned runner's time exit or a user's explicit close.
        Cancels only owned sibling exits after the position is confirmed flat.
        """
        if not reason.strip() or not self.client.allow_mutations:
            raise ExecutionBlocked("An explicit close reason and mutation-enabled client are required")
        record = self.status()
        if "entry" not in record.get("intents", {}):
            raise ExecutionBlocked("This journal has no submitted position to close")
        actual_plan = plan_from_dict(record["plan"])
        if plan is not None and fingerprint(plan) != record["plan_hash"]:
            raise ExecutionBlocked("Close plan differs from durable intent")
        plan = actual_plan
        instrument = instrument or Instrument(**record["instrument"])
        if instrument.symbol != plan.symbol or instrument.multiplier != plan.multiplier:
            raise ExecutionBlocked("Close instrument mismatch")
        record = self._write(record, "EXITING", detail=reason)
        try:
            result = self._emergency_close(record, plan, instrument)
            if result["status"] == "FLAT_PENDING_CLEANUP":
                return self.reconcile(plan, instrument, allow_safety_writes=True)
            return result
        except (KucoinError, ExecutionBlocked, KeyError, ValueError):
            return self._halt(self.status(), "REQUESTED_CLOSE_NOT_RECONCILED", status="UNKNOWN")
