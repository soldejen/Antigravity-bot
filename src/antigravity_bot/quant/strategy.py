"""Long-only HMM + GARCH regime rotation strategy powered by qtmath.

Supports two risk/growth profiles:
- ``balanced``: Macro 20-day EMA trend filter + conservative GARCH vol targeting
  to prevent bear-market dead-cat-bounce whipsaws.
- ``aggressive``: Faster momentum/breakout confirmation + higher volatility target
  across high-beta Solana tokens (including WIF and TROLL), while preserving
  causal HMM/GARCH risk sizing and hard equity/gas limits.
"""

from __future__ import annotations

import logging
from typing import Dict, List, Sequence

import numpy as np
import qtmath as qm

from antigravity_bot.config import BotSettings
from antigravity_bot.models import AssetSignal, OHLCVBar, RotationDecision, utc_now_iso
from antigravity_bot.quant.garch import fit_garch_11
from antigravity_bot.quant.hmm import fit_and_filter_hmm

logger = logging.getLogger(__name__)


def _ema(values: np.ndarray, span: int) -> float:
    if values.size == 0:
        return 0.0
    effective_span = max(2, min(int(span), int(values.size)))
    alpha = 2.0 / (effective_span + 1.0)
    ema_val = float(values[0])
    for v in values[1:]:
        ema_val = alpha * float(v) + (1.0 - alpha) * ema_val
    return ema_val


class RegimeRotationStrategy:
    """Long-only spot rotation across allowlisted Solana tokens with USDC safe harbor."""

    def __init__(self, settings: BotSettings) -> None:
        self._settings = settings

    def _effective_params(self) -> dict[str, float]:
        s = self._settings
        if s.strategy_profile == "aggressive":
            return {
                "bull_threshold": min(s.hmm_bull_prob_threshold, 0.52),
                "target_ann_vol": max(s.target_annual_vol, 1.25),
                "max_ann_vol": max(s.max_asset_annual_vol, 3.80),
                "kelly_fraction": max(s.kelly_fraction, 0.55),
                "macro_ema_bars": min(s.macro_ema_bars, 48),  # ~8d on 4h bars
                "cost_hurdle_bps": min(s.estimated_roundtrip_cost_bps, 25.0),
                "allow_breakout_override": 1.0,
            }
        return {
            "bull_threshold": s.hmm_bull_prob_threshold,
            "target_ann_vol": s.target_annual_vol,
            "max_ann_vol": s.max_asset_annual_vol,
            "kelly_fraction": s.kelly_fraction,
            "macro_ema_bars": s.macro_ema_bars,  # ~20d on 4h bars
            "cost_hurdle_bps": s.estimated_roundtrip_cost_bps,
            "allow_breakout_override": 0.0,
        }

    def evaluate(
        self,
        bars_by_symbol: Dict[str, Sequence[OHLCVBar]],
        timestamp: str | None = None,
        current_weights: Dict[str, float] | None = None,
    ) -> RotationDecision:
        ts = timestamp or utc_now_iso()
        params = self._effective_params()
        signals: Dict[str, AssetSignal] = {}
        returns_by_symbol: Dict[str, np.ndarray] = {}

        for symbol in self._settings.tradeable_symbols:
            bars = bars_by_symbol.get(symbol, ())
            if len(bars) < 30:
                raise ValueError(f"{symbol}: need at least 30 closed bars (got {len(bars)})")

            closes = np.array([b.close for b in bars], dtype=float)
            highs = np.array([b.high for b in bars], dtype=float)
            log_ret = qm.time_series.log_returns(closes)
            returns_by_symbol[symbol] = log_ret
            signals[symbol] = self._score_asset(symbol, closes, highs, log_ret, params)

        eligible = sorted(
            [sig for sig in signals.values() if sig.eligible],
            key=lambda sig: sig.composite_score,
            reverse=True,
        )
        winners = eligible[: self._settings.max_positions]

        # Leader-switch buffer (no-trade hysteresis band):
        # If we already hold a primary risk token (>= 25% deployable weight) that is STILL
        # eligible (bullish, above EMA, positive momentum), stay in it unless the #1 challenger
        # beats its score by >= leader_switch_margin (e.g. +25%). Never delays BEAR/USDC exits.
        held_buffer_applied = False
        if (
            current_weights
            and self._settings.leader_switch_margin > 0.0
            and winners
        ):
            incumbent_candidates = [
                (sym, float(current_weights.get(sym, 0.0)))
                for sym in self._settings.tradeable_symbols
                if float(current_weights.get(sym, 0.0)) >= 0.25
                and sym in signals
                and signals[sym].eligible
            ]
            if incumbent_candidates:
                incumbent_sym = max(incumbent_candidates, key=lambda kv: kv[1])[0]
                incumbent_sig = signals[incumbent_sym]
                winner_syms = [w.symbol for w in winners]
                if incumbent_sym not in winner_syms:
                    challenger_sig = winners[0]
                    required_score = incumbent_sig.composite_score * (
                        1.0 + self._settings.leader_switch_margin
                    )
                    if challenger_sig.composite_score < required_score:
                        winners = [incumbent_sig] + [
                            w for w in winners if w.symbol != incumbent_sym
                        ][: max(0, self._settings.max_positions - 1)]
                        held_buffer_applied = True
                        logger.info(
                            "Leader-switch buffer: holding %s (score=%.4f) over %s (score=%.4f, need >=%.4f)",
                            incumbent_sym,
                            incumbent_sig.composite_score,
                            challenger_sig.symbol,
                            challenger_sig.composite_score,
                            required_score,
                        )

        target_weights: Dict[str, float] = {
            "USDC": 0.0,
            **{sym: 0.0 for sym in self._settings.tradeable_symbols},
        }

        if not winners:
            target_weights["USDC"] = 1.0
            selected_assets: List[str] = []
        else:
            selected_assets = [w.symbol for w in winners]
            raw_allocs: Dict[str, float] = {}
            bull_thresh = params["bull_threshold"]
            for w in winners:
                base_cap = min(
                    w.vol_target_weight,
                    max(0.25 if self._settings.strategy_profile == "aggressive" else 0.20, w.kelly_weight),
                    self._settings.max_single_asset_weight,
                )
                conviction = 0.70 + 0.30 * min(
                    1.0,
                    max(0.0, (w.hmm.bull_prob - bull_thresh) / max(1e-6, 1.0 - bull_thresh)),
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

        # Regime-adaptive base: when SOL itself is in a confirmed calm uptrend,
        # park unallocated cushion in SOL instead of idle USDC (up to max_risk_allocation).
        sol_base_active = False
        sol_sig = signals.get("SOL")
        if (
            self._settings.adaptive_sol_base_enabled
            and sol_sig is not None
            and sol_sig.above_macro_ema
            and sol_sig.hmm.bull_prob >= self._settings.adaptive_sol_min_bull_prob
            and sol_sig.momentum_24h > 0.0
            and sol_sig.momentum_72h > 0.0
            and sol_sig.garch.annualized_vol <= self._settings.adaptive_sol_max_ann_vol
        ):
            sol_base_active = True
            current_risk = sum(
                target_weights[sym] for sym in self._settings.tradeable_symbols
            )
            max_sol_add = max(0.0, self._settings.max_risk_allocation - current_risk)
            # Respect SOL's vol-targeted cap so total SOL stays risk-managed
            sol_room = max(
                0.0,
                min(sol_sig.vol_target_weight, self._settings.max_single_asset_weight)
                - target_weights.get("SOL", 0.0),
            )
            add_sol = round(min(max_sol_add, sol_room, target_weights["USDC"]), 6)
            if add_sol >= 0.05:
                target_weights["SOL"] = round(target_weights.get("SOL", 0.0) + add_sol, 6)
                allocated = sum(
                    target_weights[sym] for sym in self._settings.tradeable_symbols
                )
                target_weights["USDC"] = round(max(0.0, 1.0 - allocated), 6)
                if "SOL" not in selected_assets:
                    selected_assets.append("SOL")

        port_ann_vol, lw_shrinkage = self._estimate_portfolio_vol(
            returns_by_symbol, target_weights
        )

        target_port_vol = params["target_ann_vol"]
        if port_ann_vol > target_port_vol * 1.35 and selected_assets:
            scale = (target_port_vol * 1.15) / port_ann_vol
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
            tags = self._settings.strategy_profile
            if sol_base_active:
                tags += "+SOL_BASE"
            if held_buffer_applied:
                tags += "+HOLD_BUFFER"
            regime_summary = (
                f"RISK_ON[{tags}] -> {top} | USDC:{target_weights['USDC']:.0%}"
            )
        else:
            regime_summary = (
                f"RISK_OFF[{self._settings.strategy_profile}] -> 100% USDC "
                "(no asset passed HMM + GARCH + trend filter)"
            )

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
        highs: np.ndarray,
        log_ret: np.ndarray,
        params: dict[str, float],
    ) -> AssetSignal:
        s = self._settings
        periods_per_year = s.periods_per_year
        bars_24h = 24 if s.bar_interval == "1h" else 6
        bars_72h = 72 if s.bar_interval == "1h" else 18

        hmm = fit_and_filter_hmm(
            symbol=symbol,
            returns=log_ret,
            n_states=s.hmm_n_states,
            n_iter=s.hmm_n_iter,
            seed=s.hmm_seed,
            bull_threshold=params["bull_threshold"],
        )
        garch = fit_garch_11(
            symbol=symbol,
            returns=log_ret,
            horizon=s.garch_forecast_horizon,
            periods_per_year=periods_per_year,
        )

        mom_24h = float(np.sum(log_ret[-bars_24h:])) if log_ret.size >= bars_24h else float(np.sum(log_ret))
        mom_72h = float(np.sum(log_ret[-bars_72h:])) if log_ret.size >= bars_72h else float(np.sum(log_ret))

        last_close = float(closes[-1])
        macro_ema = _ema(closes, int(params["macro_ema_bars"]))
        above_macro_ema = last_close >= macro_ema

        # Donchian-style 72h breakout detection for aggressive mode
        prior_window = highs[-(bars_72h + 1) : -1] if highs.size > bars_72h + 1 else highs[:-1]
        prior_high = float(np.max(prior_window)) if prior_window.size > 0 else last_close
        breakout_signal = bool(last_close > prior_high * 0.995 and mom_24h > 0.02)

        hmm_expected_bar = float(
            np.dot(np.asarray(hmm.state_probs), np.asarray(hmm.state_means))
        )
        mom_bar_rate = (
            (0.65 * (mom_24h / bars_24h) + 0.35 * (mom_72h / bars_72h))
            if s.strategy_profile == "aggressive"
            else (0.50 * (mom_24h / bars_24h) + 0.50 * (mom_72h / bars_72h))
        )
        expected_bar_return = (
            (0.35 * hmm_expected_bar + 0.65 * mom_bar_rate)
            if s.strategy_profile == "aggressive"
            else (0.50 * hmm_expected_bar + 0.50 * mom_bar_rate)
        )

        vol_drag_growth_bar = float(
            qm.optimization.volatility_drag_growth(
                expected_bar_return, garch.forecast_horizon_vol
            )
        )

        expected_ann_return = expected_bar_return * periods_per_year
        raw_kelly = float(
            qm.risk.kelly_continuous(
                mu=expected_ann_return,
                rf=0.0,
                sigma=max(garch.annualized_vol, 1e-4),
            )
        )
        kelly_weight = float(
            np.clip(raw_kelly * params["kelly_fraction"], 0.0, s.max_single_asset_weight)
        )

        vol_target_weight = float(
            np.clip(
                params["target_ann_vol"] / max(garch.annualized_vol, 1e-4),
                0.0,
                s.max_single_asset_weight,
            )
        )

        cost_hurdle = params["cost_hurdle_bps"] / 10_000.0
        expected_horizon_edge = expected_bar_return * s.garch_forecast_horizon

        rejection_reason: str | None = None
        if s.use_macro_trend_filter and not above_macro_ema:
            # In aggressive mode, allow a strong fresh breakout to override the macro EMA
            if not (params["allow_breakout_override"] > 0.5 and breakout_signal and mom_72h > 0.0):
                rejection_reason = (
                    f"Below macro EMA({int(params['macro_ema_bars'])}): "
                    f"close={last_close:.6g} < ema={macro_ema:.6g}"
                )
        if rejection_reason is None and hmm.bull_prob < params["bull_threshold"]:
            if not (params["allow_breakout_override"] > 0.5 and breakout_signal and hmm.bull_prob >= 0.45):
                rejection_reason = (
                    f"HMM bull_prob {hmm.bull_prob:.2f} < {params['bull_threshold']:.2f}"
                )
        if rejection_reason is None and garch.annualized_vol > params["max_ann_vol"]:
            rejection_reason = (
                f"GARCH ann_vol {garch.annualized_vol:.2f} > {params['max_ann_vol']:.2f}"
            )
        if rejection_reason is None and (expected_bar_return <= 0.0 or mom_72h <= 0.0):
            rejection_reason = (
                f"Negative drift/momentum (exp_bar={expected_bar_return:.5f}, mom72h={mom_72h:.4f})"
            )
        if rejection_reason is None and expected_horizon_edge <= cost_hurdle:
            rejection_reason = (
                f"Expected edge {expected_horizon_edge * 1e4:.1f}bps <= cost hurdle {params['cost_hurdle_bps']:.1f}bps"
            )

        eligible = rejection_reason is None
        bar_sharpe = expected_bar_return / max(garch.forecast_horizon_vol, 1e-6)
        vol_penalty = 1.0 / (1.0 + max(0.0, garch.vol_ratio - 1.0))
        breakout_boost = 1.25 if (breakout_signal and s.strategy_profile == "aggressive") else 1.0
        composite_score = (
            float(hmm.bull_prob * bar_sharpe * vol_penalty * breakout_boost) if eligible else 0.0
        )

        return AssetSignal(
            symbol=symbol,
            last_close=last_close,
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
            macro_ema=macro_ema,
            above_macro_ema=above_macro_ema,
            breakout_signal=breakout_signal,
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
            qm.time_series.annualize_vol(bar_port_vol, periods=self._settings.periods_per_year)
        )
        return ann_port_vol, float(delta)
