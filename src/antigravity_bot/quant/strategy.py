"""Long-only HMM + GARCH regime rotation strategy powered by qtmath."""

from __future__ import annotations

import logging
from typing import Dict, List, Sequence

import numpy as np
import qtmath as qm

from antigravity_bot.config import BARS_PER_YEAR_4H, BotSettings
from antigravity_bot.models import AssetSignal, OHLCVBar, RotationDecision, utc_now_iso
from antigravity_bot.quant.garch import fit_garch_11
from antigravity_bot.quant.hmm import fit_and_filter_hmm

logger = logging.getLogger(__name__)


class RegimeRotationStrategy:
    """Long-only spot rotation across SOL, JUP, RAY, BONK with USDC safe harbor.

    Pipeline per 4h closed bar:
    1. Compute log returns via ``qtmath.time_series.log_returns``.
    2. Fit Gaussian HMM & run causal forward filter (``qtmath.research.hmm_filter``).
    3. Fit GARCH(1,1) & forecast volatility over the next 24h (``qtmath.time_series.garch_*``).
    4. Combine HMM regime expectation with 24h/72h momentum confirmation and check
       volatility-dragged compound growth via ``qtmath.optimization.volatility_drag_growth``.
    5. Size eligible bull-regime winners using GARCH volatility targeting capped by
       fractional continuous Kelly (``qtmath.risk.kelly_continuous``).
    6. Estimate portfolio annualized volatility via Ledoit-Wolf shrinkage covariance
       (``qtmath.linear_algebra.ledoit_wolf_covariance`` & ``portfolio_volatility``).
    7. Park unallocated capital (or 100% in bear/high-vol regimes) in USDC.
    """

    def __init__(self, settings: BotSettings) -> None:
        self._settings = settings

    def evaluate(
        self,
        bars_by_symbol: Dict[str, Sequence[OHLCVBar]],
        timestamp: str | None = None,
    ) -> RotationDecision:
        ts = timestamp or utc_now_iso()
        signals: Dict[str, AssetSignal] = {}
        returns_by_symbol: Dict[str, np.ndarray] = {}

        for symbol in self._settings.tradeable_symbols:
            bars = bars_by_symbol.get(symbol, ())
            if len(bars) < 30:
                raise ValueError(f"{symbol}: need at least 30 closed 4h bars (got {len(bars)})")

            closes = np.array([b.close for b in bars], dtype=float)
            log_ret = qm.time_series.log_returns(closes)
            returns_by_symbol[symbol] = log_ret
            signals[symbol] = self._score_asset(symbol, closes, log_ret)

        # Rank eligible long-only candidates by composite risk-adjusted regime score
        eligible = sorted(
            [s for s in signals.values() if s.eligible],
            key=lambda s: s.composite_score,
            reverse=True,
        )
        winners = eligible[: self._settings.max_positions]

        target_weights: Dict[str, float] = {
            "USDC": 0.0,
            **{sym: 0.0 for sym in self._settings.tradeable_symbols},
        }

        if not winners:
            target_weights["USDC"] = 1.0
            selected_assets: List[str] = []
        else:
            selected_assets = [w.symbol for w in winners]
            # Weight winners proportionally to score / forecast_vol (inverse-GARCH-vol tilt)
            raw_allocs: Dict[str, float] = {}
            for w in winners:
                # Cap individual asset exposure by min(vol_target_weight, kelly_weight, single_cap)
                base_cap = min(
                    w.vol_target_weight,
                    max(0.20, w.kelly_weight),
                    self._settings.max_single_asset_weight,
                )
                # Scale smoothly by HMM bull conviction (0.55..1.0 -> 0.65..1.0)
                conviction = 0.65 + 0.35 * min(
                    1.0,
                    max(
                        0.0,
                        (w.hmm.bull_prob - self._settings.hmm_bull_prob_threshold)
                        / max(1e-6, 1.0 - self._settings.hmm_bull_prob_threshold),
                    ),
                )
                raw_allocs[w.symbol] = base_cap * conviction

            total_risk = sum(raw_allocs.values())
            max_risk = self._settings.max_risk_allocation
            if total_risk > max_risk and total_risk > 0:
                scale = max_risk / total_risk
                for sym in raw_allocs:
                    raw_allocs[sym] *= scale

            for sym, wgt in raw_allocs.items():
                target_weights[sym] = round(wgt, 6)

            allocated = sum(target_weights[sym] for sym in self._settings.tradeable_symbols)
            target_weights["USDC"] = round(max(0.0, 1.0 - allocated), 6)

        port_ann_vol, lw_shrinkage = self._estimate_portfolio_vol(
            returns_by_symbol, target_weights
        )

        # If portfolio-level annualized vol exceeds target by >35%, de-risk proportionally into USDC
        if port_ann_vol > self._settings.target_annual_vol * 1.35 and selected_assets:
            scale = (self._settings.target_annual_vol * 1.15) / port_ann_vol
            for sym in selected_assets:
                target_weights[sym] = round(target_weights[sym] * scale, 6)
            allocated = sum(target_weights[sym] for sym in self._settings.tradeable_symbols)
            target_weights["USDC"] = round(max(0.0, 1.0 - allocated), 6)
            port_ann_vol, lw_shrinkage = self._estimate_portfolio_vol(
                returns_by_symbol, target_weights
            )

        if selected_assets:
            top = ", ".join(
                f"{sym}:{target_weights[sym]:.0%}(P_bull={signals[sym].hmm.bull_prob:.2f},vol={signals[sym].garch.annualized_vol:.0%})"
                for sym in selected_assets
            )
            regime_summary = f"RISK_ON -> {top} | USDC:{target_weights['USDC']:.0%}"
        else:
            regime_summary = "RISK_OFF -> 100% USDC (no asset passed HMM bull + GARCH vol filter)"

        return RotationDecision(
            timestamp=ts,
            signals=signals,
            target_weights=target_weights,
            selected_assets=selected_assets,
            portfolio_ann_vol=port_ann_vol,
            ledoit_wolf_shrinkage=lw_shrinkage,
            regime_summary=regime_summary,
        )

    def _score_asset(
        self,
        symbol: str,
        closes: np.ndarray,
        log_ret: np.ndarray,
    ) -> AssetSignal:
        s = self._settings
        hmm = fit_and_filter_hmm(
            symbol=symbol,
            returns=log_ret,
            n_states=s.hmm_n_states,
            n_iter=s.hmm_n_iter,
            seed=s.hmm_seed,
            bull_threshold=s.hmm_bull_prob_threshold,
        )
        garch = fit_garch_11(
            symbol=symbol,
            returns=log_ret,
            horizon=s.garch_forecast_horizon,
            periods_per_year=BARS_PER_YEAR_4H,
        )

        # 24h (6 bars) and 72h (18 bars) momentum in log-return terms
        mom_24h = float(np.sum(log_ret[-6:])) if log_ret.size >= 6 else float(np.sum(log_ret))
        mom_72h = float(np.sum(log_ret[-18:])) if log_ret.size >= 18 else float(np.sum(log_ret))

        # HMM expected next-bar return blended with recent realized drift
        hmm_expected_bar = float(
            np.dot(np.asarray(hmm.state_probs), np.asarray(hmm.state_means))
        )
        mom_bar_rate = 0.5 * (mom_24h / 6.0) + 0.5 * (mom_72h / 18.0)
        expected_bar_return = 0.5 * hmm_expected_bar + 0.5 * mom_bar_rate

        # Volatility-dragged compound growth per 4h bar via qtmath.optimization
        vol_drag_growth_bar = float(
            qm.optimization.volatility_drag_growth(
                expected_bar_return, garch.forecast_horizon_vol
            )
        )

        # Fractional continuous Kelly via qtmath.risk (annualized)
        expected_ann_return = expected_bar_return * BARS_PER_YEAR_4H
        raw_kelly = float(
            qm.risk.kelly_continuous(
                mu=expected_ann_return,
                rf=0.0,
                sigma=max(garch.annualized_vol, 1e-4),
            )
        )
        kelly_weight = float(
            np.clip(raw_kelly * s.kelly_fraction, 0.0, s.max_single_asset_weight)
        )

        # GARCH volatility-targeted weight
        vol_target_weight = float(
            np.clip(
                s.target_annual_vol / max(garch.annualized_vol, 1e-4),
                0.0,
                s.max_single_asset_weight,
            )
        )

        # Edge hurdle: expected multi-bar gain over 24h should clear estimated round-trip swap cost
        cost_hurdle = s.estimated_roundtrip_cost_bps / 10_000.0
        expected_24h_edge = expected_bar_return * s.garch_forecast_horizon

        rejection_reason: str | None = None
        if hmm.bull_prob < s.hmm_bull_prob_threshold:
            rejection_reason = (
                f"HMM bull_prob {hmm.bull_prob:.2f} < {s.hmm_bull_prob_threshold:.2f}"
            )
        elif garch.annualized_vol > s.max_asset_annual_vol:
            rejection_reason = (
                f"GARCH ann_vol {garch.annualized_vol:.2f} > {s.max_asset_annual_vol:.2f}"
            )
        elif expected_bar_return <= 0.0 or mom_72h <= 0.0:
            rejection_reason = (
                f"Negative drift/momentum (exp_bar={expected_bar_return:.5f}, mom72h={mom_72h:.4f})"
            )
        elif expected_24h_edge <= cost_hurdle:
            rejection_reason = (
                f"Expected 24h edge {expected_24h_edge * 1e4:.1f}bps <= cost hurdle {s.estimated_roundtrip_cost_bps:.1f}bps"
            )

        eligible = rejection_reason is None
        # Risk-adjusted composite score favoring high HMM bull prob, strong Sharpe-like drift,
        # and calm GARCH volatility relative to long-run equilibrium.
        bar_sharpe = expected_bar_return / max(garch.forecast_horizon_vol, 1e-6)
        vol_penalty = 1.0 / (1.0 + max(0.0, garch.vol_ratio - 1.0))
        composite_score = float(hmm.bull_prob * bar_sharpe * vol_penalty) if eligible else 0.0

        return AssetSignal(
            symbol=symbol,
            last_close=float(closes[-1]),
            hmm=hmm,
            garch=garch,
            momentum_24h=mom_24h,
            momentum_72h=mom_72h,
            expected_bar_return=expected_bar_return,
            vol_drag_growth_bar=vol_drag_growth_bar,
            kelly_weight=kelly_weight,
            vol_target_weight=vol_target_weight,
            composite_score=composite_score,
            eligible=eligible,
            rejection_reason=rejection_reason,
        )

    def _estimate_portfolio_vol(
        self,
        returns_by_symbol: Dict[str, np.ndarray],
        target_weights: Dict[str, float],
    ) -> tuple[float, float]:
        symbols = list(self._settings.tradeable_symbols)
        weights = np.array([target_weights.get(sym, 0.0) for sym in symbols], dtype=float)
        if float(np.sum(np.abs(weights))) <= 1e-9:
            return 0.0, 0.0

        min_len = min(len(returns_by_symbol[sym]) for sym in symbols)
        mat = np.column_stack([returns_by_symbol[sym][-min_len:] for sym in symbols])
        cov_shrunk, delta = qm.linear_algebra.ledoit_wolf_covariance(mat)
        bar_port_vol = float(qm.linear_algebra.portfolio_volatility(weights, cov_shrunk))
        ann_port_vol = float(
            qm.time_series.annualize_vol(bar_port_vol, periods=BARS_PER_YEAR_4H)
        )
        return ann_port_vol, float(delta)
