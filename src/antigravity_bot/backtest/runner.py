"""Walk-forward out-of-sample backtester for the $50 HMM + GARCH spot rotation bot."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Dict, List, Sequence

import numpy as np
import qtmath as qm

from antigravity_bot.config import BARS_PER_YEAR_4H, BotSettings
from antigravity_bot.models import OHLCVBar
from antigravity_bot.quant.strategy import RegimeRotationStrategy
from antigravity_bot.risk.manager import RiskManager, build_portfolio_snapshot


@dataclass(frozen=True)
class BacktestResult:
    """Performance and qtmath risk report for a walk-forward 4h backtest."""

    bars_evaluated: int
    initial_equity_usd: float
    final_equity_usd: float
    total_return_pct: float
    annualized_sharpe: float
    deflated_sharpe_prob: float
    max_drawdown_pct: float
    parametric_var_95_usd: float
    parametric_es_95_usd: float
    total_trades: int
    kill_switch_triggered: bool
    kill_switch_bar: int | None
    final_sol_balance: float
    equity_curve: List[float]

    def to_dict(self) -> Dict[str, object]:
        d = asdict(self)
        # Keep serialized output concise by summarizing equity_curve endpoints
        d["equity_curve_points"] = len(self.equity_curve)
        del d["equity_curve"]
        return d


def run_walk_forward_backtest(
    bars_by_symbol: Dict[str, Sequence[OHLCVBar]],
    settings: BotSettings,
    warmup_bars: int = 120,
    rebalance_every_n_bars: int = 1,
    fee_bps: float = 20.0,
    n_strategy_trials: int = 4,
) -> BacktestResult:
    """Simulate the full bot causally over historical 4h bars with no look-ahead.

    At each evaluation step ``t >= warmup_bars``:
    - Only bars ``0..t`` (inclusive) are visible to ``RegimeRotationStrategy``.
    - Enforces exact ``0.05 SOL`` gas reserve and ``$40.00`` equity floor kill switch.
    - Applies ``fee_bps`` one-way cost on simulated spot swaps.
    - Computes ``qtmath.risk`` Sharpe, Max Drawdown, VaR, ES, and ``deflated_sharpe_ratio``.
    """
    symbols = list(settings.tradeable_symbols)
    min_bars = min(len(bars_by_symbol[sym]) for sym in symbols)
    if min_bars <= warmup_bars + 5:
        raise ValueError(
            f"Need more than {warmup_bars + 5} aligned 4h bars for backtest (got {min_bars})"
        )

    aligned: Dict[str, List[OHLCVBar]] = {
        sym: list(bars_by_symbol[sym][-min_bars:]) for sym in symbols
    }

    strategy = RegimeRotationStrategy(settings)
    risk_mgr = RiskManager(settings)

    # Initialize $50 spot wallet with 0.05 SOL gas reserve + remaining in USDC
    init_prices = {"USDC": 1.0, **{sym: aligned[sym][warmup_bars].close for sym in symbols}}
    reserve_sol = settings.gas_reserve_sol
    usdc_init = max(0.0, settings.initial_capital_usd - reserve_sol * init_prices["SOL"])
    balances: Dict[str, float] = {
        "USDC": usdc_init,
        "SOL": reserve_sol,
        "JUP": 0.0,
        "RAY": 0.0,
        "BONK": 0.0,
    }

    equity_curve: List[float] = []
    kill_switch_active = False
    kill_switch_reason: str | None = None
    kill_switch_bar: int | None = None
    total_trades = 0
    cost_mult = 1.0 - (fee_bps / 10_000.0)

    for t in range(warmup_bars, min_bars):
        prices = {"USDC": 1.0, **{sym: aligned[sym][t].close for sym in symbols}}
        snapshot = build_portfolio_snapshot(
            balances=balances,
            prices_usd=prices,
            gas_reserve_sol=settings.gas_reserve_sol,
        )
        equity_curve.append(snapshot.total_equity_usd)

        # Evaluate strategy only on rebalance cadence (and skip if kill switch already latched)
        should_eval = ((t - warmup_bars) % max(1, rebalance_every_n_bars) == 0)
        decision = None
        if should_eval and not kill_switch_active and snapshot.total_equity_usd > settings.equity_floor_usd:
            window = {sym: aligned[sym][: t + 1] for sym in symbols}
            decision = strategy.evaluate(window)

        risk_eval = risk_mgr.evaluate_and_plan_orders(
            snapshot=snapshot,
            decision=decision,
            kill_switch_already_active=kill_switch_active,
            kill_switch_existing_reason=kill_switch_reason,
            equity_history=equity_curve[:-1],
        )

        if risk_eval.kill_switch_newly_triggered:
            kill_switch_active = True
            kill_switch_reason = risk_eval.kill_switch_reason
            kill_switch_bar = t - warmup_bars

        for order in risk_eval.approved_orders:
            in_sym = order.input_symbol
            out_sym = order.output_symbol
            avail = balances[in_sym]
            if in_sym == "SOL":
                avail = max(0.0, avail - settings.gas_reserve_sol)
            in_amt = min(order.input_ui_amount, avail)
            if in_amt <= 0:
                continue
            in_usd = in_amt * prices[in_sym]
            out_amt = (in_usd * cost_mult) / prices[out_sym]
            balances[in_sym] = max(0.0, balances[in_sym] - in_amt)
            balances[out_sym] += out_amt
            total_trades += 1

    eq = np.asarray(equity_curve, dtype=float)
    bar_rets = qm.time_series.simple_returns(eq) if eq.size >= 2 else np.array([0.0])
    std_ret = float(np.std(bar_rets, ddof=1)) if bar_rets.size > 1 else 0.0

    if std_ret > 1e-12:
        sr_bar = float(qm.risk.sharpe_ratio(bar_rets, rf=0.0))
        ann_sharpe = float(qm.risk.annualize_sharpe(sr_bar, periods_per_year=BARS_PER_YEAR_4H))
        dsr_prob = float(
            qm.research.deflated_sharpe_ratio(
                sr=sr_bar,
                n_trials=max(1, n_strategy_trials),
                sr_std=max(0.05, abs(sr_bar) * 0.5),
                n_obs=int(bar_rets.size),
            )
        )
        var_95 = float(qm.risk.parametric_var(sigma=std_ret, value=float(eq[-1]), confidence=0.95))
        es_95 = float(qm.risk.parametric_es(sigma=std_ret, value=float(eq[-1]), confidence=0.95))
    else:
        ann_sharpe, dsr_prob, var_95, es_95 = 0.0, 0.5, 0.0, 0.0

    mdd = float(qm.risk.max_drawdown(eq)) if eq.size >= 2 else 0.0
    total_ret_pct = ((float(eq[-1]) / float(eq[0])) - 1.0) * 100.0 if eq[0] > 0 else 0.0

    return BacktestResult(
        bars_evaluated=int(eq.size),
        initial_equity_usd=float(eq[0]),
        final_equity_usd=float(eq[-1]),
        total_return_pct=total_ret_pct,
        annualized_sharpe=ann_sharpe,
        deflated_sharpe_prob=dsr_prob,
        max_drawdown_pct=mdd * 100.0,
        parametric_var_95_usd=var_95,
        parametric_es_95_usd=es_95,
        total_trades=total_trades,
        kill_switch_triggered=kill_switch_active,
        kill_switch_bar=kill_switch_bar,
        final_sol_balance=float(balances["SOL"]),
        equity_curve=[float(x) for x in eq],
    )
