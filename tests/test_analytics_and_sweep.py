"""Tests for PnL/trade analytics, profit auto-sweep, WIF/TROLL, and GeckoTerminal OHLCV."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from antigravity_bot.analytics import compute_dashboard_metrics
from antigravity_bot.config import ALL_TOKENS, BotSettings
from antigravity_bot.data.ohlcv import MarketDataClient
from antigravity_bot.execution.broker import DryRunBroker
from antigravity_bot.execution.jupiter import JupiterSwapClient
from antigravity_bot.models import (
    CycleReport,
    ExecutionResult,
    RebalanceOrder,
    RiskEvaluation,
    SweepResult,
)
from antigravity_bot.risk.manager import RiskManager, build_portfolio_snapshot
from antigravity_bot.storage.state import StateStore

VALID_SOL_DEST = "So11111111111111111111111111111111111111112"


def test_geckoterminal_ohlcv_parses_troll_and_drops_forming_bar() -> None:
    now_s = 1_800_000_000
    closed_1 = now_s - 8 * 3600
    closed_2 = now_s - 4 * 3600
    forming = now_s - 1800  # closes in the future -> must be dropped

    payload = {
        "data": {
            "attributes": {
                "ohlcv_list": [
                    [forming, 0.021, 0.022, 0.020, 0.0215, 5000.0],
                    [closed_2, 0.020, 0.021, 0.019, 0.0205, 9000.0],
                    [closed_1, 0.019, 0.020, 0.018, 0.0200, 8000.0],
                ]
            }
        }
    }

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    client = MarketDataClient(client=httpx.Client(transport=httpx.MockTransport(handler)))
    bars = client.fetch_4h_bars(ALL_TOKENS["TROLL"], limit=2, now_ms=now_s * 1000)
    assert len(bars) == 2
    assert bars[0].open_time_ms == closed_1 * 1000
    assert bars[1].open_time_ms == closed_2 * 1000


def test_profit_sweep_planning_and_allowlist_enforcement() -> None:
    # Reject invalid destination address
    with pytest.raises(ValueError):
        BotSettings(
            dry_run=True,
            profit_sweep_enabled=True,
            profit_sweep_address="not-a-valid-solana-pubkey",
        )

    settings = BotSettings(
        dry_run=True,
        profit_sweep_enabled=True,
        profit_sweep_threshold_usd=100.0,
        profit_sweep_retain_usd=50.0,
        profit_sweep_min_usdc=10.0,
        profit_sweep_address=VALID_SOL_DEST,
        gas_reserve_sol=0.05,
    )
    prices = {"USDC": 1.0, "SOL": 100.0, "JUP": 0.5, "RAY": 1.0, "BONK": 2e-6, "WIF": 0.15, "TROLL": 0.02}
    # $120 USDC + 0.05 SOL ($5) = $125 equity -> sweep $75 USDC (retain $50)
    snap = build_portfolio_snapshot(
        balances={"USDC": 120.0, "SOL": 0.05},
        prices_usd=prices,
        gas_reserve_sol=0.05,
    )
    rm = RiskManager(settings)
    amt = rm.plan_profit_sweep_usdc(snap, kill_switch_active=False)
    assert abs(amt - 75.0) < 1e-6
    assert rm.plan_profit_sweep_usdc(snap, kill_switch_active=True) == 0.0

    # DryRunBroker sweeps only to allowlisted address
    jup = JupiterSwapClient(min_request_interval_s=0.0)
    broker = DryRunBroker(settings, jup, initial_balances={"USDC": 120.0, "SOL": 0.05})
    bad = broker.sweep_usdc(75.0, "11111111111111111111111111111111")
    assert bad.executed is False
    assert bad.status == "REJECTED_NOT_ALLOWLISTED"

    ok = broker.sweep_usdc(75.0, VALID_SOL_DEST)
    assert ok.executed is True
    assert abs(broker.get_balances(prices)["USDC"] - 45.0) < 1e-6


def test_analytics_computes_fifo_median_gain_loss_win_rate_and_pnl_windows(
    tmp_path: Path,
) -> None:
    db_file = str(tmp_path / "analytics.db")
    store = StateStore(db_path=db_file)
    settings = BotSettings(
        dry_run=True,
        state_db_path=db_file,
        enabled_symbols="SOL,JUP,RAY,BONK,WIF,TROLL",
    )
    prices = {"USDC": 1.0, "SOL": 100.0, "JUP": 0.5, "RAY": 1.0, "BONK": 2e-6, "WIF": 0.20, "TROLL": 0.02}
    now = datetime.now(timezone.utc)
    t1 = (now - timedelta(hours=30)).isoformat()
    t2 = (now - timedelta(hours=12)).isoformat()
    t3 = (now - timedelta(minutes=15)).isoformat()

    # Cycle 1: Buy 200 WIF for $40 USDC
    b1_before = build_portfolio_snapshot({"USDC": 45.0, "SOL": 0.05}, prices, 0.05, t1)
    b1_after = build_portfolio_snapshot({"USDC": 5.0, "SOL": 0.05, "WIF": 200.0}, prices, 0.05, t1)
    buy_wif = ExecutionResult(
        order=RebalanceOrder("BUY", "WIF", "USDC", "WIF", "u", "w", 40.0, 40_000_000, 40.0, "BUY"),
        executed=True, dry_run=True, status="DRY_RUN_FILLED",
        input_ui_filled=40.0, output_ui_filled=200.0, effective_price_usd=0.20,
        fee_bps=10, price_impact_pct=0.05, router="metis",
    )
    risk_ok = RiskEvaluation(False, False, None, True, 0.05, 0.5, 0.7, 0.0, [], [])
    store.record_cycle(CycleReport("c1", t1, True, b1_before, b1_after, None, risk_ok, [buy_wif]))

    # Cycle 2: Sell 200 WIF for $50 USDC (+$10 gain, +25%) and Buy 2000 TROLL for $40 USDC
    b2_before = build_portfolio_snapshot({"USDC": 5.0, "SOL": 0.05, "WIF": 200.0}, {**prices, "WIF": 0.25}, 0.05, t2)
    b2_after = build_portfolio_snapshot({"USDC": 15.0, "SOL": 0.05, "TROLL": 2000.0}, prices, 0.05, t2)
    sell_wif = ExecutionResult(
        order=RebalanceOrder("SELL", "WIF", "WIF", "USDC", "w", "u", 200.0, 200_000_000, 50.0, "EXIT"),
        executed=True, dry_run=True, status="DRY_RUN_FILLED",
        input_ui_filled=200.0, output_ui_filled=50.0, effective_price_usd=0.25,
        fee_bps=10, price_impact_pct=0.05, router="metis",
    )
    buy_troll = ExecutionResult(
        order=RebalanceOrder("BUY", "TROLL", "USDC", "TROLL", "u", "t", 40.0, 40_000_000, 40.0, "BUY"),
        executed=True, dry_run=True, status="DRY_RUN_FILLED",
        input_ui_filled=40.0, output_ui_filled=2000.0, effective_price_usd=0.02,
        fee_bps=10, price_impact_pct=0.08, router="metis",
    )
    store.record_cycle(CycleReport("c2", t2, True, b2_before, b2_after, None, risk_ok, [sell_wif, buy_troll]))

    # Cycle 3: Sell 2000 TROLL for $36 USDC (-$4 loss, -10%) + simulated $5 profit sweep
    b3_before = build_portfolio_snapshot({"USDC": 15.0, "SOL": 0.05, "TROLL": 2000.0}, {**prices, "TROLL": 0.018}, 0.05, t3)
    b3_after = build_portfolio_snapshot({"USDC": 46.0, "SOL": 0.05}, prices, 0.05, t3)
    sell_troll = ExecutionResult(
        order=RebalanceOrder("SELL", "TROLL", "TROLL", "USDC", "t", "u", 2000.0, 2_000_000_000, 36.0, "EXIT"),
        executed=True, dry_run=True, status="DRY_RUN_FILLED",
        input_ui_filled=2000.0, output_ui_filled=36.0, effective_price_usd=0.018,
        fee_bps=10, price_impact_pct=0.08, router="metis",
    )
    sweep = SweepResult(True, True, 5.0, VALID_SOL_DEST, "DRY_RUN_SWEPT", "DRY_RUN_SWEEP")
    store.record_cycle(CycleReport("c3", t3, True, b3_before, b3_after, None, risk_ok, [sell_troll], sweep=sweep))

    metrics = compute_dashboard_metrics(store, settings, fetch_live_prices=False)
    assert metrics["health"]["status"] == "HEALTHY"
    assert metrics["portfolio"]["current_equity_usd"] == 51.0
    assert metrics["portfolio"]["cumulative_swept_usdc"] == 5.0
    assert metrics["portfolio"]["total_wealth_usd"] == 56.0  # +$6 total profit ($10 - $4)
    assert metrics["pnl"]["all_time"]["pnl_usd"] == 6.0

    ts = metrics["trade_stats"]
    assert ts["closed_round_trips"] == 2
    assert ts["win_rate_pct"] == 50.0
    assert ts["median_gain_usd"] == 10.0
    assert ts["median_gain_pct"] == 25.0
    assert ts["median_loss_usd"] == -4.0
    assert ts["median_loss_pct"] == -10.0
    assert ts["profit_factor"] == 2.5


def test_fifo_analytics_handles_direct_rotate_swaps(tmp_path: Path) -> None:
    db_file = str(tmp_path / "rotate_fifo.db")
    store = StateStore(db_path=db_file)
    settings = BotSettings(dry_run=True, state_db_path=db_file)
    prices = {"USDC": 1.0, "SOL": 100.0, "JUP": 0.5, "RAY": 1.0, "BONK": 2e-6, "WIF": 0.20, "TROLL": 0.02}
    now = datetime.now(timezone.utc)
    t1 = (now - timedelta(hours=6)).isoformat()
    t2 = (now - timedelta(hours=3)).isoformat()
    t3 = (now - timedelta(minutes=10)).isoformat()
    risk_ok = RiskEvaluation(False, False, None, True, 0.05, 0.5, 0.7, 0.0, [], [])

    # 1. BUY 200 WIF for $40 USDC
    s1 = build_portfolio_snapshot({"USDC": 5.0, "SOL": 0.05, "WIF": 200.0}, prices, 0.05, t1)
    ex1 = ExecutionResult(
        order=RebalanceOrder("BUY", "WIF", "USDC", "WIF", "u", "w", 40.0, 40_000_000, 40.0, "BUY"),
        executed=True, dry_run=True, status="DRY_RUN_FILLED",
        input_ui_filled=40.0, output_ui_filled=200.0, effective_price_usd=0.20,
        fee_bps=10, price_impact_pct=0.05, router="metis",
    )
    store.record_cycle(CycleReport("r1", t1, True, s1, s1, None, risk_ok, [ex1]))

    # 2. DIRECT ROTATE 200 WIF (now $48) -> 48 RAY ($1.00 each) => closes WIF for +$8 (+20%)
    s2 = build_portfolio_snapshot({"USDC": 5.0, "SOL": 0.05, "RAY": 48.0}, prices, 0.05, t2)
    ex2 = ExecutionResult(
        order=RebalanceOrder("ROTATE", "RAY", "WIF", "RAY", "w", "r", 200.0, 200_000_000, 48.0, "DIRECT_ROTATE_WIF_TO_RAY"),
        executed=True, dry_run=True, status="DRY_RUN_FILLED",
        input_ui_filled=200.0, output_ui_filled=48.0, effective_price_usd=1.00,
        fee_bps=10, price_impact_pct=0.05, router="jupiterz",
    )
    store.record_cycle(CycleReport("r2", t2, True, s2, s2, None, risk_ok, [ex2]))

    # 3. SELL 48 RAY -> $52.80 USDC => closes RAY for +$4.80 (+10%)
    s3 = build_portfolio_snapshot({"USDC": 57.80, "SOL": 0.05}, prices, 0.05, t3)
    ex3 = ExecutionResult(
        order=RebalanceOrder("SELL", "RAY", "RAY", "USDC", "r", "u", 48.0, 48_000_000, 52.80, "EXIT"),
        executed=True, dry_run=True, status="DRY_RUN_FILLED",
        input_ui_filled=48.0, output_ui_filled=52.80, effective_price_usd=1.10,
        fee_bps=10, price_impact_pct=0.05, router="metis",
    )
    store.record_cycle(CycleReport("r3", t3, True, s3, s3, None, risk_ok, [ex3]))

    m = compute_dashboard_metrics(store, settings, fetch_live_prices=False)
    ts = m["trade_stats"]
    assert ts["closed_round_trips"] == 2
    assert ts["win_rate_pct"] == 100.0
    assert abs(ts["realized_pnl_usd"] - 12.8) < 1e-4


def test_deposit_adjusted_pnl_excludes_external_topup_from_gains(tmp_path: Path) -> None:
    db_file = str(tmp_path / "deposit_pnl.db")
    store = StateStore(db_path=db_file)
    settings = BotSettings(dry_run=True, state_db_path=db_file)
    prices = {"USDC": 1.0, "SOL": 100.0, "JUP": 0.5, "RAY": 1.0, "BONK": 2e-6, "WIF": 0.20, "TROLL": 0.02}
    now = datetime.now(timezone.utc)
    t1 = (now - timedelta(hours=2)).isoformat()
    t2 = (now - timedelta(minutes=15)).isoformat()
    risk_ok = RiskEvaluation(False, False, None, True, 0.05, 0.5, 0.7, 0.0, [], [])

    # Cycle 1: Wallet starts at $50 ($45 USDC + 0.05 SOL), buys 40 RAY ($40)
    s1_before = build_portfolio_snapshot({"USDC": 45.0, "SOL": 0.05}, prices, 0.05, t1)
    s1_after = build_portfolio_snapshot({"USDC": 5.0, "SOL": 0.05, "RAY": 40.0}, prices, 0.05, t1)
    buy1 = ExecutionResult(
        order=RebalanceOrder("BUY", "RAY", "USDC", "RAY", "u", "r", 40.0, 40_000_000, 40.0, "BUY"),
        executed=True, dry_run=True, status="DRY_RUN_FILLED",
        input_ui_filled=40.0, output_ui_filled=40.0, effective_price_usd=1.0,
        fee_bps=10, price_impact_pct=0.05, router="metis",
    )
    store.record_cycle(CycleReport("d1", t1, True, s1_before, s1_after, None, risk_ok, [buy1]))

    # User deposits +$450 USDC externally before Cycle 2; RAY stays at $1.00; bot buys 425 RAY ($425)
    # After deposit + buy: USDC = 5 + 450 - 425 = 30, RAY = 40 + 425 = 465, SOL = 0.05 ($5) => $500 total
    s2_before = build_portfolio_snapshot({"USDC": 455.0, "SOL": 0.05, "RAY": 40.0}, prices, 0.05, t2)
    s2_after = build_portfolio_snapshot({"USDC": 30.0, "SOL": 0.05, "RAY": 465.0}, prices, 0.05, t2)
    buy2 = ExecutionResult(
        order=RebalanceOrder("BUY", "RAY", "USDC", "RAY", "u", "r", 425.0, 425_000_000, 425.0, "BUY"),
        executed=True, dry_run=True, status="DRY_RUN_FILLED",
        input_ui_filled=425.0, output_ui_filled=425.0, effective_price_usd=1.0,
        fee_bps=10, price_impact_pct=0.05, router="metis",
    )
    store.record_cycle(CycleReport("d2", t2, True, s2_before, s2_after, None, risk_ok, [buy2]))

    metrics = compute_dashboard_metrics(store, settings, fetch_live_prices=False)
    assert metrics["portfolio"]["current_equity_usd"] == 500.0
    assert metrics["portfolio"]["net_external_deposits_usd"] == 450.0
    assert metrics["portfolio"]["net_invested_capital_usd"] == 500.0
    # True trading PnL is $0.00 (0.0%), NOT +$450 (+900%)!
    assert abs(metrics["pnl"]["all_time"]["pnl_usd"]) < 1e-4
    assert abs(metrics["pnl"]["all_time"]["pnl_pct"]) < 1e-2
    assert abs(metrics["pnl"]["24h"]["pnl_usd"]) < 1e-4
    assert abs(metrics["pnl"]["24h"]["pnl_pct"]) < 1e-2


