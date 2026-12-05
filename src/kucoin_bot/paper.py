"""Persistent quote-driven futures simulation, explicitly separate from real fills.

Stops use observed mark prices and execute against the next observed BBO plus
adverse slippage. Paths between polls and liquidation are not reconstructed.
Monitoring gaps latch admissions and remain visible in each affected trade.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from typing import Callable

from kucoin_bot.config import Settings
from kucoin_bot.domain import (
    Direction,
    Quote,
    RiskSnapshot,
    TradePlan,
    dec,
    fingerprint,
    now_ms,
    plan_from_dict,
    primitive,
)
from kucoin_bot.storage import Journal, _encoded


class PaperBroker:
    def __init__(self, journal: Journal, settings: Settings, *, clock: Callable[[], int] | None = None):
        if not journal.account.startswith("paper"):
            raise ValueError("The paper broker requires a separate paper account")
        self.journal = journal
        self.settings = settings.validate()
        # Runtime supplies a cached venue clock; status/risk reads never fetch.
        self.clock = clock or (lambda: now_ms())
        policy = {
            "venue": settings.venue,
            "settlement": settings.settlement,
            "strategy": primitive(settings.strategy),
            "risk": primitive(settings.risk),
        }
        policy_hash = fingerprint(policy)
        saved = journal.get("paper_policy")
        if saved and saved["hash"] != policy_hash:
            raise ValueError(
                "This account belongs to a different strategy/risk policy; use a new paper account instead of reinterpreting old trades"
            )
        if not saved and not journal.read_only:
            journal.set("paper_policy", {"hash": policy_hash, "policy": policy})

    @property
    def _fee(self) -> Decimal:
        return dec(self.settings.risk.fee_rate)

    @property
    def _slip(self) -> Decimal:
        return dec(self.settings.risk.slippage_bps) / 10000

    def _account(self, conn):
        return dict(
            conn.execute("SELECT * FROM accounts WHERE account=?", (self.journal.account,)).fetchone()
        )

    def _positions(self, conn):
        return [
            json.loads(r[0])
            for r in conn.execute("SELECT payload FROM positions WHERE account=?", (self.journal.account,))
        ]

    def _pending(self, conn):
        return [
            json.loads(r[0])
            for r in conn.execute("SELECT payload FROM pending WHERE account=?", (self.journal.account,))
        ]

    def pending(self):
        return self.journal.pending()

    def cancel_pending(self, reason: str, at_ms: int | None = None) -> int:
        if not reason.strip():
            raise ValueError("A cancellation reason is required")
        at = at_ms if at_ms is not None else self.clock()
        with self.journal.transaction() as conn:
            pending = self._pending(conn)
            for item in pending:
                self._reject_pending(conn, item, reason, at)
            return len(pending)

    def _quote_valid(self, quote: Quote, at_ms: int) -> bool:
        return 0 <= at_ms - quote.timestamp <= self.settings.risk.max_quote_age_seconds * 1000

    def _snapshot(self, conn, quotes: dict[str, Quote], at_ms: int) -> RiskSnapshot:
        account = self._account(conn)
        equity, margin, risk, notional = dec(account["cash"]), Decimal(0), Decimal(0), Decimal(0)
        positions = self._positions(conn)
        pending = self._pending(conn)
        symbols = []
        stale = False
        for position in positions:
            symbol = position["symbol"]
            quote = quotes.get(symbol)
            valid = quote is not None and quote.symbol == symbol and self._quote_valid(quote, at_ms)
            mark = quote.mark if valid else dec(position["last_mark"])
            if (
                not valid
                and not 0
                <= at_ms - position["last_quote_ms"]
                <= self.settings.risk.max_quote_age_seconds * 1000
            ):
                stale = True
            qty = dec(position["contracts"]) * dec(position["multiplier"])
            direction = Direction(position["direction"])
            equity += direction.sign * (mark - dec(position["entry"])) * qty
            margin += dec(position["margin_usdt"])
            # Equity already contains accrued PnL and the paid entry fee. Open
            # risk therefore measures the loss from that marked equity to an
            # adverse stop fill, including its still-unpaid exit fee.
            stop_fill = dec(position["stop"]) * (1 - direction.sign * self._slip)
            fee = dec(position.get("fee_rate", self._fee))
            risk += max(Decimal(0), (direction.sign * (mark - stop_fill) + stop_fill * fee) * qty)
            notional += mark * qty
            symbols.append(symbol)
        for item in pending:
            plan = plan_from_dict(item["plan"])
            risk += plan.risk_usdt
            margin += plan.margin_usdt + plan.estimated_cost_usdt
            notional += plan.notional_usdt
            symbols.append(plan.symbol)
        return RiskSnapshot(
            equity=equity,
            available_margin=max(Decimal(0), equity - margin),
            open_risk=risk,
            gross_notional=notional,
            margin_used=margin,
            positions=len(positions) + len(pending),
            daily_start_equity=dec(account["daily_start_equity"]),
            peak_equity=dec(account["peak_equity"]),
            symbols=tuple(sorted(symbols)),
            halted=bool(account["halted"] or account["reconciliation_required"] or stale),
        )

    def snapshot(self, quotes: dict[str, Quote] | None = None, at_ms: int | None = None) -> RiskSnapshot:
        with self.journal._mutex:
            return self._snapshot(
                self.journal.connection, quotes or {}, at_ms if at_ms is not None else self.clock()
            )

    def _refresh_risk(self, conn, quotes, at_ms):
        account = self._account(conn)
        snap = self._snapshot(conn, quotes, at_ms)
        day = datetime.fromtimestamp(at_ms / 1000, timezone.utc).date().isoformat()
        daily_start = dec(account["daily_start_equity"])
        if day != account["day_utc"]:
            daily_start = snap.equity
        peak = max(dec(account["peak_equity"]), snap.equity)
        reason = ""
        if snap.equity <= 0:
            reason = "Paper equity depleted"
        elif daily_start > 0 and (daily_start - snap.equity) / daily_start >= dec(
            self.settings.risk.daily_loss_limit
        ):
            reason = "Daily equity loss limit reached"
        elif peak > 0 and (peak - snap.equity) / peak >= dec(self.settings.risk.max_drawdown):
            reason = "Peak equity drawdown limit reached"
        conn.execute(
            "UPDATE accounts SET daily_start_equity=?,peak_equity=?,day_utc=? WHERE account=?",
            (str(daily_start), str(peak), day, self.journal.account),
        )
        if reason and not account["halted"]:
            conn.execute(
                "UPDATE accounts SET halted=1,halt_reason=? WHERE account=?", (reason, self.journal.account)
            )
            self.journal._event(conn, "risk_halt", {"reason": reason, "equity": str(snap.equity)}, at_ms)

    def _admission(self, conn, plan, quotes, at_ms, pending_plan_id=None):
        if plan.margin_mode != "ISOLATED" or plan.position_side != "BOTH":
            raise ValueError("Paper execution supports isolated one-way futures only")
        if (
            plan.contracts <= 0
            or isinstance(plan.contracts, bool)
            or not isinstance(plan.contracts, int)
            or plan.multiplier <= 0
        ):
            raise ValueError("Invalid contract quantity")
        if any(
            dec(getattr(plan, key)) <= 0
            for key in (
                "entry",
                "stop",
                "target",
                "risk_usdt",
                "notional_usdt",
                "margin_usdt",
                "net_reward_risk",
            )
        ):
            raise ValueError("Trade plan prices and budgets must be positive")
        if dec(plan.estimated_cost_usdt) < 0:
            raise ValueError("Trade plan estimated costs cannot be negative")
        if not self._fee <= dec(plan.fee_rate) < Decimal("0.1"):
            raise ValueError("Plan fee assumption is below the configured floor or invalid")
        if plan.config_hash != self.settings.config_hash:
            raise ValueError("Plan configuration changed; regenerate the plan")
        if at_ms < plan.created_ms or at_ms >= plan.expires_ms:
            raise ValueError("Plan is future-dated or expired")
        self._refresh_risk(conn, quotes, at_ms)
        snap = self._snapshot(conn, quotes, at_ms)
        if pending_plan_id:
            snap = RiskSnapshot(
                **(
                    snap.__dict__
                    | {
                        "open_risk": snap.open_risk - plan.risk_usdt,
                        "margin_used": snap.margin_used - plan.margin_usdt - plan.estimated_cost_usdt,
                        "available_margin": snap.available_margin
                        + plan.margin_usdt
                        + plan.estimated_cost_usdt,
                        "gross_notional": snap.gross_notional - plan.notional_usdt,
                        "positions": snap.positions - 1,
                        "symbols": tuple(x for x in snap.symbols if x != plan.symbol),
                    }
                )
            )
        if snap.halted:
            raise ValueError("New entries are halted or existing quotes need reconciliation")
        if plan.symbol in snap.symbols:
            raise ValueError("No pyramiding: this contract already has a position or pending plan")
        risk = self.settings.risk
        if snap.positions >= risk.max_positions:
            raise ValueError("Maximum open positions/pending plans reached")
        if plan.leverage > risk.leverage or plan.leverage < 1:
            raise ValueError("Plan exceeds configured leverage")
        if plan.risk_usdt > snap.equity * dec(
            risk.risk_per_trade
        ) or snap.open_risk + plan.risk_usdt > snap.equity * dec(risk.max_open_risk):
            raise ValueError("Plan exceeds account stop-risk budget")
        if plan.notional_usdt + snap.gross_notional > snap.equity * dec(risk.max_gross_notional):
            raise ValueError("Plan exceeds gross exposure limit")
        reserve = plan.margin_usdt + plan.estimated_cost_usdt
        if reserve > snap.available_margin or snap.margin_used + reserve > snap.equity * dec(
            risk.max_margin_fraction
        ):
            raise ValueError("Insufficient margin reserve")

    def submit(self, plan: TradePlan, at_ms: int | None = None) -> dict:
        at = at_ms if at_ms is not None else self.clock()
        with self.journal.transaction() as conn:
            existing = conn.execute(
                "SELECT plan_id,status FROM seen_signals WHERE account=? AND signal_id=?",
                (self.journal.account, plan.signal_id),
            ).fetchone()
            if existing:
                return {
                    "accepted": False,
                    "reason": "Signal already attempted",
                    "plan_id": existing[0],
                    "status": existing[1],
                }
            self._admission(conn, plan, {}, at)
            pending = {
                "plan": primitive(plan),
                "submitted_ms": at,
                "status": "PENDING",
                "symbol": plan.symbol,
                "plan_id": plan.plan_id,
            }
            conn.execute(
                "INSERT INTO seen_signals VALUES(?,?,?,?,?)",
                (self.journal.account, plan.signal_id, plan.plan_id, "PENDING", at),
            )
            conn.execute(
                "INSERT INTO pending VALUES(?,?,?,?)",
                (self.journal.account, plan.symbol, plan.plan_id, _encoded(pending)),
            )
            self.journal._event(conn, "paper_submit", pending, at, f"submit:{plan.plan_id}")
            return {"accepted": True, **pending}

    def _reject_pending(self, conn, item, reason, at_ms):
        plan = plan_from_dict(item["plan"])
        conn.execute(
            "DELETE FROM pending WHERE account=? AND plan_id=?", (self.journal.account, plan.plan_id)
        )
        conn.execute(
            "UPDATE seen_signals SET status='CANCELLED' WHERE account=? AND signal_id=?",
            (self.journal.account, plan.signal_id),
        )
        self.journal._event(
            conn, "paper_cancel", {"plan_id": plan.plan_id, "reason": reason}, at_ms, f"cancel:{plan.plan_id}"
        )

    def _execute(self, conn, plan, quote, at_ms, pending=None):
        if quote.symbol != plan.symbol or not self._quote_valid(quote, at_ms):
            raise ValueError("A fresh quote for this contract is required")
        earliest = max(plan.created_ms, pending["submitted_ms"] if pending else plan.created_ms)
        if quote.timestamp <= earliest:
            raise ValueError("Entry requires a quote observed after the plan was submitted")
        if quote.spread_bps > dec(self.settings.risk.max_spread_bps):
            raise ValueError("Spread exceeds execution limit")
        self._admission(conn, plan, {quote.symbol: quote}, at_ms, plan.plan_id if pending else None)
        sign = plan.direction.sign
        raw = quote.ask if sign == 1 else quote.bid
        fill = raw * (1 + sign * self._slip)
        if sign * (fill - plan.stop) <= 0 or sign * (plan.target - fill) <= 0:
            raise ValueError("Entry is beyond structural invalidation or target")
        if sign * (quote.mark - plan.stop) <= 0:
            raise ValueError("Mark price already breached structural stop")
        qty = dec(plan.contracts) * plan.multiplier
        book_size = quote.ask_size if sign == 1 else quote.bid_size
        if book_size <= 0 or plan.contracts > int(
            dec(book_size) * dec(self.settings.risk.max_book_participation)
        ):
            raise ValueError("Insufficient observed top-of-book capacity")
        fee = dec(plan.fee_rate)
        entry_fee = fill * qty * fee
        stop_fill = plan.stop * (1 - sign * self._slip)
        exit_fee = stop_fill * qty * fee
        actual_risk = sign * (fill - stop_fill) * qty + entry_fee + exit_fee
        target_fill = plan.target * (1 - sign * self._slip)
        target_reward = sign * (target_fill - fill) * qty - entry_fee - target_fill * qty * fee
        if actual_risk > plan.risk_usdt or target_reward / actual_risk < dec(
            self.settings.risk.min_net_reward_risk
        ):
            raise ValueError("Executable fill no longer fits the frozen risk/reward plan")
        actual_notional = fill * qty
        margin = actual_notional / plan.leverage
        if (
            actual_notional > plan.notional_usdt
            or margin + entry_fee > plan.margin_usdt + plan.estimated_cost_usdt
        ):
            raise ValueError("Executable fill exceeds the frozen notional/margin budget")
        account = self._account(conn)
        if not pending:
            seen = conn.execute(
                "SELECT 1 FROM seen_signals WHERE account=? AND signal_id=?",
                (self.journal.account, plan.signal_id),
            ).fetchone()
            if seen:
                raise ValueError("Signal was already attempted")
            conn.execute(
                "INSERT INTO seen_signals VALUES(?,?,?,?,?)",
                (self.journal.account, plan.signal_id, plan.plan_id, "OPEN", at_ms),
            )
        else:
            conn.execute(
                "DELETE FROM pending WHERE account=? AND plan_id=?", (self.journal.account, plan.plan_id)
            )
            conn.execute(
                "UPDATE seen_signals SET status='OPEN' WHERE account=? AND signal_id=?",
                (self.journal.account, plan.signal_id),
            )
        position = {
            "symbol": plan.symbol,
            "plan_id": plan.plan_id,
            "signal_id": plan.signal_id,
            "direction": plan.direction.value,
            "contracts": plan.contracts,
            "multiplier": str(plan.multiplier),
            "entry": str(fill),
            "stop": str(plan.stop),
            "target": str(plan.target),
            "entry_fee": str(entry_fee),
            "fee_rate": str(fee),
            "funding_pnl": "0",
            "risk_usdt": str(actual_risk),
            "margin_usdt": str(margin),
            "leverage": plan.leverage,
            "entered_ms": quote.timestamp,
            "last_quote_ms": quote.timestamp,
            "last_mark": str(quote.mark),
            "setup": plan.setup,
            "monitoring_gap": False,
            "config_hash": plan.config_hash,
            "status": "OPEN",
        }
        conn.execute(
            "UPDATE accounts SET cash=? WHERE account=?",
            (str(dec(account["cash"]) - entry_fee), self.journal.account),
        )
        conn.execute(
            "INSERT INTO positions VALUES(?,?,?,?)",
            (self.journal.account, plan.symbol, plan.plan_id, _encoded(position)),
        )
        self.journal._event(conn, "paper_fill", position, at_ms, f"fill:{plan.plan_id}")
        return position

    def execute(self, plan: TradePlan, quote: Quote, at_ms: int | None = None) -> dict:
        at = at_ms if at_ms is not None else self.clock()
        with self.journal.transaction() as conn:
            return self._execute(conn, plan, quote, at)

    def _close(self, conn, position, quote, reason, at_ms):
        direction = Direction(position["direction"])
        raw = quote.bid if direction is Direction.LONG else quote.ask
        fill = raw * (1 - direction.sign * self._slip)
        qty = dec(position["contracts"]) * dec(position["multiplier"])
        pnl = direction.sign * (fill - dec(position["entry"])) * qty
        fee = fill * qty * dec(position.get("fee_rate", self._fee))
        account = self._account(conn)
        cash = dec(account["cash"]) + pnl - fee
        net_pnl = pnl - dec(position["entry_fee"]) - fee + dec(position["funding_pnl"])
        trade = position | {
            "status": "CLOSED",
            "trade_id": position["plan_id"],
            "exit": str(fill),
            "exit_fee": str(fee),
            "gross_pnl": str(pnl),
            "net_pnl": str(net_pnl),
            "r_multiple": str(net_pnl / dec(position["risk_usdt"])),
            "exit_reason": reason,
            "closed_ms": quote.timestamp,
            "recorded_ms": at_ms,
            "funding_coverage": "UNVERIFIED",
            "liquidation_modelled": False,
        }
        conn.execute("UPDATE accounts SET cash=? WHERE account=?", (str(cash), self.journal.account))
        conn.execute(
            "DELETE FROM positions WHERE account=? AND symbol=?", (self.journal.account, position["symbol"])
        )
        conn.execute(
            "INSERT INTO trades VALUES(?,?,?,?)",
            (self.journal.account, trade["trade_id"], trade["closed_ms"], _encoded(trade)),
        )
        conn.execute(
            "UPDATE seen_signals SET status='CLOSED' WHERE account=? AND signal_id=?",
            (self.journal.account, position["signal_id"]),
        )
        self.journal._event(conn, "paper_close", trade, at_ms, f"close:{position['plan_id']}")
        return trade

    def _mark_gap(self, conn, position, at_ms, reason):
        first = not position["monitoring_gap"]
        position["monitoring_gap"] = True
        conn.execute(
            "UPDATE accounts SET halted=1,reconciliation_required=1,halt_reason=? WHERE account=?",
            (reason, self.journal.account),
        )
        if first:
            self.journal._event(
                conn,
                "monitoring_gap",
                {
                    "symbol": position["symbol"],
                    "from_ms": position["last_quote_ms"],
                    "to_ms": at_ms,
                    "reason": reason,
                },
                at_ms,
            )

    def manage(self, quotes: dict[str, Quote], at_ms: int | None = None) -> list[dict]:
        at = at_ms if at_ms is not None else self.clock()
        closed = []
        with self.journal.transaction() as conn:
            gap_limit = max(3 * self.settings.poll_seconds * 1000, 30000)
            for position in self._positions(conn):
                quote = quotes.get(position["symbol"])
                if quote is None or quote.symbol != position["symbol"] or not self._quote_valid(quote, at):
                    self._mark_gap(
                        conn,
                        position,
                        at,
                        "Missing/stale position quote; unobserved path requires reconciliation",
                    )
                elif quote.timestamp < position["last_quote_ms"]:
                    self._mark_gap(conn, position, at, "Exchange quote moved backwards in time")
                elif quote.timestamp > position["last_quote_ms"]:
                    if quote.timestamp - position["last_quote_ms"] > gap_limit:
                        self._mark_gap(
                            conn, position, at, "Monitoring gap; exits between observations are unknown"
                        )
                    direction = Direction(position["direction"])
                    stop = direction.sign * (quote.mark - dec(position["stop"])) <= 0
                    target_price = quote.bid if direction is Direction.LONG else quote.ask
                    target = direction.sign * (target_price - dec(position["target"])) >= 0
                    time_exit = (
                        quote.timestamp - position["entered_ms"]
                        >= self.settings.strategy.max_hold_bars * self.settings.strategy.entry_minutes * 60000
                    )
                    position["last_mark"] = str(quote.mark)
                    position["last_quote_ms"] = quote.timestamp
                    if stop or target or time_exit:
                        closed.append(
                            self._close(
                                conn, position, quote, "STOP" if stop else "TARGET" if target else "TIME", at
                            )
                        )
                        continue
                conn.execute(
                    "UPDATE positions SET payload=? WHERE account=? AND symbol=?",
                    (_encoded(position), self.journal.account, position["symbol"]),
                )
            self._refresh_risk(conn, quotes, at)
            for item in self._pending(conn):
                plan = plan_from_dict(item["plan"])
                account = self._account(conn)
                if at >= plan.expires_ms or account["halted"] or account["reconciliation_required"]:
                    self._reject_pending(
                        conn, item, "Expired" if at >= plan.expires_ms else "Admissions halted", at
                    )
                    continue
                quote = quotes.get(plan.symbol)
                if (
                    quote is None
                    or not self._quote_valid(quote, at)
                    or quote.timestamp <= max(plan.created_ms, item["submitted_ms"])
                ):
                    continue
                try:
                    self._execute(conn, plan, quote, at, pending=item)
                except ValueError as exc:
                    self._reject_pending(conn, item, str(exc), at)
            self._refresh_risk(conn, quotes, at)
            self.journal._set(
                conn,
                "paper_observation",
                {"at_ms": at, "closed": len(closed), "quote_symbols": sorted(quotes)},
                at,
            )
        return closed

    def apply_funding(
        self, symbol: str, settlement_ms: int, rate, mark, event_id: str, observed_ms: int | None = None
    ) -> bool:
        """Book actual settled funding once, including late delivery after a close.

        Callers must supply an observed settlement, not the advertised next rate.
        No complete funding-coverage claim follows from one delivered event.
        """
        observed = observed_ms if observed_ms is not None else self.clock()
        rate, mark = dec(rate), dec(mark)
        if not event_id or settlement_ms > observed or settlement_ms < 0 or mark <= 0 or abs(rate) >= 1:
            raise ValueError("Invalid observed funding settlement")
        event = {"symbol": symbol, "settlement_ms": settlement_ms, "rate": str(rate), "mark": str(mark)}
        with self.journal.transaction() as conn:
            if not self.journal._event(conn, "funding_settlement", event, observed, f"funding:{event_id}"):
                return False
            position = next(
                (
                    p
                    for p in self._positions(conn)
                    if p["symbol"] == symbol and p["entered_ms"] < settlement_ms
                ),
                None,
            )
            table, identity = "positions", "symbol"
            if position is None:
                candidates = [
                    json.loads(r[0])
                    for r in conn.execute(
                        """SELECT payload FROM trades
                    WHERE account=? AND closed_ms>=? AND json_extract(payload,'$.symbol')=?
                    AND json_extract(payload,'$.entered_ms')<? ORDER BY closed_ms LIMIT 2""",
                        (self.journal.account, settlement_ms, symbol, settlement_ms),
                    )
                ]
                if len(candidates) > 1:
                    raise ValueError("Overlapping paper trade histories require funding reconciliation")
                position = next(
                    (
                        p
                        for p in candidates
                        if p["symbol"] == symbol and p["entered_ms"] < settlement_ms <= p["closed_ms"]
                    ),
                    None,
                )
                table, identity = "trades", "trade_id"
            if position is not None:
                qty = dec(position["contracts"]) * dec(position["multiplier"])
                funding = -Direction(position["direction"]).sign * qty * mark * rate
                position["funding_pnl"] = str(dec(position["funding_pnl"]) + funding)
                if table == "trades":
                    position["net_pnl"] = str(dec(position["net_pnl"]) + funding)
                    position["r_multiple"] = str(dec(position["net_pnl"]) / dec(position["risk_usdt"]))
                conn.execute(
                    f"UPDATE {table} SET payload=? WHERE account=? AND {identity}=?",
                    (_encoded(position), self.journal.account, position[identity]),
                )
                account = self._account(conn)
                conn.execute(
                    "UPDATE accounts SET cash=? WHERE account=?",
                    (str(dec(account["cash"]) + funding), self.journal.account),
                )
                self.journal._event(
                    conn,
                    "funding_allocation",
                    {
                        "settlement_event_id": event_id,
                        "plan_id": position["plan_id"],
                        "funding_pnl": str(funding),
                        "symbol": symbol,
                    },
                    observed,
                    f"funding-allocation:{event_id}",
                )
                self._refresh_risk(conn, {}, observed)
            return True

    def acknowledge_gap(self, reason: str, at_ms: int | None = None):
        if len(reason.strip()) < 8:
            raise ValueError("Explain the gap review; acknowledgement does not erase affected trade flags")
        at = at_ms if at_ms is not None else self.clock()
        with self.journal.transaction() as conn:
            conn.execute(
                "UPDATE accounts SET reconciliation_required=0 WHERE account=?", (self.journal.account,)
            )
            self.journal._event(conn, "gap_acknowledged", {"reason": reason}, at)

    def resume(self, reason: str, quotes: dict[str, Quote] | None = None, at_ms: int | None = None):
        at = at_ms if at_ms is not None else self.clock()
        snap = self.snapshot(quotes, at)
        if self.journal.account_state()["reconciliation_required"]:
            raise ValueError("Review and acknowledge monitoring gaps first")
        risk = self.settings.risk
        if (
            snap.equity <= 0
            or snap.daily_start_equity <= 0
            or snap.peak_equity <= 0
            or (snap.daily_start_equity - snap.equity) / snap.daily_start_equity >= dec(risk.daily_loss_limit)
            or (snap.peak_equity - snap.equity) / snap.peak_equity >= dec(risk.max_drawdown)
        ):
            raise ValueError("Current account losses still exceed risk limits")
        if any(at - p["last_quote_ms"] > risk.max_quote_age_seconds * 1000 for p in self.journal.positions()):
            raise ValueError("Fresh observations of every open position are required")
        self.journal.resume(reason, at)

    def close_position(self, symbol: str, quote: Quote, reason: str = "MANUAL", at_ms: int | None = None):
        at = at_ms if at_ms is not None else self.clock()
        if quote.symbol != symbol or not self._quote_valid(quote, at):
            raise ValueError("Fresh executable quote is required for a paper close")
        with self.journal.transaction() as conn:
            position = next((p for p in self._positions(conn) if p["symbol"] == symbol), None)
            if position is None:
                raise ValueError("No open paper position for this contract")
            if quote.timestamp <= position["last_quote_ms"]:
                raise ValueError("Closing requires a newer quote")
            if quote.timestamp - position["last_quote_ms"] > max(
                3 * self.settings.poll_seconds * 1000, 30000
            ):
                self._mark_gap(
                    conn,
                    position,
                    at,
                    "Monitoring gap before requested close; earlier exit paths are unknown",
                )
            position["last_mark"] = str(quote.mark)
            position["last_quote_ms"] = quote.timestamp
            trade = self._close(conn, position, quote, reason, at)
            self._refresh_risk(conn, {symbol: quote}, at)
            return trade

    def status(self) -> dict:
        at = self.clock()
        status = self.journal.status()
        stale = [
            p["symbol"]
            for p in status["positions"]
            if not 0 <= at - p["last_quote_ms"] <= self.settings.risk.max_quote_age_seconds * 1000
        ]
        return status | {
            "risk_snapshot": primitive(self.snapshot(at_ms=at)),
            "mark_coverage": {
                "complete": not stale,
                "stale_symbols": stale,
                "as_of_ms": at,
                "basis": "Last observed marks; paths between observations are unknown",
            },
            "simulation": {
                "fills": "Observed bid/ask plus configured adverse slippage",
                "stop_trigger": "Observed mark price; intrapoll path is unknown",
                "funding_coverage": "UNVERIFIED",
                "liquidation_modelled": False,
                "queue_or_latency_modelled": False,
            },
        }
