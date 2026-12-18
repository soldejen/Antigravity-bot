"""Performance, PnL window (1h/4h/24h/7d/30d/all-time), and trade statistics analytics."""

from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

import numpy as np
import qtmath as qm

from antigravity_bot.config import ALL_TOKENS, BotSettings
from antigravity_bot.data.prices import JupiterPriceClient
from antigravity_bot.storage.state import StateStore

FILLED_STATUSES = {"CONFIRMED", "DRY_RUN_FILLED"}


def _parse_iso(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _compute_fifo_round_trips(trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Match executed BUY and SELL fills per token using FIFO lots to compute realized PnL."""
    # Each lot: [remaining_token_qty, entry_cost_usd_per_token, entry_timestamp]
    open_lots: Dict[str, Deque[List[Any]]] = {}
    closed: List[Dict[str, Any]] = []

    def _close_lots(sym: str, qty_in: float, proceeds_per_tok: float, ts: str) -> None:
        lots = open_lots.setdefault(sym, deque())
        qty_to_close = qty_in
        matched_cost_usd = 0.0
        matched_proceeds_usd = 0.0
        entry_ts = ts
        while qty_to_close > 1e-12 and lots:
            lot = lots[0]
            take = min(qty_to_close, float(lot[0]))
            matched_cost_usd += take * float(lot[1])
            matched_proceeds_usd += take * proceeds_per_tok
            entry_ts = str(lot[2])
            lot[0] = float(lot[0]) - take
            qty_to_close -= take
            if lot[0] <= 1e-12:
                lots.popleft()
        if matched_cost_usd > 0:
            pnl_usd = matched_proceeds_usd - matched_cost_usd
            pnl_pct = (pnl_usd / matched_cost_usd) * 100.0
            closed.append(
                {
                    "symbol": sym,
                    "entry_timestamp": entry_ts,
                    "exit_timestamp": ts,
                    "cost_usd": round(matched_cost_usd, 4),
                    "proceeds_usd": round(matched_proceeds_usd, 4),
                    "pnl_usd": round(pnl_usd, 4),
                    "pnl_pct": round(pnl_pct, 3),
                }
            )

    for tr in trades:
        if tr.get("status") not in FILLED_STATUSES:
            continue
        sym = str(tr.get("symbol", ""))
        in_sym = str(tr.get("input_symbol", ""))
        out_sym = str(tr.get("output_symbol", ""))
        side = str(tr.get("side", "")).upper()
        in_ui = float(tr.get("input_ui", 0.0))
        out_ui = float(tr.get("output_ui", 0.0))
        eff_px = float(tr.get("effective_price_usd", 0.0))
        ts = str(tr.get("timestamp", ""))

        if side == "BUY" and out_ui > 0 and in_ui > 0:
            cost_per_token = in_ui / out_ui
            open_lots.setdefault(sym, deque()).append([out_ui, cost_per_token, ts])
        elif side == "SELL" and in_ui > 0 and out_ui > 0:
            _close_lots(sym, in_ui, out_ui / in_ui, ts)
        elif side == "ROTATE" and in_ui > 0 and out_ui > 0 and eff_px > 0:
            notional_usd = out_ui * eff_px
            if in_sym and in_sym != "USDC":
                _close_lots(in_sym, in_ui, notional_usd / in_ui, ts)
            if out_sym and out_sym != "USDC":
                open_lots.setdefault(out_sym, deque()).append([out_ui, eff_px, ts])
    return closed


def _summarize_round_trips(round_trips: List[Dict[str, Any]], all_trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    filled = [t for t in all_trades if t.get("status") in FILLED_STATUSES]
    gains_usd = [rt["pnl_usd"] for rt in round_trips if rt["pnl_usd"] > 0]
    losses_usd = [rt["pnl_usd"] for rt in round_trips if rt["pnl_usd"] < 0]
    gains_pct = [rt["pnl_pct"] for rt in round_trips if rt["pnl_usd"] > 0]
    losses_pct = [rt["pnl_pct"] for rt in round_trips if rt["pnl_usd"] < 0]

    total_closed = len(round_trips)
    win_rate = (len(gains_usd) / total_closed * 100.0) if total_closed > 0 else None
    gross_profit = sum(gains_usd)
    gross_loss = abs(sum(losses_usd))
    profit_factor = (
        round(gross_profit / gross_loss, 3)
        if gross_loss > 0
        else (float("inf") if gross_profit > 0 else None)
    )
    if profit_factor == float("inf"):
        profit_factor = None

    est_fees_usd = 0.0
    for tr in filled:
        fee_bps = float(tr.get("fee_bps", 0))
        side = str(tr.get("side", "")).upper()
        if side == "BUY":
            notional = float(tr.get("input_ui", 0.0))
        elif side == "ROTATE":
            notional = float(tr.get("output_ui", 0.0)) * float(tr.get("effective_price_usd", 0.0))
        else:
            notional = float(tr.get("output_ui", 0.0))
        est_fees_usd += notional * (fee_bps / 10_000.0)

    return {
        "total_executed_trades": len(filled),
        "closed_round_trips": total_closed,
        "winning_trades": len(gains_usd),
        "losing_trades": len(losses_usd),
        "win_rate_pct": round(win_rate, 2) if win_rate is not None else None,
        "median_gain_usd": round(statistics.median(gains_usd), 4) if gains_usd else None,
        "median_gain_pct": round(statistics.median(gains_pct), 2) if gains_pct else None,
        "median_loss_usd": round(statistics.median(losses_usd), 4) if losses_usd else None,
        "median_loss_pct": round(statistics.median(losses_pct), 2) if losses_pct else None,
        "avg_gain_usd": round(statistics.mean(gains_usd), 4) if gains_usd else None,
        "avg_loss_usd": round(statistics.mean(losses_usd), 4) if losses_usd else None,
        "best_trade_pct": round(max((rt["pnl_pct"] for rt in round_trips), default=0.0), 2)
        if round_trips
        else None,
        "worst_trade_pct": round(min((rt["pnl_pct"] for rt in round_trips), default=0.0), 2)
        if round_trips
        else None,
        "profit_factor": profit_factor,
        "realized_pnl_usd": round(sum(rt["pnl_usd"] for rt in round_trips), 4),
        "estimated_fees_usd": round(est_fees_usd, 4),
    }


def _compute_signal_diagnostics(cycles: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Summarize historical RISK_ON/RISK_OFF frequency and per-token filter blockers."""
    risk_on = sum(1 for c in cycles if "RISK_ON" in str(c.get("regime_summary", "")))
    by_sym_blockers: Dict[str, Counter] = defaultdict(Counter)
    above_ema: Counter = Counter()
    eligible: Counter = Counter()
    seen: Counter = Counter()

    for cyc in cycles:
        raw_sigs = cyc.get("signals_json")
        if not raw_sigs:
            continue
        try:
            sigs = json.loads(raw_sigs)
        except json.JSONDecodeError:
            continue
        if not isinstance(sigs, dict):
            continue
        for sym, s in sigs.items():
            if not isinstance(s, dict):
                continue
            seen[sym] += 1
            if s.get("above_macro_ema"):
                above_ema[sym] += 1
            if s.get("eligible"):
                eligible[sym] += 1
                by_sym_blockers[sym]["ELIGIBLE"] += 1
            else:
                reason = str(s.get("rejection_reason") or "Unknown")
                bucket = reason.split(":")[0].split("(")[0].strip()
                if bucket.startswith("HMM bull_prob"):
                    bucket = "HMM bull_prob < threshold"
                elif bucket.startswith("Expected edge"):
                    bucket = "Expected edge <= cost hurdle"
                elif bucket.startswith("GARCH ann_vol"):
                    bucket = "GARCH vol > cap"
                by_sym_blockers[sym][bucket] += 1

    per_token: Dict[str, Any] = {}
    for sym in sorted(seen.keys()):
        per_token[sym] = {
            "cycles_evaluated": seen[sym],
            "above_macro_ema_count": above_ema[sym],
            "eligible_count": eligible[sym],
            "blockers": dict(by_sym_blockers[sym].most_common(5)),
        }

    return {
        "total_cycles": len(cycles),
        "risk_on_cycles": risk_on,
        "risk_off_cycles": len(cycles) - risk_on,
        "per_token": per_token,
    }


def _window_pnl(
    now_dt: datetime,
    current_total_wealth: float,
    series: List[Tuple[datetime, float]],
    hours: int,
) -> Dict[str, Any]:
    if not series:
        return {"pnl_usd": 0.0, "pnl_pct": 0.0, "baseline_usd": current_total_wealth}

    cutoff = now_dt - timedelta(hours=hours)
    # Pick latest snapshot at or before cutoff; otherwise earliest available snapshot
    candidates = [val for ts, val in series if ts <= cutoff]
    baseline = candidates[-1] if candidates else series[0][1]
    pnl_usd = current_total_wealth - baseline
    pnl_pct = (pnl_usd / baseline * 100.0) if baseline > 0 else 0.0
    return {
        "pnl_usd": round(pnl_usd, 4),
        "pnl_pct": round(pnl_pct, 2),
        "baseline_usd": round(baseline, 4),
    }


def compute_dashboard_metrics(
    store: StateStore,
    settings: BotSettings,
    fetch_live_prices: bool = True,
    price_client: Optional[JupiterPriceClient] = None,
) -> Dict[str, Any]:
    """Build complete health, PnL window, trade statistics, and regime analytics report."""
    now_dt = datetime.now(timezone.utc)
    cycles = store.get_cycles(limit=5000)
    trades = store.get_trades(limit=2000)
    sweeps = store.get_sweeps(limit=500)
    ks_active, ks_reason, ks_ts = store.get_kill_switch_state()

    # Build cumulative swept USDC timeline so profit sweeps never look like losses
    confirmed_sweeps = [
        (_parse_iso(sw["timestamp"]), float(sw["amount_usdc"]))
        for sw in sweeps
        if sw.get("status") in {"CONFIRMED", "DRY_RUN_SWEPT"}
    ]
    total_swept_usdc = sum(amt for _, amt in confirmed_sweeps)

    def _swept_up_to(dt: datetime) -> float:
        return sum(amt for s_dt, amt in confirmed_sweeps if s_dt <= dt)

    latest_cycle = cycles[-1] if cycles else None
    latest_balances: Dict[str, float] = {}
    if latest_cycle:
        latest_balances = json.loads(latest_cycle.get("balances_after_json", "{}"))
    elif store.get_dry_run_balances():
        latest_balances = store.get_dry_run_balances() or {}

    live_prices: Dict[str, float] = {"USDC": 1.0}
    live_mark_equity: Optional[float] = None
    if fetch_live_prices and latest_balances:
        held_or_active = [
            ALL_TOKENS[sym]
            for sym in ALL_TOKENS
            if sym != "USDC"
            and (sym in settings.tradeable_symbols or latest_balances.get(sym, 0.0) > 0)
        ]
        try:
            client = price_client or JupiterPriceClient(
                base_url=settings.jupiter_base_url,
                api_key=settings.jupiter_api_key,
                timeout_seconds=10.0,
            )
            live_prices = client.fetch_usd_prices(
                tokens=held_or_active,
                fallback_prices={t.symbol: 0.0 for t in held_or_active},
            )
            live_mark_equity = sum(
                float(latest_balances.get(sym, 0.0)) * float(live_prices.get(sym, 0.0))
                for sym in ALL_TOKENS
            )
        except Exception:
            live_mark_equity = None

    last_equity = (
        float(latest_cycle["equity_after_usd"])
        if latest_cycle
        else settings.initial_capital_usd
    )
    current_equity = (
        live_mark_equity
        if (live_mark_equity is not None and live_mark_equity > 0)
        else last_equity
    )
    current_total_wealth = current_equity + total_swept_usdc

    wealth_series: List[Tuple[datetime, float]] = []
    equity_curve_points: List[Dict[str, Any]] = []
    for cyc in cycles:
        c_dt = _parse_iso(cyc["timestamp"])
        eq_val = float(cyc["equity_after_usd"])
        tot_w = eq_val + _swept_up_to(c_dt)
        wealth_series.append((c_dt, tot_w))
        equity_curve_points.append(
            {
                "timestamp": cyc["timestamp"],
                "equity_usd": round(eq_val, 4),
                "total_wealth_usd": round(tot_w, 4),
                "regime_summary": cyc["regime_summary"],
            }
        )

    # Risk & Sharpe over recorded cycles
    wealth_arr = np.array([w for _, w in wealth_series], dtype=float)
    if wealth_arr.size >= 2:
        mdd_pct = float(qm.risk.max_drawdown(wealth_arr)) * 100.0
        rets = qm.time_series.simple_returns(wealth_arr)
        std_r = float(np.std(rets, ddof=1)) if rets.size > 1 else 0.0
        if std_r > 1e-12:
            sr_bar = float(qm.risk.sharpe_ratio(rets, rf=0.0))
            ann_sharpe = float(
                qm.risk.annualize_sharpe(sr_bar, periods_per_year=settings.periods_per_year)
            )
        else:
            ann_sharpe = 0.0
    else:
        mdd_pct = 0.0
        ann_sharpe = 0.0

    # Health evaluation
    last_ts = latest_cycle["timestamp"] if latest_cycle else None
    minutes_since_last = (
        round((now_dt - _parse_iso(last_ts)).total_seconds() / 60.0, 1)
        if last_ts
        else None
    )
    sol_bal = float(latest_balances.get("SOL", 0.0))
    gas_ok = sol_bal + 1e-9 >= settings.gas_reserve_sol

    max_expected_gap_min = (settings.cycle_interval_seconds / 60.0) + 45.0
    if ks_active:
        health_status = "KILL_SWITCH"
    elif last_ts is None:
        health_status = "NO_DATA"
    elif minutes_since_last is not None and minutes_since_last > max_expected_gap_min:
        health_status = "STALE"
    elif not gas_ok:
        health_status = "LOW_GAS"
    else:
        health_status = "HEALTHY"

    round_trips = _compute_fifo_round_trips(trades)
    trade_stats = _summarize_round_trips(round_trips, trades)

    initial_wealth = (
        float(cycles[0]["equity_before_usd"]) if cycles else settings.initial_capital_usd
    )
    all_time_pnl = current_total_wealth - initial_wealth
    all_time_pct = (all_time_pnl / initial_wealth * 100.0) if initial_wealth > 0 else 0.0

    latest_signals: Dict[str, Any] = {}
    latest_weights: Dict[str, float] = {}
    if latest_cycle:
        try:
            latest_signals = json.loads(latest_cycle.get("signals_json", "{}") or "{}")
            latest_weights = json.loads(latest_cycle.get("target_weights_json", "{}") or "{}")
        except json.JSONDecodeError:
            pass

    effective_dry_run = (
        bool(latest_cycle["dry_run"]) if latest_cycle is not None else settings.dry_run
    )

    return {
        "generated_at": now_dt.isoformat(),
        "config": {
            "dry_run": effective_dry_run,
            "strategy_profile": settings.strategy_profile,
            "bar_interval": settings.bar_interval,
            "cycle_interval_seconds": settings.cycle_interval_seconds,
            "enabled_symbols": list(settings.tradeable_symbols),
            "equity_floor_usd": settings.equity_floor_usd,
            "gas_reserve_sol": settings.gas_reserve_sol,
            "profit_sweep_enabled": settings.profit_sweep_enabled,
            "profit_sweep_threshold_usd": settings.profit_sweep_threshold_usd,
        },
        "health": {
            "status": health_status,
            "last_cycle_id": latest_cycle["cycle_id"] if latest_cycle else None,
            "last_cycle_at": last_ts,
            "minutes_since_last_cycle": minutes_since_last,
            "total_cycles": len(cycles),
            "kill_switch_active": ks_active,
            "kill_switch_reason": ks_reason,
            "kill_switch_triggered_at": ks_ts,
            "sol_balance": round(sol_bal, 6),
            "gas_reserve_sol": settings.gas_reserve_sol,
            "gas_reserve_ok": gas_ok,
        },
        "portfolio": {
            "current_equity_usd": round(current_equity, 4),
            "last_cycle_equity_usd": round(last_equity, 4),
            "cumulative_swept_usdc": round(total_swept_usdc, 4),
            "total_wealth_usd": round(current_total_wealth, 4),
            "balances": latest_balances,
            "live_prices_usd": live_prices,
            "target_weights": latest_weights,
            "regime_summary": latest_cycle["regime_summary"] if latest_cycle else "N/A",
        },
        "pnl": {
            "1h": _window_pnl(now_dt, current_total_wealth, wealth_series, hours=1),
            "4h": _window_pnl(now_dt, current_total_wealth, wealth_series, hours=4),
            "24h": _window_pnl(now_dt, current_total_wealth, wealth_series, hours=24),
            "7d": _window_pnl(now_dt, current_total_wealth, wealth_series, hours=24 * 7),
            "30d": _window_pnl(now_dt, current_total_wealth, wealth_series, hours=24 * 30),
            "all_time": {
                "pnl_usd": round(all_time_pnl, 4),
                "pnl_pct": round(all_time_pct, 2),
                "baseline_usd": round(initial_wealth, 4),
            },
        },
        "risk": {
            "max_drawdown_pct": round(mdd_pct, 2),
            "current_drawdown_pct": round(
                float(latest_cycle["drawdown_from_peak"]) * 100.0, 2
            )
            if latest_cycle
            else 0.0,
            "annualized_sharpe": round(ann_sharpe, 3),
            "var_95_usd": round(float(latest_cycle["var_95_usd"]), 4) if latest_cycle else 0.0,
            "es_95_usd": round(float(latest_cycle["es_95_usd"]), 4) if latest_cycle else 0.0,
        },
        "trade_stats": trade_stats,
        "diagnostics": _compute_signal_diagnostics(cycles),
        "latest_signals": latest_signals,
        "equity_curve": equity_curve_points[-1000:],
        "recent_trades": list(reversed(trades[-50:])),
        "recent_round_trips": list(reversed(round_trips[-50:])),
        "recent_sweeps": list(reversed(sweeps[-20:])),
    }
