"""One managed local worker; account management always precedes entry scans."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from pathlib import Path
import threading
import time
from typing import Any, Callable

from kucoin_bot.config import Settings
from kucoin_bot.domain import RiskSnapshot, dec, now_ms, primitive
from kucoin_bot.risk import make_plan


def error_text(exc: Exception) -> str:
    # Provider exceptions must already redact auth; don't echo HTTP objects.
    return f"{type(exc).__name__}: {str(exc)[:400]}"


class VenueClock:
    """Refresh venue time only during public work; status reads use its cache.

    Binding an explicitly implemented method avoids probing dynamic test/client
    attributes. Construction and ``now`` never perform a network request.
    """

    def __init__(self, client, local_clock: Callable[[], int] | None = None):
        method = getattr(type(client), "exchange_now_ms", None)
        self._exchange_now = method.__get__(client, type(client)) if callable(method) else None
        self._local_clock = local_clock or (lambda: now_ms())
        self._offset_ms = 0
        self._refreshed_ms: int | None = None

    def now(self) -> int:
        return self._local_clock() + self._offset_ms

    def refresh(self) -> int:
        if self._exchange_now is None:
            return self.now()
        venue_ms = self._exchange_now()
        if isinstance(venue_ms, bool) or not isinstance(venue_ms, int) or venue_ms <= 0:
            raise ValueError("Exchange clock returned an invalid timestamp")
        self._offset_ms = venue_ms - self._local_clock()
        self._refreshed_ms = venue_ms
        return self.now()

    def status(self) -> dict:
        return {
            "source": "VENUE_CORRECTED" if self._refreshed_ms is not None else "HOST_UNSYNCHRONIZED",
            "offset_ms": self._offset_ms,
            "refreshed_ms": self._refreshed_ms,
        }


class Scanner:
    def __init__(self, client, settings: Settings, *, clock: Callable[[], int] | None = None):
        self.client, self.settings = client, settings
        self.clock = clock or VenueClock(client).refresh
        self.instruments = {}

    def universe(self) -> tuple[list[str], list[dict]]:
        self.instruments = self.client.contracts()
        rejected = []
        if self.settings.auto_universe:
            eligible = sorted(
                (
                    m
                    for m in self.instruments.values()
                    if m.turnover_24h >= dec(self.settings.risk.min_turnover_usdt)
                ),
                key=lambda m: (-m.turnover_24h, m.symbol),
            )
            symbols = [m.symbol for m in eligible[: self.settings.max_markets]]
        else:
            symbols = list(self.settings.symbols)
        accepted = []
        for symbol in symbols:
            m = self.instruments.get(symbol)
            reason = (
                "Contract is unavailable or outside supported futures scope"
                if m is None
                else "24-hour turnover is below the configured minimum"
                if m.turnover_24h < dec(self.settings.risk.min_turnover_usdt)
                else None
            )
            if reason:
                rejected.append({"symbol": symbol, "status": "BLOCKED", "reasons": [reason]})
            else:
                accepted.append(symbol)
        return accepted, rejected

    def analyze(self, symbol: str, snapshot: RiskSnapshot, at_ms: int | None = None) -> dict:
        from kucoin_bot.signals import evaluate_signal

        at = self.clock() if at_ms is None else at_ms
        instrument = self.instruments[symbol]
        s = self.settings.strategy
        timeframes = (s.entry_minutes, *s.context_minutes)
        datasets = {}
        history = {}

        def download(minutes: int, end: int) -> None:
            duration = minutes * 60000
            start = end - s.history_bars * duration
            rows = self.client.candles(symbol, minutes, start, end)
            datasets[minutes] = rows
            # Download observations explain failures; only evaluate_signal
            # determines continuity, freshness and strategy eligibility.
            history[minutes] = {
                "minutes": minutes,
                "required_bars": s.history_bars,
                "received_bars": len(rows),
                "requested_from_ms": start,
                "requested_to_ms": end,
                "first_open_ms": rows[0].timestamp if rows else None,
                "last_open_ms": rows[-1].timestamp if rows else None,
            }

        for minutes in timeframes:
            duration = minutes * 60000
            download(minutes, at // duration * duration)
        # A real scan can spend seconds retrieving its data. Explicit as-of
        # callers retain their deterministic time; workflow calls refresh it.
        signal_at = self.clock() if at_ms is None else at_ms
        if at_ms is None:
            refetched = False
            for minutes in timeframes:
                duration = minutes * 60000
                end = signal_at // duration * duration
                if end > history[minutes]["requested_to_ms"]:
                    download(minutes, end)
                    refetched = True
            if refetched:
                # One catch-up pass only. A second boundary crossing remains
                # stale and must fail the unchanged signal validation below.
                signal_at = self.clock()
        signal = evaluate_signal(instrument, datasets, self.settings, signal_at)
        result = {
            "symbol": symbol,
            "signal": primitive(signal),
            "status": signal.status,
            "reasons": list(signal.reasons),
            "plan": None,
            "instrument": primitive(instrument),
            "history": [history[minutes] for minutes in timeframes],
            "observed_ms": signal_at,
            "expires_ms": signal.expires_ms,
        }
        if signal.status == "READY":
            quote = self.client.quote(symbol)
            plan_at = self.clock() if at_ms is None else at_ms
            try:
                plan = make_plan(signal, instrument, quote, snapshot, self.settings, plan_at)
                result.update(
                    plan=primitive(plan),
                    quote=primitive(quote),
                    status="READY",
                    expires_ms=min(
                        plan.expires_ms,
                        quote.timestamp + int(self.settings.risk.max_quote_age_seconds * 1000),
                    ),
                )
            except ValueError as exc:
                result.update(status="BLOCKED", reasons=[*signal.reasons, str(exc)], quote=primitive(quote))
        return result


class Runtime:
    """Serial account commands in an owned worker, independent of HTTP requests.

    Pausing stops new admissions; it does not abandon open paper positions.
    This worker has no authenticated exchange client or real-order capability.
    """

    def __init__(self, settings: Settings, client_factory=None):
        self.settings = settings.validate()
        self.data_dir = Path(settings.data_dir)
        self.journal_path = self.data_dir / "accounts.sqlite3"
        self.client_factory = client_factory
        self._thread = None
        self._shutdown = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.RLock()
        self._commands = deque()
        self._research_reserved = False
        self._processing_commands = False
        self._clock: Callable[[], int] = lambda: now_ms()
        self._venue_clock: VenueClock | None = None
        self._snapshot: dict[str, Any] = {
            "worker_online": False,
            "admissions_enabled": False,
            "mode": "PAPER",
            "status": "STARTING",
            "last_scan": None,
            "error": None,
            "config": primitive(settings),
            "config_hash": settings.config_hash,
            "version": "3.0.0",
            "live_enabled": False,
        }

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._shutdown.clear()
        self._thread = threading.Thread(target=self._run, name="kucoin-paper-worker", daemon=True)
        self._thread.start()

    def stop(self):
        self._shutdown.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=15)

    def command(self, action: str, reason: str = ""):
        if action not in {"scan", "start", "pause", "halt", "resume", "acknowledge_gap", "backup"}:
            raise ValueError("Unsupported worker command")
        if action in {"resume", "acknowledge_gap"} and len(reason.strip()) < 8:
            raise ValueError("A meaningful recovery reason is required")
        with self._lock:
            if not self._snapshot["worker_online"]:
                raise RuntimeError(self._snapshot.get("error") or "Worker is not online")
            if action in {"start", "scan"} and self._research_reserved:
                raise RuntimeError("Historical research or configuration maintenance is in progress")
            if len(self._commands) >= 10:
                raise RuntimeError("Worker command queue is full")
            if action == "scan" and (
                self._snapshot.get("scanning") or any(c[0] == "scan" for c in self._commands)
            ):
                raise RuntimeError("A market scan is already queued or running")
            self._commands.append((action, reason.strip()))
        self._wake.set()
        return {"accepted": True, "action": action}

    def reserve_research(self):
        """Serialize long research/config jobs against queued and active trading work."""
        with self._lock:
            state = self._snapshot
            account = state.get("account", {})
            if self._research_reserved or self._processing_commands or not state.get("worker_online"):
                raise RuntimeError("Worker is unavailable or an operation is already in progress")
            if (
                state.get("admissions_enabled")
                or state.get("scanning")
                or state.get("scan_queued")
                or account.get("positions")
                or account.get("pending")
                or any(c[0] in {"start", "scan"} for c in self._commands)
            ):
                raise RuntimeError(
                    "Research/configuration requires a paused, flat account with no queued or active scan"
                )
            self._research_reserved = True

    def release_research(self):
        with self._lock:
            self._research_reserved = False

    def status(self) -> dict:
        with self._lock:
            result = primitive(self._snapshot)
        result["server_ms"] = self._clock()
        if self._venue_clock is not None:
            result["clock"] = self._venue_clock.status()
        return result

    def _update(self, **values):
        with self._lock:
            self._snapshot.update(primitive(values))

    def _run(self):
        from kucoin_bot.kucoin import KucoinClient
        from kucoin_bot.paper import PaperBroker
        from kucoin_bot.storage import Journal

        client = None
        try:
            with Journal(
                self.journal_path, account="paper", initial_equity=self.settings.initial_equity
            ) as journal:
                stored_hash = journal.get("config_hash")
                if (
                    stored_hash
                    and stored_hash != self.settings.config_hash
                    and (journal.positions() or journal.pending())
                ):
                    raise ValueError(
                        "Configuration changed with existing exposure; restore the recorded config before management"
                    )
                journal.set("config_hash", self.settings.config_hash)
                journal.set("config", primitive(self.settings))
                client = self.client_factory() if self.client_factory else KucoinClient()
                venue_clock = VenueClock(client)
                self._venue_clock, self._clock = venue_clock, venue_clock.now
                broker = PaperBroker(journal, self.settings, clock=venue_clock.now)
                scanner = Scanner(client, self.settings, clock=venue_clock.refresh)
                enabled = False  # Every restart starts in management-only mode.
                scan_requested = False
                next_manage = next_scan = 0.0
                last_quotes = {}
                self._update(
                    worker_online=True,
                    status="IDLE",
                    admissions_enabled=False,
                    account=broker.status(),
                    error=None,
                )

                def manage():
                    nonlocal last_quotes, next_manage, enabled
                    symbols = {p["symbol"] for p in journal.positions()}
                    for p in broker.pending():
                        symbols.add(p.get("symbol", p.get("plan", {}).get("symbol")))
                    quotes, failures = {}, []
                    symbols = sorted(s for s in symbols if s)
                    if symbols:
                        try:
                            venue_clock.refresh()
                            for symbol in symbols:
                                try:
                                    quotes[symbol] = client.quote(symbol)
                                except Exception as exc:
                                    failures.append(f"{symbol}: {error_text(exc)}")
                            venue_clock.refresh()
                        except Exception as exc:
                            quotes.clear()
                            failures.append(f"Exchange clock: {error_text(exc)}")
                            if not journal.account_state()["halted"]:
                                journal.halt(
                                    "Exchange clock could not be verified for open/pending exposure",
                                    venue_clock.now(),
                                )
                    broker.manage(quotes, venue_clock.now())
                    last_quotes = quotes
                    broker.snapshot(quotes, venue_clock.now())
                    if journal.account_state().get("halted"):
                        enabled = False
                        broker.cancel_pending("Account halt prevents new admissions", venue_clock.now())
                    next_manage = time.monotonic() + self.settings.poll_seconds
                    if failures:
                        journal.event("market_data_failure", {"errors": failures}, venue_clock.now())
                    self._update(
                        account=broker.status(),
                        heartbeat_ms=venue_clock.now(),
                        management_errors=failures,
                        admissions_enabled=enabled,
                    )

                while not self._shutdown.is_set():
                    commands = []
                    with self._lock:
                        while self._commands:
                            commands.append(self._commands.popleft())
                        self._processing_commands = bool(commands)
                    for action, reason in commands:
                        try:
                            if action == "start":
                                if broker.snapshot(last_quotes, venue_clock.now()).halted:
                                    raise ValueError(
                                        "Account is halted; review and explicitly resolve the halt first"
                                    )
                                enabled = scan_requested = True
                            elif action == "pause":
                                enabled = False
                                # Cancel unfilled simulated entries; existing positions stay managed.
                                if hasattr(broker, "cancel_pending"):
                                    broker.cancel_pending("Operator paused new entries", venue_clock.now())
                            elif action == "halt":
                                enabled = False
                                journal.halt(reason or "Operator emergency halt", venue_clock.now())
                                if hasattr(broker, "cancel_pending"):
                                    broker.cancel_pending("Emergency halt", venue_clock.now())
                            elif action == "resume":
                                broker.resume(reason, last_quotes, venue_clock.now())
                            elif action == "acknowledge_gap":
                                broker.acknowledge_gap(reason, venue_clock.now())
                            elif action == "scan":
                                scan_requested = True
                            elif action == "backup":
                                dest = self.data_dir / "backups" / f"accounts-{venue_clock.now()}.sqlite3"
                                dest.parent.mkdir(parents=True, exist_ok=True)
                                receipt = journal.backup(dest)
                                self._update(backup=receipt)
                            journal.event(
                                "operator_command", {"action": action, "reason": reason}, venue_clock.now()
                            )
                            self._update(error=None)
                        except Exception as exc:
                            self._update(error=error_text(exc))
                    with self._lock:
                        self._snapshot.update(admissions_enabled=enabled, scan_queued=scan_requested)
                        self._processing_commands = False
                    if time.monotonic() >= next_manage:
                        manage()
                    if scan_requested or enabled and time.monotonic() >= next_scan:
                        scan_requested = False
                        started = venue_clock.now()
                        results = []
                        self._update(
                            status="SCANNING", scanning=True, scan_queued=False, scan_started_ms=started
                        )
                        try:
                            started = venue_clock.refresh()
                            self._update(scan_started_ms=started)
                            symbols, rejected = scanner.universe()
                            results.extend(rejected)
                            for i, symbol in enumerate(symbols):
                                if self._shutdown.is_set():
                                    break
                                if time.monotonic() >= next_manage:
                                    manage()
                                # Pause/halt takes effect before the next order admission,
                                # even while a lengthy scan is still in progress.
                                try:
                                    result = scanner.analyze(
                                        symbol, broker.snapshot(last_quotes, venue_clock.now())
                                    )
                                    if result.get("plan"):
                                        # Synchronization stays outside the command lock;
                                        # pause/halt can still arrive during network reads.
                                        venue_clock.refresh()
                                    with self._lock:
                                        stop_admissions = self._shutdown.is_set() or any(
                                            c[0] in {"pause", "halt"} for c in self._commands
                                        )
                                        if enabled and not stop_admissions and result.get("plan"):
                                            from kucoin_bot.domain import plan_from_dict

                                            try:
                                                receipt = broker.submit(
                                                    plan_from_dict(result["plan"]), venue_clock.now()
                                                )
                                                result["admitted"] = receipt.get("accepted", False)
                                                if not result["admitted"]:
                                                    result["admission_reason"] = receipt.get(
                                                        "reason", "Signal already consumed"
                                                    )
                                            except ValueError as exc:
                                                result.update(admitted=False, admission_reason=str(exc))
                                    results.append(result)
                                except Exception as exc:
                                    results.append(
                                        {"symbol": symbol, "status": "ERROR", "reasons": [error_text(exc)]}
                                    )
                                self._update(
                                    scan_progress={"completed": i + 1, "total": len(symbols)},
                                    last_scan={"started_ms": started, "complete": False, "results": results},
                                )
                            payload = {
                                "started_ms": started,
                                "finished_ms": venue_clock.now(),
                                "complete": True,
                                "results": results,
                                "config_hash": self.settings.config_hash,
                            }
                            journal.record_scan(payload, venue_clock.now())
                            self._update(last_scan=payload, error=None)
                        except Exception as exc:
                            self._update(error=error_text(exc))
                            journal.event("scan_failure", {"error": error_text(exc)}, venue_clock.now())
                        next_scan = time.monotonic() + self.settings.scan_interval_seconds
                        self._update(scanning=False)
                        manage()
                    self._update(
                        status="PAPER_RUNNING"
                        if enabled
                        else "MANAGEMENT_ONLY"
                        if journal.positions()
                        else "IDLE",
                        admissions_enabled=enabled,
                        heartbeat_ms=venue_clock.now(),
                        account=broker.status(),
                    )
                    self._wake.wait(timeout=1)
                    self._wake.clear()
                journal.event(
                    "worker_stopped",
                    {
                        "open_positions": len(journal.positions()),
                        "note": "Exchange orders are not managed by this paper worker",
                    },
                    venue_clock.now(),
                )
        except Exception as exc:
            self._update(error=error_text(exc), status="FAILED", admissions_enabled=False)
        finally:
            if client is not None and hasattr(client, "close"):
                client.close()
            self._update(worker_online=False, admissions_enabled=False)


def parse_date(value: str) -> int:
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return int(stamp.timestamp() * 1000)
