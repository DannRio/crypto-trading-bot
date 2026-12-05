from dataclasses import replace
from decimal import Decimal as D

import pytest

from kucoin_bot.config import Settings, load_settings
from kucoin_bot.domain import Direction, Instrument, Quote, RiskSnapshot, Signal
from kucoin_bot.risk import RiskRejected, make_plan


def fixture(direction=Direction.LONG):
    at = 1_800_000_000_000
    instrument = Instrument(
        "XBTUSDTM",
        "XBT",
        D(".001"),
        1,
        D(".1"),
        100000,
        100000,
        D("100"),
        D(".005"),
        D(".0006"),
        D(".0002"),
        D("50000000"),
        D("100000"),
    )
    side = direction.sign
    signal = Signal(
        "XBTUSDTM",
        "READY",
        direction,
        "BULL" if side == 1 else "BEAR",
        "breakout",
        "event-1",
        at - 1000,
        at + 60000,
        D("100000"),
        D(100000 - side * 1000),
        D(100000 + side * 3000),
        D("500"),
    )
    quote = Quote("XBTUSDTM", D("99999.9"), D("100000"), D("100000"), at, 50000, 50000)
    snapshot = RiskSnapshot(D("10000"), D("10000"))
    return signal, instrument, quote, snapshot, Settings(), at


@pytest.mark.parametrize("direction", [Direction.LONG, Direction.SHORT])
def test_integer_contracts_respect_cost_risk_and_margin(direction):
    args = fixture(direction)
    plan = make_plan(*args)
    assert isinstance(plan.contracts, int) and plan.contracts > 0
    assert plan.risk_usdt <= D("25")
    assert plan.notional_usdt == plan.contracts * plan.multiplier * plan.entry
    assert plan.margin_usdt == plan.notional_usdt / 3
    assert plan.net_reward_risk >= D("1.5")


def test_visible_liquidity_and_contract_lot_are_binding():
    sig, ins, quote, snap, settings, at = fixture()
    ins = replace(ins, lot_size=3)
    plan = make_plan(sig, ins, replace(quote, bid_size=70, ask_size=100), snap, settings, at)
    assert plan.contracts == 6


@pytest.mark.parametrize(
    "change,match",
    [
        ({"timestamp": 1}, "stale"),
        ({"timestamp": 1_800_000_100_000}, "ahead"),
        ({"bid": D("99000")}, "spread"),
        ({"mark": D("95000")}, "diverge"),
        ({"bid_size": 0}, "sizes"),
    ],
)
def test_bad_market_evidence_never_produces_plan(change, match):
    sig, ins, quote, snap, settings, at = fixture()
    with pytest.raises(RiskRejected, match=match):
        make_plan(sig, ins, replace(quote, **change), snap, settings, at)


@pytest.mark.parametrize(
    "change,match",
    [
        ({"halted": True}, "halted"),
        ({"positions": 3}, "Position"),
        ({"symbols": ("XBTUSDTM",)}, "exposure"),
        ({"equity": D("9799")}, "Daily"),
        ({"peak_equity": D("12000")}, "Drawdown"),
        ({"open_risk": D("100")}, "exhausted"),
        ({"margin_used": D("5000")}, "exhausted"),
    ],
)
def test_portfolio_admission(change, match):
    sig, ins, quote, snap, settings, at = fixture()
    with pytest.raises(RiskRejected, match=match):
        make_plan(sig, ins, quote, replace(snap, **change), settings, at)


def test_no_chasing_and_no_widening_fake_rr():
    sig, ins, quote, snap, settings, at = fixture()
    with pytest.raises(RiskRejected, match="chase"):
        make_plan(replace(sig, entry=D("99000")), ins, quote, snap, settings, at)
    with pytest.raises(RiskRejected, match="reward/risk"):
        make_plan(replace(sig, target=D("100900")), ins, quote, snap, settings, at)


def test_unsupported_modes_unknown_and_nonfinite_config_rejected(tmp_path):
    for content in [
        '{"venue":"kucoin"}',
        '{"risk":{"risk_per_trade":NaN}}',
        '{"oops":1}',
        '{"position_mode":"HEDGE"}',
    ]:
        p = tmp_path / "config.json"
        p.write_text(content)
        with pytest.raises(ValueError):
            load_settings(p)


def test_risk_increases_with_fees_not_contract_amount():
    sig, ins, quote, snap, settings, at = fixture()
    cheap = make_plan(sig, ins, quote, snap, settings, at)
    costly = make_plan(
        sig, ins, quote, snap, replace(settings, risk=replace(settings.risk, fee_rate=0.001)), at
    )
    assert costly.contracts < cheap.contracts
    assert costly.risk_usdt <= D("25")
