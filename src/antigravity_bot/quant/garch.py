"""GARCH(1,1) volatility estimation and multi-step forecasting via qtmath.time_series."""

from __future__ import annotations

import math

import numpy as np
import qtmath as qm
from scipy.optimize import minimize

from antigravity_bot.config import BARS_PER_YEAR_4H
from antigravity_bot.models import GARCHVolatilityResult


def fit_garch_11(
    symbol: str,
    returns: np.ndarray,
    horizon: int = 6,
    periods_per_year: int = BARS_PER_YEAR_4H,
) -> GARCHVolatilityResult:
    """Fit a stationary GARCH(1,1) model using ``qtmath.time_series.garch_neg_loglik``.

    Returns are demeaned and scaled by 100 during MLE optimization for numerical
    conditioning, then rescaled back into raw decimal log-return units before
    computing ``garch_variance_path``, ``garch_forecast``, and ``annualize_vol``.
    """
    r = np.asarray(returns, dtype=float)
    r = r[np.isfinite(r)]
    if r.size < 20:
        raise ValueError(f"{symbol}: need at least 20 return observations for GARCH (got {r.size})")

    resid = r - float(np.mean(r))
    sample_var = float(np.var(resid, ddof=1))
    if sample_var <= 1e-14:
        tiny_vol = 1e-6
        ann = float(qm.time_series.annualize_vol(tiny_vol, periods=periods_per_year))
        return GARCHVolatilityResult(
            symbol=symbol,
            omega=1e-12,
            alpha=0.05,
            beta=0.90,
            persistence=0.95,
            current_bar_vol=tiny_vol,
            forecast_1bar_vol=tiny_vol,
            forecast_horizon_vol=tiny_vol,
            long_run_bar_vol=tiny_vol,
            annualized_vol=ann,
            vol_ratio=1.0,
            converged=False,
        )

    # Scale to percentage returns so omega is O(0.1..10) instead of O(1e-6)
    scale = 100.0
    r_scaled = resid * scale
    var_scaled = float(np.var(r_scaled))

    # Fallback RiskMetrics-like stationary baseline
    fallback_alpha = 0.07
    fallback_beta = 0.90
    fallback_omega_scaled = max(1e-6, var_scaled * (1.0 - fallback_alpha - fallback_beta))

    x0 = np.array([fallback_omega_scaled, fallback_alpha, fallback_beta], dtype=float)
    bounds = [
        (1e-6, max(10.0, var_scaled * 5.0)),
        (0.01, 0.35),
        (0.50, 0.97),
    ]
    constraints = (
        {"type": "ineq", "fun": lambda p: 0.985 - (p[1] + p[2])},
    )

    def objective(params: np.ndarray) -> float:
        omega_s, alpha_s, beta_s = float(params[0]), float(params[1]), float(params[2])
        if omega_s <= 0 or alpha_s < 0 or beta_s < 0 or (alpha_s + beta_s) >= 0.995:
            return 1e12
        try:
            val = qm.time_series.garch_neg_loglik((omega_s, alpha_s, beta_s), r_scaled)
            return val if math.isfinite(val) else 1e12
        except ValueError:
            return 1e12

    res = minimize(
        objective,
        x0,
        method="SLSQP",
        bounds=bounds,
        constraints=constraints,
        options={"maxiter": 200, "ftol": 1e-7},
    )

    converged = bool(
        res.success
        and np.all(np.isfinite(res.x))
        and res.x[0] > 0
        and (res.x[1] + res.x[2]) < 0.99
    )

    if converged:
        omega_scaled, alpha, beta = float(res.x[0]), float(res.x[1]), float(res.x[2])
    else:
        omega_scaled, alpha, beta = fallback_omega_scaled, fallback_alpha, fallback_beta

    # Convert omega back from percentage^2 to decimal^2
    omega = omega_scaled / (scale**2)
    persistence = alpha + beta

    var_path = qm.time_series.garch_variance_path(
        resid,
        omega=omega,
        alpha=alpha,
        beta=beta,
        init_var=sample_var,
    )
    current_var = float(var_path[-1])
    next_var = float(
        qm.time_series.garch_next_variance(
            omega=omega,
            alpha=alpha,
            beta=beta,
            eps_prev=float(resid[-1]),
            var_prev=current_var,
        )
    )
    forecast_vars = qm.time_series.garch_forecast(
        omega=omega,
        alpha=alpha,
        beta=beta,
        var_now=next_var,
        horizon=max(1, horizon),
    )
    long_run_var = float(qm.time_series.garch_long_run_variance(omega, alpha, beta))

    current_bar_vol = math.sqrt(max(current_var, 1e-14))
    forecast_1bar_vol = math.sqrt(max(float(forecast_vars[0]), 1e-14))
    forecast_horizon_vol = math.sqrt(max(float(np.mean(forecast_vars)), 1e-14))
    long_run_bar_vol = math.sqrt(max(long_run_var, 1e-14))
    annualized_vol = float(
        qm.time_series.annualize_vol(forecast_horizon_vol, periods=periods_per_year)
    )
    vol_ratio = forecast_horizon_vol / long_run_bar_vol if long_run_bar_vol > 0 else 1.0

    return GARCHVolatilityResult(
        symbol=symbol,
        omega=omega,
        alpha=alpha,
        beta=beta,
        persistence=persistence,
        current_bar_vol=current_bar_vol,
        forecast_1bar_vol=forecast_1bar_vol,
        forecast_horizon_vol=forecast_horizon_vol,
        long_run_bar_vol=long_run_bar_vol,
        annualized_vol=annualized_vol,
        vol_ratio=vol_ratio,
        converged=converged,
    )
