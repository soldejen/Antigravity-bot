"""Hard risk rails: 0.05 SOL gas reserve, $40 equity floor kill switch, profit sweep, and VaR/ES."""

from __future__ import annotations

import logging
import math
from typing import Any, Dict, List, Optional, Sequence

import qtmath as qm

from antigravity_bot.config import ALL_TOKENS, BotSettings, USDC_TOKEN
from antigravity_bot.models import (
    PortfolioSnapshot,
    RebalanceOrder,
    RiskEvaluation,
    RotationDecision,
    utc_now_iso,
)

logger = logging.getLogger(__name__)


def build_portfolio_snapshot(
    balances: Dict[str, float],
    prices_usd: Dict[str, float],
    gas_reserve_sol: float,
    timestamp: Optional[str] = None,
) -> PortfolioSnapshot:
    """Compute mark-to-market equity, gas reserve accounting, and deployable weights."""
    ts = timestamp or utc_now_iso()
    norm_balances: Dict[str, float] = {
        sym: max(0.0, float(balances.get(sym, 0.0))) for sym in ALL_TOKENS
    }
    norm_prices: Dict[str, float] = {"USDC": 1.0}
    for sym in ALL_TOKENS:
        if sym == "USDC":
            continue
        norm_prices[sym] = float(prices_usd.get(sym, 0.0))

    values_usd: Dict[str, float] = {
        sym: norm_balances[sym] * norm_prices[sym] for sym in ALL_TOKENS
    }
    total_equity_usd = float(sum(values_usd.values()))

    sol_bal = norm_balances["SOL"]
    reserved_sol = min(sol_bal, gas_reserve_sol)
    reserved_sol_usd = reserved_sol * norm_prices["SOL"]
    deployable_equity_usd = max(0.0, total_equity_usd - reserved_sol_usd)

    deployable_values: Dict[str, float] = {}
    for sym in ALL_TOKENS:
        if sym == "SOL":
            deployable_values[sym] = max(0.0, values_usd[sym] - reserved_sol_usd)
        else:
            deployable_values[sym] = values_usd[sym]

    if deployable_equity_usd > 1e-9:
        deployable_weights = {
            sym: deployable_values[sym] / deployable_equity_usd for sym in ALL_TOKENS
        }
    else:
        deployable_weights = {sym: (1.0 if sym == "USDC" else 0.0) for sym in ALL_TOKENS}

    return PortfolioSnapshot(
        timestamp=ts,
        balances=norm_balances,
        prices_usd=norm_prices,
        values_usd=values_usd,
        total_equity_usd=total_equity_usd,
        reserved_sol=reserved_sol,
        reserved_sol_usd=reserved_sol_usd,
        deployable_equity_usd=deployable_equity_usd,
        deployable_weights=deployable_weights,
    )


class RiskManager:
    """Enforces non-negotiable spot trading safety rails and order planning."""

    def __init__(self, settings: BotSettings) -> None:
        self._settings = settings

    def plan_profit_sweep_usdc(
        self,
        snapshot: PortfolioSnapshot,
        kill_switch_active: bool,
    ) -> float:
        """Return safe USDC amount to sweep to the allowlisted cold wallet (0.0 if none)."""
        s = self._settings
        if not s.profit_sweep_enabled or not s.profit_sweep_address:
            return 0.0
        if kill_switch_active:
            return 0.0
        if snapshot.total_equity_usd < s.profit_sweep_threshold_usd:
            return 0.0

        excess_equity = snapshot.total_equity_usd - s.profit_sweep_retain_usd
        free_usdc = snapshot.balances.get("USDC", 0.0)
        sweep_amount = min(excess_equity, free_usdc)
        if sweep_amount < s.profit_sweep_min_usdc:
            return 0.0

        # Ensure remaining equity strictly stays above retain floor and equity floor
        if snapshot.total_equity_usd - sweep_amount < max(
            s.profit_sweep_retain_usd, s.equity_floor_usd + 1.0
        ):
            return 0.0

        return round(sweep_amount, 6)

    def evaluate_and_plan_orders(
        self,
        snapshot: PortfolioSnapshot,
        decision: Optional[RotationDecision],
        kill_switch_already_active: bool,
        kill_switch_existing_reason: Optional[str] = None,
        equity_history: Sequence[float] = (),
    ) -> RiskEvaluation:
        """Check equity floor kill switch, gas reserve, and plan validated rebalance orders."""
        s = self._settings
        sol_bal = snapshot.balances.get("SOL", 0.0)
        gas_reserve_ok = sol_bal + 1e-9 >= s.gas_reserve_sol

        curve = list(equity_history) + [snapshot.total_equity_usd]
        peak_eq = max(curve) if curve else snapshot.total_equity_usd
        drawdown_from_peak = (
            max(0.0, (peak_eq - snapshot.total_equity_usd) / peak_eq)
            if peak_eq > 0
            else 0.0
        )

        port_ann_vol = decision.portfolio_ann_vol if decision else 0.0
        port_bar_vol = (
            port_ann_vol / math.sqrt(s.periods_per_year) if port_ann_vol > 0 else 0.0
        )
        if port_bar_vol > 0 and snapshot.deployable_equity_usd > 0:
            var_95 = float(
                qm.risk.parametric_var(
                    sigma=port_bar_vol,
                    value=snapshot.deployable_equity_usd,
                    confidence=0.95,
                )
            )
            es_95 = float(
                qm.risk.parametric_es(
                    sigma=port_bar_vol,
                    value=snapshot.deployable_equity_usd,
                    confidence=0.95,
                )
            )
        else:
            var_95, es_95 = 0.0, 0.0

        floor_breached = snapshot.total_equity_usd <= s.equity_floor_usd
        kill_switch_active = kill_switch_already_active or floor_breached
        kill_switch_newly_triggered = floor_breached and not kill_switch_already_active

        if kill_switch_newly_triggered:
            kill_switch_reason = (
                f"Equity floor breached: total_equity_usd=${snapshot.total_equity_usd:.2f} "
                f"<= floor=${s.equity_floor_usd:.2f}"
            )
            logger.critical(kill_switch_reason)
        elif kill_switch_already_active:
            kill_switch_reason = (
                kill_switch_existing_reason or "Kill switch latched from previous cycle"
            )
        else:
            kill_switch_reason = None

        approved: List[RebalanceOrder] = []
        rejected: List[Dict[str, Any]] = []

        if kill_switch_active:
            if s.kill_switch_liquidate_to_usdc:
                unwind_orders, unwind_rejected = self._plan_liquidation_orders(snapshot)
                approved.extend(unwind_orders)
                rejected.extend(unwind_rejected)
            return RiskEvaluation(
                kill_switch_active=True,
                kill_switch_newly_triggered=kill_switch_newly_triggered,
                kill_switch_reason=kill_switch_reason,
                gas_reserve_ok=gas_reserve_ok,
                gas_reserve_sol=sol_bal,
                parametric_var_95_usd=var_95,
                parametric_es_95_usd=es_95,
                drawdown_from_peak=drawdown_from_peak,
                approved_orders=approved,
                rejected_orders=rejected,
            )

        if decision is None:
            return RiskEvaluation(
                kill_switch_active=False,
                kill_switch_newly_triggered=False,
                kill_switch_reason=None,
                gas_reserve_ok=gas_reserve_ok,
                gas_reserve_sol=sol_bal,
                parametric_var_95_usd=var_95,
                parametric_es_95_usd=es_95,
                drawdown_from_peak=drawdown_from_peak,
                approved_orders=[],
                rejected_orders=[],
            )

        sells, buys, plan_rejected = self._plan_rotation_orders(
            snapshot, decision, gas_reserve_ok
        )
        rejected.extend(plan_rejected)

        for order in sells + buys:
            ok, reason = self._validate_order_invariants(order, snapshot)
            if ok:
                approved.append(order)
            else:
                rejected.append(
                    {
                        "side": order.side,
                        "symbol": order.symbol,
                        "estimated_usd": order.estimated_usd,
                        "reason": reason,
                    }
                )

        return RiskEvaluation(
            kill_switch_active=False,
            kill_switch_newly_triggered=False,
            kill_switch_reason=None,
            gas_reserve_ok=gas_reserve_ok,
            gas_reserve_sol=sol_bal,
            parametric_var_95_usd=var_95,
            parametric_es_95_usd=es_95,
            drawdown_from_peak=drawdown_from_peak,
            approved_orders=approved,
            rejected_orders=rejected,
        )

    def _plan_liquidation_orders(
        self, snapshot: PortfolioSnapshot
    ) -> tuple[List[RebalanceOrder], List[Dict[str, Any]]]:
        """Unwind all non-USDC holdings while strictly preserving 0.05 SOL."""
        orders: List[RebalanceOrder] = []
        rejected: List[Dict[str, Any]] = []
        emergency_min_usd = 1.0

        for sym in ALL_TOKENS:
            if sym == "USDC":
                continue
            spec = ALL_TOKENS[sym]
            price = snapshot.prices_usd.get(sym, 0.0)
            if price <= 0:
                continue
            bal = snapshot.balances.get(sym, 0.0)
            sellable = max(0.0, bal - self._settings.gas_reserve_sol) if sym == "SOL" else bal
            usd_val = sellable * price
            if sellable <= 0 or usd_val < emergency_min_usd:
                continue

            raw_amt = spec.to_raw_amount(sellable)
            if raw_amt <= 0:
                continue

            order = RebalanceOrder(
                side="SELL",
                symbol=sym,
                input_symbol=sym,
                output_symbol="USDC",
                input_mint=spec.mint,
                output_mint=USDC_TOKEN.mint,
                input_ui_amount=spec.from_raw_amount(raw_amt),
                input_raw_amount=raw_amt,
                estimated_usd=usd_val,
                reason="KILL_SWITCH_LIQUIDATION",
            )
            ok, reason = self._validate_order_invariants(order, snapshot)
            if ok:
                orders.append(order)
            else:
                rejected.append({"side": "SELL", "symbol": sym, "reason": reason})

        return orders, rejected

    def _plan_rotation_orders(
        self,
        snapshot: PortfolioSnapshot,
        decision: RotationDecision,
        gas_reserve_ok: bool,
    ) -> tuple[List[RebalanceOrder], List[RebalanceOrder], List[Dict[str, Any]]]:
        """Convert target deployable weights into SELL-then-BUY swap orders."""
        s = self._settings
        sells: List[RebalanceOrder] = []
        buys: List[RebalanceOrder] = []
        rejected: List[Dict[str, Any]] = []

        deployable = snapshot.deployable_equity_usd
        if deployable < s.min_trade_usd:
            rejected.append(
                {
                    "side": "ALL",
                    "symbol": "PORTFOLIO",
                    "reason": f"Deployable equity ${deployable:.2f} below min_trade_usd ${s.min_trade_usd:.2f}",
                }
            )
            return sells, buys, rejected

        expected_usdc_from_sells = 0.0

        # Pass 1: SELLs (include any held token even if removed from enabled_symbols)
        for sym in ALL_TOKENS:
            if sym == "USDC":
                continue
            spec = ALL_TOKENS[sym]
            price = snapshot.prices_usd.get(sym, 0.0)
            if price <= 0:
                continue
            current_w = snapshot.deployable_weights.get(sym, 0.0)
            target_w = decision.target_weights.get(sym, 0.0)
            delta_w = target_w - current_w

            if delta_w >= 0:
                continue

            if target_w > 0.0 and abs(delta_w) < s.rebalance_drift_threshold:
                continue

            sell_usd = abs(delta_w) * deployable
            min_threshold = s.min_trade_usd if (sym == "SOL" or target_w > 0.0) else 1.0
            if sell_usd < min_threshold:
                continue

            bal = snapshot.balances.get(sym, 0.0)
            max_sellable_ui = max(0.0, bal - s.gas_reserve_sol) if sym == "SOL" else bal
            sell_ui = min(max_sellable_ui, sell_usd / price)
            if target_w == 0.0:
                sell_ui = max_sellable_ui

            actual_usd = sell_ui * price
            if sell_ui <= 0 or actual_usd < min_threshold:
                continue

            raw_amt = spec.to_raw_amount(sell_ui)
            if raw_amt <= 0:
                continue

            sells.append(
                RebalanceOrder(
                    side="SELL",
                    symbol=sym,
                    input_symbol=sym,
                    output_symbol="USDC",
                    input_mint=spec.mint,
                    output_mint=USDC_TOKEN.mint,
                    input_ui_amount=spec.from_raw_amount(raw_amt),
                    input_raw_amount=raw_amt,
                    estimated_usd=actual_usd,
                    reason=(
                        f"EXIT_{sym}_TO_USDC"
                        if target_w == 0.0
                        else f"TRIM_{sym}_FROM_{current_w:.0%}_TO_{target_w:.0%}"
                    ),
                )
            )
            expected_usdc_from_sells += actual_usd * 0.99

        if not gas_reserve_ok:
            rejected.append(
                {
                    "side": "BUY",
                    "symbol": "ALL",
                    "reason": (
                        f"SOL balance {snapshot.balances.get('SOL', 0.0):.4f} "
                        f"< gas_reserve_sol {s.gas_reserve_sol:.4f}; blocking new buys"
                    ),
                }
            )
            return sells, buys, rejected

        # Pass 2: BUYs
        available_usdc = snapshot.balances.get("USDC", 0.0) + expected_usdc_from_sells
        remaining_usdc = available_usdc

        buy_candidates = sorted(
            s.tradeable_symbols,
            key=lambda sym: decision.target_weights.get(sym, 0.0),
            reverse=True,
        )
        for sym in buy_candidates:
            spec = ALL_TOKENS[sym]
            current_w = snapshot.deployable_weights.get(sym, 0.0)
            target_w = decision.target_weights.get(sym, 0.0)
            delta_w = target_w - current_w

            if delta_w <= 0:
                continue
            if current_w > 0.0 and delta_w < s.rebalance_drift_threshold:
                continue

            desired_usdc = delta_w * deployable
            spend_usdc = min(desired_usdc, remaining_usdc)
            if spend_usdc < s.min_trade_usd:
                continue

            raw_usdc = USDC_TOKEN.to_raw_amount(spend_usdc)
            if raw_usdc <= 0:
                continue

            ui_usdc = USDC_TOKEN.from_raw_amount(raw_usdc)
            buys.append(
                RebalanceOrder(
                    side="BUY",
                    symbol=sym,
                    input_symbol="USDC",
                    output_symbol=sym,
                    input_mint=USDC_TOKEN.mint,
                    output_mint=spec.mint,
                    input_ui_amount=ui_usdc,
                    input_raw_amount=raw_usdc,
                    estimated_usd=ui_usdc,
                    reason=f"ROTATE_INTO_{sym}_TARGET_{target_w:.0%}",
                )
            )
            remaining_usdc = max(0.0, remaining_usdc - ui_usdc)

        # Direct 1-swap token-to-token rotation optimization:
        # Collapse (SELL A -> USDC) + (BUY USDC -> B) into 1 atomic Jupiter swap (A -> B),
        # saving ~50% on swap fees, gas, and double slippage.
        if s.direct_swap_rotation_enabled and gas_reserve_ok and sells and buys:
            sells, buys = self._collapse_to_direct_rotations(sells, buys, snapshot)

        return sells, buys, rejected

    def _collapse_to_direct_rotations(
        self,
        sells: List[RebalanceOrder],
        buys: List[RebalanceOrder],
        snapshot: PortfolioSnapshot,
    ) -> tuple[List[RebalanceOrder], List[RebalanceOrder]]:
        """Pair overlapping SELL A and BUY B orders into single direct ROTATE A -> B swaps."""
        s = self._settings
        primary_orders: List[RebalanceOrder] = []
        rem_buys: List[RebalanceOrder] = list(buys)
        free_usdc = snapshot.balances.get("USDC", 0.0)

        for sell_ord in sells:
            # Find highest-notional buy of a different token
            match_idx = next(
                (i for i, b in enumerate(rem_buys) if b.symbol != sell_ord.symbol),
                None,
            )
            if match_idx is None:
                primary_orders.append(sell_ord)
                continue

            buy_ord = rem_buys[match_idx]
            overlap_usd = min(sell_ord.estimated_usd, buy_ord.estimated_usd)
            if overlap_usd < s.min_trade_usd:
                primary_orders.append(sell_ord)
                continue

            in_spec = ALL_TOKENS[sell_ord.input_symbol]
            out_spec = ALL_TOKENS[buy_ord.output_symbol]
            in_price = snapshot.prices_usd.get(sell_ord.input_symbol, 0.0)
            if in_price <= 0:
                primary_orders.append(sell_ord)
                continue

            # Determine input amount for the direct A -> B swap
            if sell_ord.estimated_usd <= buy_ord.estimated_usd + 1e-6:
                rot_ui = sell_ord.input_ui_amount
                rot_raw = sell_ord.input_raw_amount
                leftover_sell_ui = 0.0
            else:
                rot_ui = min(sell_ord.input_ui_amount, buy_ord.estimated_usd / in_price)
                rot_raw = in_spec.to_raw_amount(rot_ui)
                rot_ui = in_spec.from_raw_amount(rot_raw)
                leftover_sell_ui = max(0.0, sell_ord.input_ui_amount - rot_ui)

            if rot_raw <= 0:
                primary_orders.append(sell_ord)
                continue

            rot_usd = rot_ui * in_price
            primary_orders.append(
                RebalanceOrder(
                    side="ROTATE",
                    symbol=out_spec.symbol,
                    input_symbol=in_spec.symbol,
                    output_symbol=out_spec.symbol,
                    input_mint=in_spec.mint,
                    output_mint=out_spec.mint,
                    input_ui_amount=rot_ui,
                    input_raw_amount=rot_raw,
                    estimated_usd=rot_usd,
                    reason=f"DIRECT_ROTATE_{in_spec.symbol}_TO_{out_spec.symbol}",
                )
            )

            # Handle any remaining sell portion (A -> USDC)
            leftover_sell_usd = leftover_sell_ui * in_price
            min_sell_rem = s.min_trade_usd if in_spec.symbol == "SOL" else 1.0
            if leftover_sell_ui > 0 and leftover_sell_usd >= min_sell_rem:
                rem_raw = in_spec.to_raw_amount(leftover_sell_ui)
                if rem_raw > 0:
                    primary_orders.append(
                        RebalanceOrder(
                            side="SELL",
                            symbol=in_spec.symbol,
                            input_symbol=in_spec.symbol,
                            output_symbol="USDC",
                            input_mint=in_spec.mint,
                            output_mint=USDC_TOKEN.mint,
                            input_ui_amount=in_spec.from_raw_amount(rem_raw),
                            input_raw_amount=rem_raw,
                            estimated_usd=leftover_sell_usd,
                            reason=sell_ord.reason,
                        )
                    )

            # Handle any remaining buy top-up (USDC -> B) using free USDC only
            rem_buy_usd = min(max(0.0, buy_ord.estimated_usd - rot_usd), free_usdc)
            rem_buys.pop(match_idx)
            if rem_buy_usd >= s.min_trade_usd:
                rem_buy_raw = USDC_TOKEN.to_raw_amount(rem_buy_usd)
                if rem_buy_raw > 0:
                    ui_u = USDC_TOKEN.from_raw_amount(rem_buy_raw)
                    rem_buys.insert(
                        match_idx,
                        RebalanceOrder(
                            side="BUY",
                            symbol=buy_ord.symbol,
                            input_symbol="USDC",
                            output_symbol=buy_ord.symbol,
                            input_mint=USDC_TOKEN.mint,
                            output_mint=buy_ord.output_mint,
                            input_ui_amount=ui_u,
                            input_raw_amount=rem_buy_raw,
                            estimated_usd=ui_u,
                            reason=buy_ord.reason,
                        ),
                    )
                    free_usdc = max(0.0, free_usdc - ui_u)

        return primary_orders, rem_buys

    def _validate_order_invariants(
        self, order: RebalanceOrder, snapshot: PortfolioSnapshot
    ) -> tuple[bool, str]:
        s = self._settings
        if order.input_raw_amount <= 0 or order.input_ui_amount <= 0:
            return False, "Zero or negative order amount"

        if order.input_symbol == "SOL":
            sol_bal = snapshot.balances.get("SOL", 0.0)
            remaining_sol = sol_bal - order.input_ui_amount
            if remaining_sol + 1e-9 < s.gas_reserve_sol:
                return (
                    False,
                    f"Order would breach {s.gas_reserve_sol} SOL gas reserve "
                    f"(balance={sol_bal:.6f}, sell={order.input_ui_amount:.6f})",
                )

        if order.side in ("BUY", "ROTATE") and order.output_symbol not in s.tradeable_symbols:
            return False, f"Output symbol {order.output_symbol} not in allowlisted universe"

        return True, "OK"
