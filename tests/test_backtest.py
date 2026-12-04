import json

import pytest

from kucoin_bot.backtest import FundingEvent, paired_exit_replay, run_backtest
from kucoin_bot.config import Settings
from kucoin_bot.domain import Candle, Direction, Signal, dec
from kucoin_bot.research import block_bootstrap, run_research
from test_signals import instrument


START = 1_800_000_000_000
INTERVAL = 900000


def data(bars=8):
    return {
        m: [
            Candle(t, 100, 100.2, 99.8, 100, 100)
            for t in range(START - 300 * m * 60000, START + bars * INTERVAL, m * 60000)
        ]
        for m in (15, 60, 240)
    }


def ready(inst, frames, settings, at):
    assert all(c.timestamp + m * 60000 <= at for m, rows in frames.items() for c in rows)
    return Signal(
        inst.symbol,
        "READY",
        Direction.LONG,
        "BULLISH",
        "BREAKOUT",
        "one-event",
        at,
        at + INTERVAL,
        dec(100),
        dec(99),
        dec(103),
        dec(1),
    )


def test_stop_wins_ambiguous_candle_and_net_equity_conserves():
    frames = data()
    frames[15][300] = Candle(START, 100, 104, 98, 101, 100)
    result = run_backtest(instrument(), frames, Settings(), START, START + 8 * INTERVAL, decision_fn=ready)
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade["exit_reason"] == "STOP"
    assert trade["ambiguous_bar"]
    assert result.diagnostics["ambiguous_bars"] == 1
    assert dec(trade["net_pnl"]) == -dec(trade["risk_usdt"])
    assert result.summary["final_equity"] == pytest.approx(10000 + float(trade["net_pnl"]))
    assert result.summary["final_equity"] == result.equity_curve[-1]["equity"]


def test_gap_stop_can_exceed_planned_risk():
    frames = data()
    frames[15][301] = Candle(START + INTERVAL, 96, 97, 95, 96, 100)
    result = run_backtest(instrument(), frames, Settings(), START, START + 8 * INTERVAL, decision_fn=ready)
    trade = result.trades[0]
    assert trade["exit_reason"] == "GAP_STOP"
    assert dec(trade["net_r"]) < -3


def test_known_target_gap_precedes_later_intrabar_stop():
    frames = data()
    frames[15][301] = Candle(START + INTERVAL, 104, 105, 98, 100, 100)
    result = run_backtest(instrument(), frames, Settings(), START, START + 8 * INTERVAL, decision_fn=ready)
    trade = result.trades[0]
    assert trade["exit_reason"] == "GAP_TARGET"
    assert trade["ambiguous_bar"] is False
    assert dec(trade["net_pnl"]) > 0


def test_funding_debit_and_fee_cash_accounting_are_exact():
    frames = data()
    event = FundingEvent(START + INTERVAL, dec(".001"), dec(100), "verified-test-mark")
    result = run_backtest(
        instrument(), frames, Settings(), START, START + 8 * INTERVAL, funding=[event], decision_fn=ready
    )
    trade = result.trades[0]
    expected_funding = -dec(trade["contracts"]) * dec(trade["multiplier"]) * dec(100) * dec(".001")
    assert dec(trade["funding_pnl"]) == expected_funding
    assert result.summary["final_equity"] == pytest.approx(10000 + float(trade["net_pnl"]))


def test_unsourced_funding_marks_are_rejected():
    with pytest.raises(ValueError):
        FundingEvent(START, dec(".001"), dec(100), "")
    with pytest.raises(ValueError, match="sourced historical"):
        run_backtest(
            instrument(),
            data(),
            Settings(),
            START,
            START + 8 * INTERVAL,
            funding=[{"timepoint": START, "fundingRate": ".001"}],
        )


def test_known_gap_exit_never_pays_later_settlement():
    frames = data()
    frames[15][301] = Candle(START + INTERVAL, 96, 97, 95, 96, 100)
    event = FundingEvent(START + INTERVAL + 100, dec(".001"), dec(96), "test-mark")
    result = run_backtest(
        instrument(), frames, Settings(), START, START + 8 * INTERVAL, funding=[event], decision_fn=ready
    )
    assert dec(result.trades[0]["funding_pnl"]) == 0
    assert result.diagnostics["ambiguous_funding_settlements"] == 0


@pytest.mark.parametrize("rate", [".001", "-.001"])
def test_exact_final_exit_settlement_debits_but_does_not_claim_uncertain_credit(rate):
    event = FundingEvent(START + 8 * INTERVAL, dec(rate), dec(100), "test-mark")
    result = run_backtest(
        instrument(), data(), Settings(), START, START + 8 * INTERVAL, funding=[event], decision_fn=ready
    )
    trade = result.trades[0]
    expected = min(dec(0), -dec(trade["contracts"]) * dec(trade["multiplier"]) * dec(100) * dec(rate))
    assert dec(trade["funding_pnl"]) == expected
    assert result.diagnostics["ambiguous_funding_settlements"] == 1
    assert result.summary["final_equity"] == pytest.approx(10000 + float(trade["net_pnl"]))


def test_appended_future_candles_never_change_prior_decisions_or_returns():
    short, extended = data(8), data(32)
    for minutes, rows in extended.items():
        extended[minutes] = [
            Candle(c.timestamp, 500, 501, 499, 500, 9999) if c.timestamp >= START + 8 * INTERVAL else c
            for c in rows
        ]
    observations = []

    def captured(inst, candles, settings, at):
        observations.append({m: [(c.timestamp, c.close) for c in rows] for m, rows in candles.items()})
        return ready(inst, candles, settings, at)

    first = run_backtest(instrument(), short, Settings(), START, START + 8 * INTERVAL, decision_fn=captured)
    before = list(observations)
    observations.clear()
    second = run_backtest(
        instrument(), extended, Settings(), START, START + 8 * INTERVAL, decision_fn=captured
    )
    assert observations == before
    assert first.trades == second.trades
    assert first.summary == second.summary


def test_missing_higher_timeframe_tail_is_rejected():
    frames = data(32)
    frames[240] = frames[240][:-2]
    with pytest.raises(ValueError, match="Truncated"):
        run_backtest(instrument(), frames, Settings(), START, START + 32 * INTERVAL, decision_fn=ready)


def test_primary_gap_is_rejected():
    frames = data()
    frames[15].pop(301)
    with pytest.raises(ValueError, match="Missing"):
        run_backtest(instrument(), frames, Settings(), START, START + 8 * INTERVAL)


def test_entry_gap_that_invalidates_chase_limit_is_not_filled():
    frames = data()
    frames[15][300] = Candle(START, 101, 102, 100, 101, 100)
    outcome = run_backtest(instrument(), frames, Settings(), START, START + 8 * INTERVAL, decision_fn=ready)
    assert not outcome.trades
    assert any("chase" in reason for reason in outcome.diagnostics["entry_rejections"])


def test_paired_exits_preserve_entry_identity_and_contract_size():
    frames = data()
    frames[15][301] = Candle(START + INTERVAL, 100, 104, 99.5, 103, 100)
    outcome = run_backtest(instrument(), frames, Settings(), START, START + 8 * INTERVAL, decision_fn=ready)
    paired = paired_exit_replay(instrument(), outcome.entry_events, frames[15][300:], Settings())
    assert len(paired) == 3
    assert len({r["signal_id"] for r in paired}) == 1
    assert len({r["entry_ms"] for r in paired}) == 1
    assert len({r["contracts"] for r in paired}) == 1
    assert all(r["diagnostic_only"] for r in paired)


def test_block_bootstrap_is_reproducible_and_not_probability_of_next_win():
    values = [-1, -1, 2, 2, -1, 2] * 10
    first = block_bootstrap(values, seed=9, samples=200)
    assert first == block_bootstrap(values, seed=9, samples=200)
    assert first["block_size"] > 1
    assert first["lower_95"] <= first["mean"] <= first["upper_95"]
    assert 0 <= first["probability_mean_nonpositive"] <= 1


def test_tiny_samples_do_not_claim_a_confidence_interval():
    outcome = block_bootstrap([2, 2, 2], samples=200)
    assert outcome["status"] == "INSUFFICIENT_TRADES"
    assert outcome["lower_95"] is outcome["upper_95"] is None
    assert outcome["probability_mean_nonpositive"] is None


def test_research_repeated_runs_get_distinct_directories(tmp_path):
    frames = data(32)
    first = run_research(instrument(), frames, Settings(), START, START + 32 * INTERVAL, tmp_path)
    second = run_research(instrument(), frames, Settings(), START, START + 32 * INTERVAL, tmp_path)
    assert first["path"] != second["path"]
    assert first["validated_profitable"] is False
    from pathlib import Path

    manifest = json.loads((Path(first["path"]) / "manifest.json").read_text())
    assert manifest["state"] == "COMPLETE"
    assert manifest["independent_out_of_sample"] is False
    assert manifest["environment"]["source_sha256"]["signals.py"]
    assert len(first["comparisons"]) == 5
    costs = next(row for row in first["comparisons"] if row["run"] == "higher-costs")
    baseline = first["comparisons"][0]
    assert dec(costs["taker_fee_rate"]) > dec(baseline["taker_fee_rate"])
    assert costs["slippage_bps"] >= baseline["slippage_bps"]
