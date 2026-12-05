from dataclasses import replace
from decimal import Decimal as D

import pytest

from kucoin_bot.config import Settings
from kucoin_bot.domain import Direction, Quote, TradePlan
from kucoin_bot.paper import PaperBroker
from kucoin_bot.storage import Journal


T = 1796000000000


def quote(price="100", at=T + 1000, symbol="XBTUSDTM", mark=None):
    return Quote(symbol, D(price) - D("0.01"), D(price), D(mark or price), at, 1000, 1000)


def plan(settings=None, signal="event:1", direction=Direction.LONG, **changes):
    settings = settings or Settings()
    values = dict(
        plan_id="plan:" + signal,
        signal_id=signal,
        symbol="XBTUSDTM",
        direction=direction,
        contracts=10,
        multiplier=D("0.1"),
        entry=D("100.1"),
        stop=D("98") if direction is Direction.LONG else D("102"),
        target=D("107") if direction is Direction.LONG else D("93"),
        leverage=3,
        risk_usdt=D("3"),
        notional_usdt=D("100.2"),
        margin_usdt=D("33.4"),
        estimated_cost_usdt=D("0.3"),
        net_reward_risk=D("2"),
        created_ms=T,
        expires_ms=T + 900000,
        config_hash=settings.config_hash,
    )
    return TradePlan(**(values | changes))


@pytest.fixture
def setup(tmp_path):
    settings = Settings()
    with Journal(tmp_path / "journal.db") as journal:
        yield journal, PaperBroker(journal, settings), settings


def test_submission_does_not_fill_same_or_preceding_quote(setup):
    journal, broker, settings = setup
    assert broker.submit(plan(settings), T)["accepted"]
    broker.manage({"XBTUSDTM": quote(at=T)}, T)
    assert journal.positions() == []
    assert len(broker.pending()) == 1
    broker.manage({"XBTUSDTM": quote()}, T + 1000)
    assert len(journal.positions()) == 1
    assert broker.pending() == []
    assert broker.submit(plan(settings), T + 2000)["accepted"] is False


@pytest.mark.parametrize("direction", [Direction.LONG, Direction.SHORT])
def test_contract_notional_margin_and_two_sided_fee_accounting(setup, direction):
    journal, broker, settings = setup
    position = broker.execute(plan(settings, direction=direction), quote(), T + 1000)
    qty = D("1")
    entry = D(position["entry"])
    assert D(journal.account_state()["cash"]) == D("10000") - entry * qty * D("0.0006")
    assert D(position["margin_usdt"]) == entry * qty / 3
    target_quote = quote("108" if direction is Direction.LONG else "92", at=T + 15000)
    trades = broker.manage({"XBTUSDTM": target_quote}, T + 15000)
    assert len(trades) == 1
    trade = trades[0]
    expected_gross = direction.sign * (D(trade["exit"]) - entry) * qty
    expected_net = expected_gross - D(trade["entry_fee"]) - D(trade["exit_fee"])
    assert D(trade["gross_pnl"]) == expected_gross
    assert D(trade["net_pnl"]) == expected_net
    assert D(journal.account_state()["cash"]) == D("10000") + expected_net
    assert journal.positions() == []
    assert broker.snapshot(at_ms=T + 15000).margin_used == 0


def test_gap_stop_fills_adverse_quote_and_persists_uncertainty(setup):
    journal, broker, settings = setup
    broker.execute(plan(settings), quote(), T + 1000)
    trade = broker.manage({"XBTUSDTM": quote("95", at=T + 90000)}, T + 90000)[0]
    assert D(trade["exit"]) < D("95")
    assert trade["exit_reason"] == "STOP"
    assert trade["monitoring_gap"] is True
    assert journal.account_state()["reconciliation_required"] == 1
    with pytest.raises(ValueError, match="acknowledge"):
        broker.resume("reviewed account", at_ms=T + 90001)
    broker.acknowledge_gap("Reviewed the missing observations", T + 90001)
    broker.resume("Reviewed uncertain outcome; restart paper only", at_ms=T + 90001)
    assert journal.account_state()["halted"] == 0
    assert journal.trades()[0]["monitoring_gap"] is True


def test_halt_blocks_entries_but_keeps_stop_management(setup):
    journal, broker, settings = setup
    broker.execute(plan(settings), quote(), T + 1000)
    journal.halt("operator pause", T + 2000)
    with pytest.raises(ValueError, match="halted"):
        broker.submit(plan(settings, signal="event:2", symbol="ETHUSDTM"), T + 3000)
    trades = broker.manage({"XBTUSDTM": quote("97", at=T + 15000)}, T + 15000)
    assert len(trades) == 1
    assert trades[0]["exit_reason"] == "STOP"


def test_missing_quote_latches_reconciliation_and_does_not_invent_fill(setup):
    journal, broker, settings = setup
    broker.execute(plan(settings), quote(), T + 1000)
    assert broker.manage({}, T + 15000) == []
    assert len(journal.positions()) == 1
    assert journal.account_state()["halted"] == 1
    assert journal.positions()[0]["last_quote_ms"] == T + 1000


def test_expiry_cancels_pending_and_signal_stays_consumed(setup):
    journal, broker, settings = setup
    p = plan(settings, expires_ms=T + 5000)
    broker.submit(p, T)
    broker.manage({}, T + 5000)
    assert broker.pending() == []
    assert broker.submit(replace(p, expires_ms=T + 100000), T + 6000)["accepted"] is False


@pytest.mark.parametrize(
    "bad_quote,match",
    [
        (quote(at=T), "after"),
        (quote("101"), "frozen"),
        (quote(mark="97"), "breached"),
        (replace(quote(), ask_size=1), "capacity"),
        (replace(quote(), bid=D("99")), "Spread"),
    ],
)
def test_execution_rechecks_expiry_price_mark_capacity_and_spread(setup, bad_quote, match):
    journal, broker, settings = setup
    with pytest.raises(ValueError, match=match):
        broker.execute(plan(settings), bad_quote, T + 1000)
    assert journal.positions() == []
    assert journal.account_state()["cash"] == "10000"


def test_pending_margin_and_open_risk_are_reserved(setup):
    journal, broker, settings = setup
    p = plan(settings)
    broker.submit(p, T)
    snap = broker.snapshot(at_ms=T)
    assert snap.positions == 1
    assert snap.open_risk == p.risk_usdt
    assert snap.margin_used == p.margin_usdt + p.estimated_cost_usdt
    with pytest.raises(ValueError, match="pyramiding"):
        broker.submit(plan(settings, signal="event:2"), T + 1000)
    assert broker.cancel_pending("operator pause", T + 1000) == 1
    assert broker.snapshot(at_ms=T + 1000).margin_used == 0


def test_restart_recovers_position_and_signal_identity(tmp_path):
    path = tmp_path / "journal.db"
    settings = Settings()
    with Journal(path) as journal:
        broker = PaperBroker(journal, settings)
        broker.execute(plan(settings), quote(), T + 1000)
        before = journal.account_state()["cash"]
    with Journal(path) as journal:
        broker = PaperBroker(journal, settings)
        assert journal.account_state()["cash"] == before
        assert len(journal.positions()) == 1
        assert not broker.submit(plan(settings), T + 2000)["accepted"]
        broker.manage({"XBTUSDTM": quote("108", at=T + 15000)}, T + 15000)
        closed = journal.trades()[0]
    with Journal(path) as journal:
        broker = PaperBroker(journal, settings)
        assert broker.manage({"XBTUSDTM": quote("108", at=T + 30000)}, T + 30000) == []
        assert len(journal.trades()) == 1
        assert journal.trades()[0] == closed


def test_funding_is_signed_idempotent_and_can_arrive_after_close(setup):
    journal, broker, settings = setup
    broker.execute(plan(settings), quote(), T + 1000)
    trades = broker.manage({"XBTUSDTM": quote("108", at=T + 15000)}, T + 15000)
    cash_before = D(journal.account_state()["cash"])
    net_before = D(trades[0]["net_pnl"])
    assert broker.apply_funding("XBTUSDTM", T + 5000, "0.001", "100", "settlement:1", T + 20000)
    assert not broker.apply_funding("XBTUSDTM", T + 5000, "0.001", "100", "settlement:1", T + 30000)
    assert D(journal.account_state()["cash"]) == cash_before - D("0.1")
    assert D(journal.trades()[0]["net_pnl"]) == net_before - D("0.1")
    assert journal.trades()[0]["funding_coverage"] == "UNVERIFIED"
    with pytest.raises(ValueError, match="settlement"):
        broker.apply_funding("XBTUSDTM", T + 999999, "0.001", "100", "future", T + 20000)


def test_short_receives_positive_settled_funding(setup):
    journal, broker, settings = setup
    broker.execute(plan(settings, direction=Direction.SHORT), quote(), T + 1000)
    before = D(journal.account_state()["cash"])
    broker.apply_funding("XBTUSDTM", T + 5000, "0.001", "100", "settlement:1", T + 6000)
    assert D(journal.account_state()["cash"]) == before + D("0.1")


def test_paper_does_not_mix_live_accounts_or_changed_policies(tmp_path):
    path = tmp_path / "journal.db"
    settings = Settings()
    with Journal(path, account="live") as journal:
        with pytest.raises(ValueError, match="separate paper"):
            PaperBroker(journal, settings)
    with Journal(path) as journal:
        PaperBroker(journal, settings)
        changed = replace(settings, risk=replace(settings.risk, risk_per_trade=0.005))
        with pytest.raises(ValueError, match="different strategy"):
            PaperBroker(journal, changed)


def test_effective_contract_fee_is_frozen_and_charged_on_both_sides(setup):
    journal, broker, settings = setup
    broker.execute(plan(settings, fee_rate=D("0.001")), quote(), T + 1000)
    trade = broker.manage({"XBTUSDTM": quote("108", at=T + 15000)}, T + 15000)[0]
    assert D(trade["entry_fee"]) == D(trade["entry"]) * D("0.001")
    assert D(trade["exit_fee"]) == D(trade["exit"]) * D("0.001")
    assert D(journal.account_state()["cash"]) == D("10000") + D(trade["net_pnl"])
    with pytest.raises(ValueError, match="fee assumption"):
        broker.submit(plan(settings, signal="lowfee", fee_rate=D("0.0001")), T + 16000)


@pytest.mark.parametrize("direction,mark", [(Direction.LONG, "104"), (Direction.SHORT, "96")])
def test_open_risk_measures_loss_from_current_marked_equity(setup, direction, mark):
    journal, broker, settings = setup
    position = broker.execute(plan(settings, direction=direction), quote(), T + 1000)
    current = quote(mark, at=T + 15000)
    broker.manage({"XBTUSDTM": current}, T + 15000)
    snap = broker.snapshot({"XBTUSDTM": current}, T + 15000)
    adverse_stop = D(position["stop"]) * (1 - direction.sign * D("0.0005"))
    expected = direction.sign * (D(mark) - adverse_stop) + adverse_stop * D("0.0006")
    assert snap.open_risk == expected
    assert snap.open_risk > D(position["risk_usdt"])


def test_wrong_symbol_quote_cannot_trigger_or_mark_position(setup):
    journal, broker, settings = setup
    broker.execute(plan(settings), quote(), T + 1000)
    assert broker.manage({"XBTUSDTM": quote("90", at=T + 15000, symbol="ETHUSDTM")}, T + 15000) == []
    assert journal.positions()[0]["last_mark"] == "100"
    assert journal.account_state()["reconciliation_required"] == 1


def test_manual_close_does_not_erase_unobserved_stop_paths(setup):
    journal, broker, settings = setup
    broker.execute(plan(settings), quote(), T + 1000)
    trade = broker.close_position("XBTUSDTM", quote("101", at=T + 90000), at_ms=T + 90000)
    assert trade["monitoring_gap"] is True
    assert journal.account_state()["reconciliation_required"] == 1


def test_loss_limits_remain_latched_after_restart_and_gap_acknowledgement(tmp_path):
    path = tmp_path / "losses.db"
    settings = Settings()
    with Journal(path) as journal:
        broker = PaperBroker(journal, settings)
        p = plan(
            settings,
            contracts=30,
            risk_usdt=D("9"),
            notional_usdt=D("300.6"),
            margin_usdt=D("100.2"),
            estimated_cost_usdt=D("0.9"),
        )
        broker.execute(p, quote(), T + 1000)
        broker.manage({"XBTUSDTM": quote("1", at=T + 15000)}, T + 15000)
        assert journal.account_state()["halted"] == 1
    with Journal(path) as journal:
        broker = PaperBroker(journal, settings)
        assert journal.account_state()["halted"] == 1
        broker.acknowledge_gap("Verified all observations are present", T + 16000)
        with pytest.raises(ValueError, match="risk limits"):
            broker.resume("Would like to resume now", at_ms=T + 16000)
        assert journal.account_state()["halted"] == 1


def test_flat_account_has_no_monitoring_gap_and_stale_status_does_not_latch(setup):
    journal, broker, settings = setup
    broker.manage({}, T)
    broker.manage({}, T + 3600000)
    assert journal.account_state()["reconciliation_required"] == 0
    broker.execute(
        plan(settings, created_ms=T + 3600000, expires_ms=T + 3700000), quote(at=T + 3601000), T + 3601000
    )
    assert broker.snapshot(at_ms=T + 3615000).halted is True
    assert journal.account_state()["halted"] == 0


def test_explicit_zero_cost_model_can_be_simulated(tmp_path):
    settings = replace(Settings(), risk=replace(Settings().risk, fee_rate=0, slippage_bps=0))
    with Journal(tmp_path / "zero_cost.db") as journal:
        broker = PaperBroker(journal, settings)
        p = plan(settings, fee_rate=D(0), estimated_cost_usdt=D(0))
        broker.submit(p, T)
        broker.manage({"XBTUSDTM": quote()}, T + 1000)
        trade = broker.manage({"XBTUSDTM": quote("108", at=T + 15000)}, T + 15000)[0]
        assert D(trade["entry_fee"]) == D(trade["exit_fee"]) == 0
        assert D(trade["net_pnl"]) == D(trade["gross_pnl"])
