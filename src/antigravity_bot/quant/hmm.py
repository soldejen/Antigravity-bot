"""Causal Gaussian HMM regime detector powered by qtmath.research."""

from __future__ import annotations

import numpy as np
import qtmath as qm

from antigravity_bot.models import HMMRegimeResult


def fit_and_filter_hmm(
    symbol: str,
    returns: np.ndarray,
    n_states: int = 2,
    n_iter: int = 100,
    seed: int = 42,
    bull_threshold: float = 0.55,
) -> HMMRegimeResult:
    """Fit a Gaussian HMM on historical 4h log returns and run causal forward filtering.

    Important:
    - Uses ``qtmath.research.fit_gaussian_hmm`` (which sorts states by mean ascending,
      so state ``-1`` is the highest-mean / bull regime and state ``0`` is the bear regime).
    - Computes filtered state probabilities ``P(s_t | r_1..r_t)`` via
      ``qtmath.research.hmm_filter`` (strictly causal — no smoothing / Viterbi look-ahead).
    """
    r = np.asarray(returns, dtype=float)
    r = r[np.isfinite(r)]
    if r.size < 20:
        raise ValueError(f"{symbol}: need at least 20 return observations for HMM (got {r.size})")

    # Guard against completely flat series (std == 0)
    if float(np.std(r)) < 1e-12:
        uniform = [1.0 / n_states] * n_states
        return HMMRegimeResult(
            symbol=symbol,
            n_states=n_states,
            bull_prob=0.5,
            bear_prob=0.5,
            state_probs=uniform,
            state_means=[0.0] * n_states,
            state_stds=[1e-6] * n_states,
            stationary_bull_prob=0.5,
            expected_bull_duration_bars=1.0,
            log_likelihood=0.0,
            regime_label="BEAR",
        )

    P, means, stds, log_lik = qm.research.fit_gaussian_hmm(
        r,
        n_states=n_states,
        n_iter=n_iter,
        seed=seed,
    )
    filtered = qm.research.hmm_filter(r, P, means, stds)
    latest_probs = filtered[-1]

    stationary = qm.research.stationary_distribution(P)
    durations = qm.research.expected_duration(P)

    bull_idx = n_states - 1
    bear_idx = 0
    bull_prob = float(latest_probs[bull_idx])
    bear_prob = float(latest_probs[bear_idx])

    # Require bull state to actually have strictly positive (or higher-than-bear) mean
    regime_label = (
        "BULL"
        if (bull_prob >= bull_threshold and float(means[bull_idx]) > float(means[bear_idx]))
        else "BEAR"
    )

    return HMMRegimeResult(
        symbol=symbol,
        n_states=n_states,
        bull_prob=bull_prob,
        bear_prob=bear_prob,
        state_probs=[float(p) for p in latest_probs],
        state_means=[float(m) for m in means],
        state_stds=[float(s) for s in stds],
        stationary_bull_prob=float(stationary[bull_idx]),
        expected_bull_duration_bars=float(durations[bull_idx]),
        log_likelihood=float(log_lik),
        regime_label=regime_label,
    )
