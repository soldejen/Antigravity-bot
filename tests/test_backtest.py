"""Tests for walk-forward backtester with qtmath metrics and safety rails."""

from __future__ import annotations

import numpy as np

from antigravity_bot.backtest.runner import run_walk_forward_backtest
from antigravity_bot.config import BotSettings
from antigravity_bot.models import OHLCVBar


def _bars_from_returns(returns: np.ndarray, start_px: float) -> list[OHLCVBar]:
    bars: list[OHLCVBar] = []
    px = start_px
    t0 = 1_700_000_000_000
    step = 4 * 3600 * 1000
    bars.append(OHLCVBar(t0, t0 + step - 1, px, px, px, px, 1000.0))
    for i, r in enumerate(returns, start=1):
        px = px * float(np.exp(r))
        ts = t0 + i * step
        bars.append(OHLCVBar(ts, ts + step - 1, px, px * 1.003, px * 0.997, px, 1000.0))
    return bars


def test_walk_forward_backtest_runs_cleanly_and_preserves_gas_reserve() -> None:
    rng = np.random.default_rng(2026)
    sol_r = np.concatenate([rng.normal(-0.005, 0.015, 80), rng.normal(0.006, 0.009, 100)])
    jup_r = np.concatenate([rng.normal(0.004, 0.012, 80), rng.normal(-0.008, 0.020, 100)])
    ray_r = rng.normal(-0.002, 0.018, 180)
    bonk_r = rng.normal(-0.003, 0.025, 180)

    bars = {
        "SOL": _bars_from_returns(sol_r, 80.0),
        "JUP": _bars_from_returns(jup_r, 0.30),
        "RAY": _bars_from_returns(ray_r, 1.20),
        "BONK": _bars_from_returns(bonk_r, 0.000002),
    }

    settings = BotSettings(
        dry_run=True,
        enabled_symbols="SOL,JUP,RAY,BONK",
        initial_capital_usd=50.0,
        equity_floor_usd=40.0,
        gas_reserve_sol=0.05,
    )
    res = run_walk_forward_backtest(
        bars_by_symbol=bars,
        settings=settings,
        warmup_bars=90,
        rebalance_every_n_bars=6,
        fee_bps=20.0,
    )

    assert res.bars_evaluated == 91
    assert res.final_sol_balance >= 0.05 - 1e-9
    assert res.max_drawdown_pct >= 0.0
    assert 0.0 <= res.deflated_sharpe_prob <= 1.0
    assert res.final_equity_usd > 0.0
