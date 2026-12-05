"""Explicitly commissioned, serial live runner for one attributable position.

The CLI owns the authenticated client and journal lease. A running session may
admit one reviewed plan at a time; a restart never clears a durable halt. Native
exit orders remain at the venue after the runner stops.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from decimal import Decimal
import threading
from typing import Callable

from kucoin_bot.config import Settings
from kucoin_bot.domain import RiskSnapshot, dec, plan_from_dict, primitive
from kucoin_bot.execution import ARM_ACKNOWLEDGEMENT, ExecutionBlocked, ExecutionCoordinator
from kucoin_bot.kucoin import KucoinError
from kucoin_bot.service import Scanner, VenueClock
from kucoin_bot.storage import Journal, PersistenceError


_FINAL = {"DISARMED", "STAGED", "FLAT", "NO_FILL", "REJECTED"}
_EXPOSURE = {"PROTECTED", "PROTECTED_STOP_ONLY", "ENTRY_CONFIRMED", "PROTECTING", "EXITING"}


class LiveRunner:
    """Run one dedicated live account without changing its modes or leverage.

    ``watch_only=True`` never admits an entry. Such a watch is also remotely
    read-only unless ``safety_writes=True`` was explicitly supplied with the
    acknowledgement and a mutation-enabled client. Normal run sessions always
    allow the coordinator's narrowly scoped protection/cleanup writes.
    """

    def __init__(
        self,
        client,
        journal: Journal,
        settings: Settings,
        *,
        acknowledgement: str = "",
        emit: Callable[[dict], None] | None = None,
        clock: Callable[[], int] | None = None,
        sleeper: Callable[[float], None] | None = None,
        scanner=None,
        coordinator=None,
        safety_writes: bool = False,
    ):
        if journal.account != "live" or journal.read_only or not journal.status()["writer_owned"]:
            raise ExecutionBlocked(
                "A live runner requires the dedicated live account's exclusive journal lease"
            )
        self.client, self.journal, self.settings = client, journal, settings.validate()
        self.acknowledgement, self.emit = acknowledgement, emit
        venue_clock = VenueClock(client)
        self.clock = clock or venue_clock.now
        self._refresh_clock = clock or venue_clock.refresh
        self.sleeper, self.safety_writes = sleeper, safety_writes
        self.scanner = scanner or Scanner(client, settings, clock=self._refresh_clock)
        self.coordinator = coordinator or ExecutionCoordinator(client, journal, settings, clock=self.clock)
        self._stopping = threading.Event()
        self._started = False
        self._symbols: deque[str] = deque()
        self._next_scan_ms = 0
        self._last_result: dict = {"status": "NOT_STARTED", "admissions_enabled": False}

    def request_stop(self) -> None:
        self._stopping.set()

    def recover(self, reason: str) -> dict:
        """Explicitly clear a resolved local halt; perform no venue mutations.

        Recovery finishes with admissions disabled. Starting another live session
        still requires a new explicit run command and its acknowledgement.
        """
        if len(reason.strip()) < 8:
            raise ExecutionBlocked("Record a meaningful recovery review reason")
        if getattr(self.client, "credentials", None) is None:
            raise ExecutionBlocked("Recovery requires authenticated read-only account inspection")
        self.request_stop()
        self._refresh_clock()
        record = self.coordinator.status()
        if record["status"] in {"STAGED", "ARMED"}:
            self.coordinator.disarm()
        record = self.coordinator.reconcile(allow_safety_writes=False)
        if record["status"] not in _FINAL:
            raise ExecutionBlocked(
                "Recovery requires confirmed flat execution and completed owned-order cleanup"
            )
        if record.get("plan") and record["plan"]["config_hash"] != self.settings.config_hash:
            raise ExecutionBlocked("Restore the durable plan's configuration before recovery")
        report = self.client.preflight(self.settings.symbols)
        if (
            not report["ready"]
            or any(dec(p["currentQty"]) != 0 for p in report.get("positions", []))
            or report.get("open_orders")
            or report.get("stop_orders")
        ):
            raise ExecutionBlocked("Recovery requires a compatible flat account with no open or stop orders")
        snapshot = self._checkpoint(report["account"], self._refresh_clock())
        r = self.settings.risk
        if (
            snapshot.equity <= 0
            or snapshot.daily_start_equity <= 0
            or snapshot.peak_equity <= 0
            or snapshot.equity <= snapshot.daily_start_equity * (1 - dec(r.daily_loss_limit))
            or snapshot.equity <= snapshot.peak_equity * (1 - dec(r.max_drawdown))
        ):
            raise ExecutionBlocked("Recovery cannot override the current daily-loss or drawdown limit")
        self.journal.resume(reason.strip(), self.clock())
        return self._result(
            "RECOVERED",
            record,
            True,
            recovery="Halt reviewed; another explicitly acknowledged live run is required for new entries",
        )

    def _mode(self, watch_only: bool) -> bool:
        if getattr(self.client, "credentials", None) is None:
            raise ExecutionBlocked("Live account monitoring requires explicitly supplied KuCoin credentials")
        writes = not watch_only or self.safety_writes
        if writes and (self.acknowledgement != ARM_ACKNOWLEDGEMENT or not self.client.allow_mutations):
            raise ExecutionBlocked(
                "Live/safety writes require the exact acknowledgement and a mutation-enabled client"
            )
        return writes

    def _start(self, watch_only: bool):
        if self._started:
            return
        # A previous process's unused permit cannot authorize this session.
        if self.coordinator.status()["status"] in {"STAGED", "ARMED"}:
            self.coordinator.disarm()
        record = self.coordinator.status()
        if (
            record["status"] not in _FINAL
            and "entry" in record.get("intents", {})
            and record.get("plan", {}).get("config_hash") != self.settings.config_hash
        ):
            self._halt_once(
                "Active live plan uses a different configuration; reconcile its original policy before new entries",
                self.clock(),
            )
            self.journal.event(
                "live_policy_mismatch",
                {
                    "plan_id": record["plan"]["plan_id"],
                    "recorded_config_hash": record["plan"]["config_hash"],
                    "current_config_hash": self.settings.config_hash,
                },
                self.clock(),
            )
        self.journal.event(
            "live_session_started",
            {
                "watch_only": watch_only,
                "safety_writes": self._mode(watch_only),
                "config_hash": self.settings.config_hash,
            },
            self.clock(),
        )
        self._started = True

    def _halt_once(self, reason: str, at_ms: int):
        state = self.journal.account_state()
        if not state["halted"]:
            self.journal.halt(reason, at_ms)

    def _checkpoint(self, account: dict, at_ms: int) -> RiskSnapshot:
        equity = dec(account["accountEquity"])
        available = dec(account.get("availableMargin", account.get("availableBalance")))
        margin = dec(account.get("positionMargin", 0)) + dec(account.get("orderMargin", 0))
        if margin < 0:
            raise ValueError("Venue reported negative reserved margin")
        previous = self.journal.get("execution:risk_checkpoint", {})
        if at_ms < previous.get("observed_ms", 0):
            raise ValueError("Live account observation moved backwards in time")
        date = datetime.fromtimestamp(at_ms / 1000, timezone.utc).date().isoformat()
        daily = dec(previous.get("daily_start_equity", equity)) if previous.get("date") == date else equity
        peak = max(equity, dec(previous.get("peak_equity", equity)))
        checkpoint = {
            "date": date,
            "daily_start_equity": str(daily),
            "peak_equity": str(peak),
            "equity": str(equity),
            "available_margin": str(available),
            "observed_ms": at_ms,
        }
        # Peak and daily baseline survive a flat account, restart and a new plan.
        self.journal.set("execution:risk_checkpoint", checkpoint, at_ms)
        self.journal.set(
            "live_runner:account",
            {
                "accountEquity": str(equity),
                "availableBalance": str(available),
                "reservedMargin": str(margin),
                "observed_ms": at_ms,
            },
            at_ms,
        )
        r = self.settings.risk
        if equity <= 0 or daily <= 0 or equity <= daily * (1 - dec(r.daily_loss_limit)):
            self._halt_once("Live daily equity loss limit reached", at_ms)
        elif peak > 0 and equity <= peak * (1 - dec(r.max_drawdown)):
            self._halt_once("Live peak equity drawdown limit reached", at_ms)
        return RiskSnapshot(
            equity=equity,
            available_margin=max(Decimal(0), available),
            margin_used=margin,
            daily_start_equity=daily,
            peak_equity=peak,
            halted=bool(self.journal.account_state()["halted"]),
        )

    def _reconcile(self, allow_safety_writes: bool) -> dict:
        record = self.coordinator.status()
        if record["status"] not in _FINAL:
            record = self.coordinator.reconcile(allow_safety_writes=allow_safety_writes)
        return record

    def _time_exit(self, record: dict, allow_safety_writes: bool, at_ms: int) -> tuple[dict, bool]:
        if record["status"] not in _EXPOSURE or not record.get("filled_contracts"):
            return record, False
        plan_id = record["plan"]["plan_id"]
        deadline = self.journal.get("live_runner:hold")
        # This runner never fabricates a fill time for an older manual lifecycle.
        if not deadline or deadline["plan_id"] != plan_id or at_ms < deadline["exit_after_ms"]:
            return record, False
        if allow_safety_writes and "emergency" not in record.get("intents", {}):
            record = self.coordinator.close_position("Maximum holding time reached")
            record = self._reconcile(allow_safety_writes)
        return record, True

    def _result(self, status: str, record: dict, watch_only: bool, **extra) -> dict:
        account_halt = self.journal.account_state()
        result = {
            "status": status,
            "observed_ms": self.clock(),
            "execution": record,
            "watch_only": watch_only,
            "admissions_enabled": not watch_only
            and not self._stopping.is_set()
            and not account_halt["halted"]
            and record["status"] in _FINAL,
            "halted": bool(account_halt["halted"]),
            "halt_reason": account_halt["halt_reason"],
            "risk_checkpoint": self.journal.get("execution:risk_checkpoint"),
            **extra,
        }
        self._last_result = primitive(result)
        self.journal.set("live_runner:status", self._last_result, self.clock())
        return self._last_result

    def step(self, watch_only: bool = False) -> dict:
        writes = self._mode(watch_only)
        if self._stopping.is_set():
            return self._result("STOPPING", self.coordinator.status(), watch_only)
        try:
            self._refresh_clock()
            self._start(watch_only)
            # Protective management precedes every account read and candidate scan.
            record = self._reconcile(writes)
            record, time_exit_due = self._time_exit(record, writes, self.clock())
            account = self.client.account()
            observed = self._refresh_clock()
            snapshot = self._checkpoint(account, observed)
            remote_positions = [p for p in self.client.positions() if dec(p["currentQty"]) != 0]
            expected_symbol = record.get("plan", {}).get("symbol")
            if remote_positions and (
                record["status"] in _FINAL
                or len(remote_positions) != 1
                or remote_positions[0].get("symbol") != expected_symbol
            ):
                self._halt_once("Unattributed live positions on the dedicated account", observed)
            if record["status"] in {"UNKNOWN", "HALTED"}:
                self._halt_once("Unresolved live execution prevents new entries", observed)
            if (
                watch_only
                or self.journal.account_state()["halted"]
                or record["status"] not in _FINAL
                or remote_positions
            ):
                return self._result(
                    "WATCHING" if watch_only else "MANAGING",
                    record,
                    watch_only,
                    time_exit_due=time_exit_due,
                    remote_positions=remote_positions,
                )
            # A single live position is a hard constraint, regardless of the
            # larger paper/research portfolio setting.
            if not self._symbols:
                if self.clock() < self._next_scan_ms:
                    return self._result("WAITING", record, watch_only)
                symbols, rejected = self.scanner.universe()
                self._symbols.extend(symbols)
                self._next_scan_ms = self.clock() + int(self.settings.scan_interval_seconds * 1000)
                self.journal.set(
                    "live_runner:universe", {"symbols": symbols, "rejected": rejected}, self.clock()
                )
            if not self._symbols:
                return self._result("NO_ELIGIBLE_MARKETS", record, watch_only)
            symbol = self._symbols.popleft()
            preflight = self.client.preflight((symbol,))
            if not preflight["ready"]:
                if preflight.get("positions") or preflight.get("open_orders") or preflight.get("stop_orders"):
                    self._halt_once(
                        "Unexpected live account exposure/orders during flat preflight", self.clock()
                    )
                return self._result(
                    "BLOCKED", record, watch_only, reasons=preflight["reasons"], symbol=symbol
                )
            snapshot = self._checkpoint(preflight["account"], self._refresh_clock())
            if snapshot.halted:
                return self._result("HALTED", record, watch_only)
            candidate = self.scanner.analyze(symbol, snapshot)
            self.journal.record_scan({"source": "live_runner", "results": [candidate]}, self.clock())
            if self._stopping.is_set() or not candidate.get("plan"):
                return self._result("SCANNED", record, watch_only, candidate=candidate)
            plan = plan_from_dict(candidate["plan"])
            if self.journal.get("execution:signal:" + plan.signal_id):
                return self._result("SIGNAL_CONSUMED", record, watch_only, symbol=symbol)
            instrument = self.scanner.instruments[plan.symbol]
            hold = self.settings.strategy.max_hold_bars * self.settings.strategy.entry_minutes * 60000
            self.journal.set(
                "live_runner:hold",
                {
                    "plan_id": plan.plan_id,
                    "basis": "plan creation (conservative; not an exchange fill timestamp)",
                    "exit_after_ms": plan.created_ms + hold,
                    "config_hash": self.settings.config_hash,
                },
                self.clock(),
            )
            self.coordinator.stage(plan, instrument)
            permit_expiry = min(plan.expires_ms, self.clock() + 60_000)
            self.coordinator.arm(plan.plan_id, permit_expiry, acknowledgement=self.acknowledgement)
            if self._stopping.is_set():
                self.coordinator.disarm()
                return self._result("STOPPING", self.coordinator.status(), watch_only)
            record = self.coordinator.execute(plan, instrument)
            # Resolve an acknowledgement timeout immediately where possible;
            # the original signal/intent remains consumed and the halt remains.
            record = self._reconcile(True)
            return self._result("EXECUTED", record, watch_only, symbol=symbol)
        except PersistenceError:
            # An ambiguous local commit cannot be repaired by more local writes.
            self._stopping.set()
            raise
        except ExecutionBlocked as exc:
            record = self.coordinator.status()
            if record["status"] in {"STAGED", "ARMED"}:
                record = self.coordinator.disarm()
            elif record["status"] not in _FINAL:
                self._halt_once("Live coordinator blocked an unresolved execution", self.clock())
            return self._result("BLOCKED", record, watch_only, error=str(exc)[:400])
        except Exception as exc:
            self._halt_once("Live observation/management failed; reconcile before new entries", self.clock())
            detail = str(exc)[:200] if isinstance(exc, (KucoinError, ValueError)) else type(exc).__name__
            return self._result("ERROR", self.coordinator.status(), watch_only, error=detail)

    def _finish(self, watch_only: bool) -> dict:
        self._stopping.set()
        record = self._last_result.get("execution", {"status": "UNKNOWN"})
        try:
            self._refresh_clock()
            record = self.coordinator.status()
            if record["status"] in {"STAGED", "ARMED"}:
                self.coordinator.disarm()
            record = self._reconcile(self._mode(watch_only))
            unresolved = record["status"] not in _FINAL | {"PROTECTED", "PROTECTED_STOP_ONLY"}
            return self._result(
                "STOPPED_REVIEW_REQUIRED" if unresolved else "STOPPED",
                record,
                watch_only,
                shutdown="Final protection/cleanup is unresolved; inspect the venue account"
                if unresolved
                else "Admissions stopped; owned native exit orders retained unless flat cleanup was confirmed",
            )
        except Exception as exc:
            return {
                "status": "STOPPED_REVIEW_REQUIRED",
                "admissions_enabled": False,
                "error": type(exc).__name__,
                "execution": record,
                "shutdown": "Final protection reconciliation was not confirmed; inspect the account",
            }

    def run(self, watch_only: bool = False, max_cycles: int | None = None) -> dict:
        self._mode(watch_only)
        if max_cycles is not None and (
            isinstance(max_cycles, bool) or not isinstance(max_cycles, int) or max_cycles < 1
        ):
            raise ValueError("max_cycles must be a positive integer")
        count = 0
        try:
            while not self._stopping.is_set():
                result = self.step(watch_only)
                if self.emit:
                    self.emit(result)
                count += 1
                if max_cycles is not None and count >= max_cycles:
                    break
                if self.sleeper:
                    self.sleeper(self.settings.poll_seconds)
                else:
                    self._stopping.wait(self.settings.poll_seconds)
        except KeyboardInterrupt:
            self.request_stop()
        finally:
            result = self._finish(watch_only)
            if self.emit:
                self.emit(result)
        return result
