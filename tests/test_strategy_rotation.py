"""Tests for long-only HMM + GARCH regime rotation strategy."""

from __future__ import annotations

from typing import Dict, List

import numpy as np

from antigravity_bot.config import BotSettings
from antigravity_bot.models import OHLCVBar
from antigravity_bot.quant.strategy import RegimeRotationStrategy


def _make_bars_from_returns(returns: np.ndarray, start_price: float = 100.0) -> List[OHLCVBar]:
    bars: List[OHLCVBar] = []
    px = start_price
    t0 = 1_700_000_000_000
    step = 4 * 3600 * 1000
    bars.append(OHLCVBar(t0, t0 + step - 1, px, px * 1.005, px * 0.995, px, 1000.0))
    for i, r in enumerate(returns, start=1):
        new_px = px * float(np.exp(r))
        ts = t0 + i * step
        bars.append(
            OHLCVBar(
                open_time_ms=ts,
                close_time_ms=ts + step - 1,
                open=px,
                high=max(px, new_px) * 1.002,
                low=min(px, new_px) * 0.998,
                close=new_px,
                volume=1000.0,
            )
        )
        px = new_px
    return bars


def test_strategy_rotates_into_clean_bull_asset() -> None:
    rng = np.random.default_rng(42)
    # SOL: bear then strong calm bull; others: downtrend
    sol_ret = np.concatenate([rng.normal(-0.012, 0.015, 100), rng.normal(0.010, 0.006, 120)])
    bear_ret = np.concatenate([rng.normal(0.005, 0.015, 100), rng.normal(-0.012, 0.020, 120)])

    bars: Dict[str, List[OHLCVBar]] = {
        "SOL": _make_bars_from_returns(sol_ret, 60.0),
        "JUP": _make_bars_from_returns(bear_ret, 0.25),
        "RAY": _make_bars_from_returns(bear_ret * 1.1, 1.2),
        "BONK": _make_bars_from_returns(bear_ret * 1.3, 0.000002),
    }

    settings = BotSettings(
        dry_run=True,
        max_positions=1,
        enabled_symbols="SOL,JUP,RAY,BONK",
        strategy_profile="balanced",
    )
    decision = RegimeRotationStrategy(settings).evaluate(bars)

    assert decision.selected_assets == ["SOL"]
    assert decision.target_weights["SOL"] > 0.0
    assert decision.target_weights["JUP"] == 0.0
    assert decision.target_weights["RAY"] == 0.0
    assert decision.target_weights["BONK"] == 0.0
    assert abs(sum(decision.target_weights.values()) - 1.0) < 1e-5
    assert all(w >= 0.0 for w in decision.target_weights.values())

    # Aggressive profile should also select SOL with equal or higher vol-targeted allocation
    agg_settings = BotSettings(
        dry_run=True,
        max_positions=1,
        enabled_symbols="SOL,JUP,RAY,BONK",
        strategy_profile="aggressive",
    )
    agg_decision = RegimeRotationStrategy(agg_settings).evaluate(bars)
    assert agg_decision.selected_assets == ["SOL"]
    assert agg_decision.target_weights["SOL"] >= decision.target_weights["SOL"]


def test_strategy_parks_100pct_usdc_in_bear_regime() -> None:
    rng = np.random.default_rng(99)
    bear_a = np.concatenate([rng.normal(0.008, 0.012, 100), rng.normal(-0.015, 0.025, 120)])
    bear_b = np.concatenate([rng.normal(0.006, 0.014, 100), rng.normal(-0.018, 0.028, 120)])

    bars = {
        "SOL": _make_bars_from_returns(bear_a, 80.0),
        "JUP": _make_bars_from_returns(bear_b, 0.30),
        "RAY": _make_bars_from_returns(bear_a, 1.50),
        "BONK": _make_bars_from_returns(bear_b, 0.000003),
    }

    settings = BotSettings(
        dry_run=True,
        max_positions=1,
        enabled_symbols="SOL,JUP,RAY,BONK",
    )
    decision = RegimeRotationStrategy(settings).evaluate(bars)

    assert decision.selected_assets == []
    assert decision.target_weights["USDC"] == 1.0
    assert decision.portfolio_ann_vol == 0.0
    assert "RISK_OFF" in decision.regime_summary


def test_adaptive_sol_base_parks_cushion_in_sol_when_sol_is_bullish() -> None:
    rng = np.random.default_rng(77)
    # SOL is in a calm, steady bull trend; JUP is an even stronger but higher-vol runner
    sol_ret = np.concatenate([rng.normal(-0.006, 0.012, 90), rng.normal(0.005, 0.007, 130)])
    jup_ret = np.concatenate([rng.normal(-0.010, 0.018, 90), rng.normal(0.014, 0.020, 130)])
    bear_ret = np.concatenate([rng.normal(0.004, 0.014, 90), rng.normal(-0.010, 0.020, 130)])

    bars = {
        "SOL": _make_bars_from_returns(sol_ret, 60.0),
        "JUP": _make_bars_from_returns(jup_ret, 0.25),
        "RAY": _make_bars_from_returns(bear_ret, 1.20),
        "BONK": _make_bars_from_returns(bear_ret, 0.000002),
    }

    settings = BotSettings(
        dry_run=True,
        max_positions=1,
        enabled_symbols="SOL,JUP,RAY,BONK",
        strategy_profile="balanced",
        adaptive_sol_base_enabled=True,
    )
    decision = RegimeRotationStrategy(settings).evaluate(bars)
    assert "SOL" in decision.selected_assets
    assert decision.target_weights["SOL"] > 0.0
    assert "+SOL_BASE" in decision.regime_summary
    assert abs(sum(decision.target_weights.values()) - 1.0) < 1e-5


def test_leader_switch_buffer_holds_incumbent_when_challenger_within_margin() -> None:
    rng = np.random.default_rng(123)
    # Both JUP and RAY are clean bulls; RAY slightly outscores JUP (< +25%)
    base_bull = rng.normal(0.008, 0.008, 120)
    jup_ret = np.concatenate([rng.normal(-0.010, 0.014, 90), base_bull])
    ray_ret = np.concatenate([rng.normal(-0.010, 0.014, 90), base_bull + 0.0006])
    bear_ret = np.concatenate([rng.normal(0.005, 0.014, 90), rng.normal(-0.012, 0.020, 120)])

    bars = {
        "SOL": _make_bars_from_returns(bear_ret, 80.0),
        "JUP": _make_bars_from_returns(jup_ret, 0.50),
        "RAY": _make_bars_from_returns(ray_ret, 1.50),
        "BONK": _make_bars_from_returns(bear_ret, 0.00001),
    }

    settings = BotSettings(
        dry_run=True,
        max_positions=1,
        enabled_symbols="SOL,JUP,RAY,BONK",
        strategy_profile="aggressive",
        adaptive_sol_base_enabled=False,
        leader_switch_margin=0.25,
    )
    strat = RegimeRotationStrategy(settings)

    # Without an incumbent holding, RAY wins outright
    fresh = strat.evaluate(bars)
    assert fresh.signals["JUP"].eligible
    assert fresh.signals["RAY"].eligible
    assert fresh.signals["RAY"].composite_score > fresh.signals["JUP"].composite_score
    assert (
        fresh.signals["RAY"].composite_score
        < fresh.signals["JUP"].composite_score * 1.25
    )
    assert fresh.selected_assets == ["RAY"]
    assert "+HOLD_BUFFER" not in fresh.regime_summary

    # When already holding JUP (>= 25% weight), buffer holds JUP instead of churning
    held = strat.evaluate(bars, current_weights={"JUP": 0.90, "USDC": 0.10})
    assert held.selected_assets == ["JUP"]
    assert held.target_weights["JUP"] > 0.0
    assert held.target_weights["RAY"] == 0.0
    assert "+HOLD_BUFFER" in held.regime_summary


def test_leader_switch_buffer_switches_on_strong_challenger_and_exits_bear_incumbent() -> None:
    rng = np.random.default_rng(456)
    # JUP is a mild bull, RAY is a much stronger bull (>= +25% higher score), BONK is bear
    jup_ret = np.concatenate([rng.normal(-0.008, 0.012, 90), rng.normal(0.005, 0.009, 120)])
    ray_ret = np.concatenate([rng.normal(-0.010, 0.014, 90), rng.normal(0.015, 0.009, 120)])
    bear_ret = np.concatenate([rng.normal(0.006, 0.014, 90), rng.normal(-0.014, 0.022, 120)])

    bars = {
        "SOL": _make_bars_from_returns(bear_ret, 80.0),
        "JUP": _make_bars_from_returns(jup_ret, 0.50),
        "RAY": _make_bars_from_returns(ray_ret, 1.50),
        "BONK": _make_bars_from_returns(bear_ret, 0.00001),
    }

    settings = BotSettings(
        dry_run=True,
        max_positions=1,
        enabled_symbols="SOL,JUP,RAY,BONK",
        strategy_profile="aggressive",
        adaptive_sol_base_enabled=False,
        leader_switch_margin=0.25,
    )
    strat = RegimeRotationStrategy(settings)

    # 1. Challenger RAY beats incumbent JUP by >= 25% -> switch cleanly to RAY
    switched = strat.evaluate(bars, current_weights={"JUP": 0.90, "USDC": 0.10})
    assert switched.signals["JUP"].eligible
    assert switched.signals["RAY"].eligible
    assert (
        switched.signals["RAY"].composite_score
        >= switched.signals["JUP"].composite_score * 1.25
    )
    assert switched.selected_assets == ["RAY"]
    assert switched.target_weights["RAY"] > 0.0
    assert "+HOLD_BUFFER" not in switched.regime_summary

    # 2. Incumbent BONK is BEAR/ineligible -> buffer NEVER holds it, rotates immediately
    exited_to_winner = strat.evaluate(bars, current_weights={"BONK": 0.90, "USDC": 0.10})
    assert not exited_to_winner.signals["BONK"].eligible
    assert exited_to_winner.selected_assets == ["RAY"]
    assert exited_to_winner.target_weights["BONK"] == 0.0
    assert "+HOLD_BUFFER" not in exited_to_winner.regime_summary

    # 3. All tokens BEAR -> incumbent BONK exits immediately to 100% USDC
    all_bear_bars = {sym: _make_bars_from_returns(bear_ret, 10.0) for sym in bars}
    risk_off = strat.evaluate(all_bear_bars, current_weights={"BONK": 0.90, "USDC": 0.10})
    assert risk_off.selected_assets == []
    assert risk_off.target_weights["USDC"] == 1.0
    assert "+HOLD_BUFFER" not in risk_off.regime_summary


