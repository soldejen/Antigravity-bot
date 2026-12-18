"""Tests for RiskManager hard safety rails: 0.05 SOL reserve & $40 equity floor kill switch."""

from __future__ import annotations

from antigravity_bot.config import BotSettings
from antigravity_bot.models import RotationDecision
from antigravity_bot.risk.manager import RiskManager, build_portfolio_snapshot

PRICES = {
    "USDC": 1.0,
    "SOL": 100.0,
    "JUP": 0.50,
    "RAY": 2.00,
    "BONK": 0.000002,
}


def _make_decision(weights: dict[str, float], port_vol: float = 0.50) -> RotationDecision:
    return RotationDecision(
        timestamp="2026-12-12T00:00:00+00:00",
        signals={},
        target_weights=weights,
        selected_assets=[k for k, v in weights.items() if k != "USDC" and v > 0],
        portfolio_ann_vol=port_vol,
        ledoit_wolf_shrinkage=0.1,
        regime_summary="TEST",
    )


def test_sol_gas_reserve_never_breached_on_exit() -> None:
    settings = BotSettings(dry_run=True, gas_reserve_sol=0.05, equity_floor_usd=40.0)
    # 0.25 SOL ($25) + $25 USDC = $50 total; 0.05 SOL ($5) reserved, 0.20 SOL ($20) tradeable
    snap = build_portfolio_snapshot(
        balances={"USDC": 25.0, "SOL": 0.25, "JUP": 0.0, "RAY": 0.0, "BONK": 0.0},
        prices_usd=PRICES,
        gas_reserve_sol=0.05,
    )
    assert snap.total_equity_usd == 50.0
    assert snap.reserved_sol == 0.05
    assert snap.deployable_equity_usd == 45.0

    # Target 100% USDC (exit SOL completely)
    decision = _make_decision({"USDC": 1.0, "SOL": 0.0, "JUP": 0.0, "RAY": 0.0, "BONK": 0.0}, 0.0)
    eval_res = RiskManager(settings).evaluate_and_plan_orders(
        snapshot=snap,
        decision=decision,
        kill_switch_already_active=False,
    )
    assert not eval_res.kill_switch_active
    assert len(eval_res.approved_orders) == 1
    sell_order = eval_res.approved_orders[0]
    assert sell_order.side == "SELL"
    assert sell_order.symbol == "SOL"
    assert abs(sell_order.input_ui_amount - 0.20) < 1e-6
    assert snap.balances["SOL"] - sell_order.input_ui_amount >= 0.05 - 1e-9


def test_sol_at_exact_reserve_produces_no_sol_sell() -> None:
    settings = BotSettings(dry_run=True, gas_reserve_sol=0.05)
    snap = build_portfolio_snapshot(
        balances={"USDC": 45.0, "SOL": 0.05, "JUP": 0.0, "RAY": 0.0, "BONK": 0.0},
        prices_usd=PRICES,
        gas_reserve_sol=0.05,
    )
    decision = _make_decision({"USDC": 1.0, "SOL": 0.0, "JUP": 0.0, "RAY": 0.0, "BONK": 0.0}, 0.0)
    eval_res = RiskManager(settings).evaluate_and_plan_orders(
        snapshot=snap,
        decision=decision,
        kill_switch_already_active=False,
    )
    assert eval_res.approved_orders == []


def test_equity_floor_kill_switch_triggers_and_liquidates_preserving_gas() -> None:
    settings = BotSettings(
        dry_run=True,
        gas_reserve_sol=0.05,
        equity_floor_usd=40.0,
        kill_switch_liquidate_to_usdc=True,
    )
    # 0.20 SOL ($20) + 20 JUP ($10) + $9 USDC = $39.00 <= $40.00 floor!
    snap = build_portfolio_snapshot(
        balances={"USDC": 9.0, "SOL": 0.20, "JUP": 20.0, "RAY": 0.0, "BONK": 0.0},
        prices_usd=PRICES,
        gas_reserve_sol=0.05,
    )
    assert snap.total_equity_usd == 39.0

    # Even if strategy tries to buy RAY, kill switch MUST block buys and liquidate SOL(excess) & JUP
    decision = _make_decision({"USDC": 0.0, "SOL": 0.0, "JUP": 0.0, "RAY": 1.0, "BONK": 0.0})
    eval_res = RiskManager(settings).evaluate_and_plan_orders(
        snapshot=snap,
        decision=decision,
        kill_switch_already_active=False,
    )

    assert eval_res.kill_switch_active is True
    assert eval_res.kill_switch_newly_triggered is True
    assert all(o.side == "SELL" for o in eval_res.approved_orders)
    by_sym = {o.symbol: o for o in eval_res.approved_orders}
    assert set(by_sym.keys()) == {"SOL", "JUP"}
    assert abs(by_sym["SOL"].input_ui_amount - 0.15) < 1e-6  # 0.20 - 0.05 gas reserve
    assert abs(by_sym["JUP"].input_ui_amount - 20.0) < 1e-6


def test_latched_kill_switch_stays_active_even_if_equity_recovers() -> None:
    settings = BotSettings(dry_run=True, equity_floor_usd=40.0)
    snap = build_portfolio_snapshot(
        balances={"USDC": 45.0, "SOL": 0.05, "JUP": 0.0, "RAY": 0.0, "BONK": 0.0},
        prices_usd=PRICES,
        gas_reserve_sol=0.05,
    )
    decision = _make_decision({"USDC": 0.1, "SOL": 0.0, "JUP": 0.9, "RAY": 0.0, "BONK": 0.0})
    eval_res = RiskManager(settings).evaluate_and_plan_orders(
        snapshot=snap,
        decision=decision,
        kill_switch_already_active=True,
        kill_switch_existing_reason="Previous floor breach",
    )
    assert eval_res.kill_switch_active is True
    assert eval_res.kill_switch_newly_triggered is False
    assert eval_res.approved_orders == []  # No buys allowed while latched!


def test_low_sol_reserve_blocks_new_buys() -> None:
    settings = BotSettings(dry_run=True, gas_reserve_sol=0.05)
    snap = build_portfolio_snapshot(
        balances={"USDC": 48.0, "SOL": 0.02, "JUP": 0.0, "RAY": 0.0, "BONK": 0.0},
        prices_usd=PRICES,
        gas_reserve_sol=0.05,
    )
    decision = _make_decision({"USDC": 0.1, "SOL": 0.0, "JUP": 0.9, "RAY": 0.0, "BONK": 0.0})
    eval_res = RiskManager(settings).evaluate_and_plan_orders(
        snapshot=snap,
        decision=decision,
        kill_switch_already_active=False,
    )
    assert eval_res.gas_reserve_ok is False
    assert eval_res.approved_orders == []
    assert any("gas_reserve_sol" in r["reason"] for r in eval_res.rejected_orders)


def test_sells_ordered_before_buys_when_direct_swap_disabled() -> None:
    settings = BotSettings(
        dry_run=True,
        gas_reserve_sol=0.05,
        direct_swap_rotation_enabled=False,
    )
    # Holding 80 JUP ($40) + $5 USDC + 0.05 SOL ($5) -> rotate JUP into RAY
    snap = build_portfolio_snapshot(
        balances={"USDC": 5.0, "SOL": 0.05, "JUP": 80.0, "RAY": 0.0, "BONK": 0.0},
        prices_usd=PRICES,
        gas_reserve_sol=0.05,
    )
    decision = _make_decision({"USDC": 0.1, "SOL": 0.0, "JUP": 0.0, "RAY": 0.9, "BONK": 0.0})
    eval_res = RiskManager(settings).evaluate_and_plan_orders(
        snapshot=snap,
        decision=decision,
        kill_switch_already_active=False,
    )
    assert len(eval_res.approved_orders) == 2
    assert eval_res.approved_orders[0].side == "SELL"
    assert eval_res.approved_orders[0].symbol == "JUP"
    assert eval_res.approved_orders[1].side == "BUY"
    assert eval_res.approved_orders[1].symbol == "RAY"
    assert eval_res.parametric_var_95_usd > 0.0
    assert eval_res.parametric_es_95_usd > eval_res.parametric_var_95_usd


def test_direct_swap_collapses_jup_to_ray_into_one_rotate_order() -> None:
    settings = BotSettings(
        dry_run=True,
        gas_reserve_sol=0.05,
        direct_swap_rotation_enabled=True,
    )
    # Holding 80 JUP ($40) + $5 USDC + 0.05 SOL ($5) -> target 90% RAY ($40.50)
    snap = build_portfolio_snapshot(
        balances={"USDC": 5.0, "SOL": 0.05, "JUP": 80.0, "RAY": 0.0, "BONK": 0.0},
        prices_usd=PRICES,
        gas_reserve_sol=0.05,
    )
    decision = _make_decision({"USDC": 0.1, "SOL": 0.0, "JUP": 0.0, "RAY": 0.9, "BONK": 0.0})
    eval_res = RiskManager(settings).evaluate_and_plan_orders(
        snapshot=snap,
        decision=decision,
        kill_switch_already_active=False,
    )
    # Single direct JUP -> RAY swap (remaining $0.50 USDC delta < $5 min_trade_usd)
    assert len(eval_res.approved_orders) == 1
    rot = eval_res.approved_orders[0]
    assert rot.side == "ROTATE"
    assert rot.input_symbol == "JUP"
    assert rot.output_symbol == "RAY"
    assert abs(rot.input_ui_amount - 80.0) < 1e-6


def test_direct_swap_from_sol_still_preserves_gas_reserve() -> None:
    settings = BotSettings(
        dry_run=True,
        gas_reserve_sol=0.05,
        direct_swap_rotation_enabled=True,
    )
    # Holding 0.45 SOL ($45: 0.05 reserved + 0.40 tradeable) + $5 USDC -> rotate to 90% RAY
    snap = build_portfolio_snapshot(
        balances={"USDC": 5.0, "SOL": 0.45, "JUP": 0.0, "RAY": 0.0, "BONK": 0.0},
        prices_usd=PRICES,
        gas_reserve_sol=0.05,
    )
    decision = _make_decision({"USDC": 0.1, "SOL": 0.0, "JUP": 0.0, "RAY": 0.9, "BONK": 0.0})
    eval_res = RiskManager(settings).evaluate_and_plan_orders(
        snapshot=snap,
        decision=decision,
        kill_switch_already_active=False,
    )
    assert len(eval_res.approved_orders) == 1
    rot = eval_res.approved_orders[0]
    assert rot.side == "ROTATE"
    assert rot.input_symbol == "SOL"
    assert rot.output_symbol == "RAY"
    assert abs(rot.input_ui_amount - 0.40) < 1e-6
    assert snap.balances["SOL"] - rot.input_ui_amount >= 0.05 - 1e-9

