"""Main orchestration engine for a single 4h trading cycle."""

from __future__ import annotations

import logging
import uuid
from typing import List, Optional

from antigravity_bot.config import TRADEABLE_TOKENS, BotSettings
from antigravity_bot.data.ohlcv import MarketDataClient
from antigravity_bot.data.prices import JupiterPriceClient
from antigravity_bot.execution.broker import DryRunBroker, ExecutionBroker, LiveJupiterBroker
from antigravity_bot.execution.jupiter import JupiterSwapClient
from antigravity_bot.execution.solana_wallet import SolanaWalletClient
from antigravity_bot.models import CycleReport, ExecutionResult, utc_now_iso
from antigravity_bot.quant.strategy import RegimeRotationStrategy
from antigravity_bot.risk.manager import RiskManager, build_portfolio_snapshot
from antigravity_bot.storage.state import StateStore

logger = logging.getLogger(__name__)


class BotEngine:
    """Runs an end-to-end 4h cycle: sync -> data -> risk/kill-switch -> quant -> execute -> persist."""

    def __init__(
        self,
        settings: BotSettings,
        market_data: Optional[MarketDataClient] = None,
        price_client: Optional[JupiterPriceClient] = None,
        jupiter_client: Optional[JupiterSwapClient] = None,
        broker: Optional[ExecutionBroker] = None,
        state_store: Optional[StateStore] = None,
    ) -> None:
        self._settings = settings
        self._market_data = market_data or MarketDataClient(
            timeout_seconds=settings.http_timeout_seconds
        )
        self._price_client = price_client or JupiterPriceClient(
            base_url=settings.jupiter_base_url,
            api_key=settings.jupiter_api_key,
            timeout_seconds=settings.http_timeout_seconds,
        )
        self._jupiter = jupiter_client or JupiterSwapClient(
            base_url=settings.jupiter_base_url,
            api_key=settings.jupiter_api_key,
            timeout_seconds=settings.http_timeout_seconds,
            min_request_interval_s=settings.jupiter_min_request_interval_s,
        )
        self._state = state_store or StateStore(
            db_path=settings.state_db_path,
            gcs_bucket=settings.gcs_state_bucket,
            gcs_object=settings.gcs_state_object,
        )
        self._strategy = RegimeRotationStrategy(settings)
        self._risk = RiskManager(settings)
        self._broker_override = broker

    def _build_broker(self) -> ExecutionBroker:
        if self._broker_override is not None:
            return self._broker_override
        if self._settings.dry_run:
            saved = self._state.get_dry_run_balances()
            return DryRunBroker(
                settings=self._settings,
                jupiter=self._jupiter,
                initial_balances=saved,
            )
        assert self._settings.solana_private_key is not None
        wallet = SolanaWalletClient(
            rpc_url=self._settings.solana_rpc_url,
            private_key=self._settings.solana_private_key,
            timeout_seconds=self._settings.http_timeout_seconds,
        )
        return LiveJupiterBroker(
            settings=self._settings,
            jupiter=self._jupiter,
            wallet=wallet,
        )

    def run_cycle(self) -> CycleReport:
        """Execute one complete 4h bar cycle with persistent state sync."""
        cycle_id = f"cyc_{uuid.uuid4().hex[:12]}"
        ts = utc_now_iso()
        logger.info(
            "Starting cycle %s (dry_run=%s, equity_floor=$%.2f, gas_reserve=%.4f SOL)",
            cycle_id,
            self._settings.dry_run,
            self._settings.equity_floor_usd,
            self._settings.gas_reserve_sol,
        )

        # 1. Sync latest state from GCS if configured (stateless Cloud Run Job support)
        self._state.pull_from_gcs()

        # 2. Fetch closed 4h bars + live Jupiter v3 USD spot prices
        bars_by_symbol = self._market_data.fetch_universe_4h_bars(
            tokens=TRADEABLE_TOKENS,
            limit=self._settings.lookback_bars,
        )
        fallback_prices = {sym: bars[-1].close for sym, bars in bars_by_symbol.items()}
        prices_usd = self._price_client.fetch_usd_prices(
            tokens=TRADEABLE_TOKENS,
            fallback_prices=fallback_prices,
        )

        # 3. Load balances and compute mark-to-market portfolio snapshot
        broker = self._build_broker()
        balances_before = broker.get_balances(prices_usd)
        portfolio_before = build_portfolio_snapshot(
            balances=balances_before,
            prices_usd=prices_usd,
            gas_reserve_sol=self._settings.gas_reserve_sol,
            timestamp=ts,
        )

        # 4. Evaluate HMM + GARCH rotation strategy (unless kill switch already tripped or floor breached)
        ks_active, ks_reason, _ = self._state.get_kill_switch_state()
        equity_history = self._state.get_equity_history()

        decision = None
        if not ks_active and portfolio_before.total_equity_usd > self._settings.equity_floor_usd:
            decision = self._strategy.evaluate(bars_by_symbol, timestamp=ts)
            logger.info("Quant decision: %s", decision.regime_summary)
        else:
            logger.warning(
                "Skipping risk-on rotation evaluation (kill_switch_active=%s, equity=$%.2f)",
                ks_active,
                portfolio_before.total_equity_usd,
            )

        # 5. Apply hard risk checks (0.05 SOL reserve, $40 floor kill switch, VaR/ES)
        risk_eval = self._risk.evaluate_and_plan_orders(
            snapshot=portfolio_before,
            decision=decision,
            kill_switch_already_active=ks_active,
            kill_switch_existing_reason=ks_reason,
            equity_history=equity_history,
        )

        # 6. Execute approved orders (SELLs first, then BUYs)
        executions: List[ExecutionResult] = []
        for order in risk_eval.approved_orders:
            logger.info(
                "Executing %s %s: %.6f %s -> %s (~$%.2f) [%s]",
                order.side,
                order.symbol,
                order.input_ui_amount,
                order.input_symbol,
                order.output_symbol,
                order.estimated_usd,
                order.reason,
            )
            result = broker.execute_order(order, prices_usd)
            executions.append(result)
            logger.info(
                "Execution result: status=%s executed=%s in=%.6f out=%.6f router=%s fee=%dbps impact=%.3f%%",
                result.status,
                result.executed,
                result.input_ui_filled,
                result.output_ui_filled,
                result.router,
                result.fee_bps,
                result.price_impact_pct,
            )

        # 7. Snapshot post-trade portfolio & persist state (+ push to GCS if configured)
        balances_after = broker.get_balances(prices_usd)
        portfolio_after = build_portfolio_snapshot(
            balances=balances_after,
            prices_usd=prices_usd,
            gas_reserve_sol=self._settings.gas_reserve_sol,
            timestamp=utc_now_iso(),
        )

        report = CycleReport(
            cycle_id=cycle_id,
            timestamp=ts,
            dry_run=self._settings.dry_run,
            portfolio_before=portfolio_before,
            portfolio_after=portfolio_after,
            decision=decision,
            risk=risk_eval,
            executions=executions,
        )
        self._state.record_cycle(report)
        self._state.push_to_gcs()

        logger.info(
            "Cycle %s complete | equity=$%.2f -> $%.2f | SOL=%.4f (reserve=%.4f) | trades=%d | kill_switch=%s",
            cycle_id,
            portfolio_before.total_equity_usd,
            portfolio_after.total_equity_usd,
            portfolio_after.balances["SOL"],
            portfolio_after.reserved_sol,
            sum(1 for e in executions if e.executed),
            risk_eval.kill_switch_active,
        )
        return report
