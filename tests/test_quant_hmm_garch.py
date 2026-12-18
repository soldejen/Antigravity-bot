"""Tests for qtmath-powered Gaussian HMM and GARCH(1,1) modules."""

from __future__ import annotations

import numpy as np

from antigravity_bot.quant.garch import fit_garch_11
from antigravity_bot.quant.hmm import fit_and_filter_hmm


def test_hmm_detects_bull_and_bear_regimes() -> None:
    rng = np.random.default_rng(7)
    bear_seg = rng.normal(-0.015, 0.025, 120)
    bull_seg = rng.normal(0.012, 0.008, 120)

    # Ends in bull regime
    r_bull = np.concatenate([bear_seg, bull_seg])
    res_bull = fit_and_filter_hmm("SOL", r_bull, n_states=2, n_iter=100, seed=42)
    assert res_bull.regime_label == "BULL"
    assert res_bull.bull_prob > 0.75
    assert res_bull.state_means[-1] > res_bull.state_means[0]
    assert abs(sum(res_bull.state_probs) - 1.0) < 1e-6
    assert res_bull.expected_bull_duration_bars > 1.0

    # Ends in bear regime
    r_bear = np.concatenate([bull_seg, bear_seg])
    res_bear = fit_and_filter_hmm("SOL", r_bear, n_states=2, n_iter=100, seed=42)
    assert res_bear.regime_label == "BEAR"
    assert res_bear.bear_prob > 0.75


def test_hmm_handles_flat_series() -> None:
    flat = np.zeros(40)
    res = fit_and_filter_hmm("JUP", flat)
    assert res.regime_label == "BEAR"
    assert abs(sum(res.state_probs) - 1.0) < 1e-6


def test_hmm_avoids_label_flip_between_calm_and_turbulent_regimes() -> None:
    # Reproduce the exact 1h crypto RAY edge case:
    # - Turbulent regime has 4x higher std (0.035) and slightly positive mean (+0.0004)
    # - Calm regime has low std (0.007) and near-zero mean (-0.0001)
    # Geometric growth (mu - 0.5*sigma^2) keeps the calm regime labeled BULL.
    rng = np.random.default_rng(101)
    turbulent = rng.normal(0.0, 0.035, 100)
    turbulent = turbulent - np.mean(turbulent) + 0.0004
    calm = rng.normal(0.0, 0.007, 260)
    calm = calm - np.mean(calm) - 0.0001

    r = np.concatenate([turbulent, calm])
    res = fit_and_filter_hmm("RAY", r, n_states=2, n_iter=100, seed=42, bull_threshold=0.52)
    assert res.regime_label == "BULL"
    assert res.bull_prob > 0.75


def test_garch_11_stationarity_and_volatility_clustering() -> None:
    rng = np.random.default_rng(123)
    # Generate calm returns then inject a volatility shock at the end
    calm = rng.normal(0.0, 0.01, 200)
    shock = np.array([0.08, -0.09, 0.07, -0.08])

    res_calm = fit_garch_11("SOL", calm, horizon=6)
    res_shock = fit_garch_11("SOL", np.concatenate([calm, shock]), horizon=6)

    assert 0.0 < res_calm.persistence < 1.0
    assert 0.0 < res_shock.persistence < 1.0
    assert res_calm.annualized_vol > 0.0
    # After a big shock, short-horizon GARCH forecast vol should jump above calm vol
    assert res_shock.forecast_1bar_vol > res_calm.forecast_1bar_vol
    assert res_shock.vol_ratio > 1.0
