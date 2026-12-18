"""Execution brokers: DryRunBroker (real Jupiter quotes + paper ledger) and LiveJupiterBroker."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Dict, Optional

from antigravity_bot.config import ALL_TOKENS, BotSettings
from antigravity_bot.execution.jupiter import JupiterSwapClient, JupiterSwapError
from antigravity_bot.execution.solana_wallet import SolanaWalletClient
from antigravity_bot.models import ExecutionResult, RebalanceOrder, SwapQuote, SweepResult

logger = logging.getLogger(__name__)


class ExecutionBroker(ABC):
    """Abstract interface for fetching balances, executing swaps, and sweeping USDC profits."""

    @abstractmethod
    def get_balances(self, prices_usd: Dict[str, float]) -> Dict[str, float]:
        """Return current UI balances for all allowlisted tokens."""

    @abstractmethod
    def execute_order(
        self, order: RebalanceOrder, prices_usd: Dict[str, float]
    ) -> ExecutionResult:
        """Execute a validated RebalanceOrder and return an ExecutionResult."""

    @abstractmethod
    def sweep_usdc(self, amount_usdc: float, destination: str) -> SweepResult:
        """Transfer excess free USDC profits strictly to the allowlisted destination address."""


class DryRunBroker(ExecutionBroker):
    """Simulates swaps & sweeps using live Jupiter quotes without signing or spending funds."""

    def __init__(
        self,
        settings: BotSettings,
        jupiter: JupiterSwapClient,
        initial_balances: Optional[Dict[str, float]] = None,
    ) -> None:
        self._settings = settings
        self._jupiter = jupiter
        if initial_balances is not None:
            merged = {sym: 0.0 for sym in ALL_TOKENS}
            merged.update({k: float(v) for k, v in initial_balances.items() if k in ALL_TOKENS})
            self._balances: Optional[Dict[str, float]] = merged
        else:
            self._balances = None

    def _ensure_initialized(self, prices_usd: Dict[str, float]) -> Dict[str, float]:
        if self._balances is None:
            sol_price = prices_usd["SOL"]
            reserve_sol = self._settings.gas_reserve_sol
            reserve_usd = reserve_sol * sol_price
            usdc_start = max(0.0, self._settings.initial_capital_usd - reserve_usd)
            self._balances = {sym: 0.0 for sym in ALL_TOKENS}
            self._balances["USDC"] = usdc_start
            self._balances["SOL"] = reserve_sol
            logger.info(
                "Initialized dry-run $%.2f paper wallet: %.4f SOL gas reserve ($%.2f) + $%.2f USDC",
                self._settings.initial_capital_usd,
                reserve_sol,
                reserve_usd,
                usdc_start,
            )
        return self._balances

    def get_balances(self, prices_usd: Dict[str, float]) -> Dict[str, float]:
        return dict(self._ensure_initialized(prices_usd))

    def execute_order(
        self, order: RebalanceOrder, prices_usd: Dict[str, float]
    ) -> ExecutionResult:
        balances = self._ensure_initialized(prices_usd)
        in_spec = ALL_TOKENS[order.input_symbol]
        out_spec = ALL_TOKENS[order.output_symbol]

        avail_in = balances.get(order.input_symbol, 0.0)
        if order.input_symbol == "SOL":
            avail_in = max(0.0, avail_in - self._settings.gas_reserve_sol)
        actual_in_ui = min(order.input_ui_amount, avail_in)
        actual_in_raw = in_spec.to_raw_amount(actual_in_ui)
        if actual_in_raw <= 0:
            return ExecutionResult(
                order=order,
                executed=False,
                dry_run=True,
                status="SKIPPED_INSUFFICIENT_BALANCE",
                input_ui_filled=0.0,
                output_ui_filled=0.0,
                effective_price_usd=prices_usd[order.symbol],
                fee_bps=0,
                price_impact_pct=0.0,
                router="dry_run",
                error="Insufficient simulated balance after safety reserve",
            )

        quote: Optional[SwapQuote] = None
        try:
            quote = self._jupiter.get_order(
                input_mint=order.input_mint,
                output_mint=order.output_mint,
                amount_raw=actual_in_raw,
                slippage_bps=self._settings.max_slippage_bps,
                taker=None,
            )
        except Exception as exc:
            logger.warning(
                "Jupiter quote unavailable in dry-run for %s->%s (%s); falling back to mark price + 15bps cost",
                order.input_symbol,
                order.output_symbol,
                exc,
            )

        if quote is not None:
            if quote.price_impact_pct > self._settings.max_price_impact_pct:
                return ExecutionResult(
                    order=order,
                    executed=False,
                    dry_run=True,
                    status="REJECTED_PRICE_IMPACT",
                    input_ui_filled=0.0,
                    output_ui_filled=0.0,
                    effective_price_usd=prices_usd[order.symbol],
                    fee_bps=quote.fee_bps,
                    price_impact_pct=quote.price_impact_pct,
                    router=quote.router,
                    error=(
                        f"Price impact {quote.price_impact_pct:.3f}% exceeds "
                        f"max {self._settings.max_price_impact_pct:.3f}%"
                    ),
                )
            if quote.fee_bps > self._settings.max_fee_bps:
                return ExecutionResult(
                    order=order,
                    executed=False,
                    dry_run=True,
                    status="REJECTED_HIGH_FEE",
                    input_ui_filled=0.0,
                    output_ui_filled=0.0,
                    effective_price_usd=prices_usd[order.symbol],
                    fee_bps=quote.fee_bps,
                    price_impact_pct=quote.price_impact_pct,
                    router=quote.router,
                    error=f"Fee {quote.fee_bps}bps exceeds max {self._settings.max_fee_bps}bps",
                )
            in_ui_filled = in_spec.from_raw_amount(quote.in_amount)
            out_ui_filled = out_spec.from_raw_amount(quote.out_amount)
            fee_bps = quote.fee_bps
            impact_pct = quote.price_impact_pct
            router = quote.router
        else:
            in_ui_filled = in_spec.from_raw_amount(actual_in_raw)
            in_usd = in_ui_filled * prices_usd[order.input_symbol]
            net_usd = in_usd * (1.0 - 0.0015)
            out_ui_filled = net_usd / prices_usd[order.output_symbol]
            fee_bps = 15
            impact_pct = 0.05
            router = "simulated_mark_fallback"

        balances[order.input_symbol] = max(0.0, balances[order.input_symbol] - in_ui_filled)
        balances[order.output_symbol] = balances.get(order.output_symbol, 0.0) + out_ui_filled

        if order.side == "BUY":
            eff_price = in_ui_filled / max(out_ui_filled, 1e-12)
        elif order.side == "ROTATE":
            in_usd_val = in_ui_filled * prices_usd.get(order.input_symbol, 0.0)
            eff_price = in_usd_val / max(out_ui_filled, 1e-12)
        else:
            eff_price = out_ui_filled / max(in_ui_filled, 1e-12)

        return ExecutionResult(
            order=order,
            executed=True,
            dry_run=True,
            status="DRY_RUN_FILLED",
            input_ui_filled=in_ui_filled,
            output_ui_filled=out_ui_filled,
            effective_price_usd=eff_price,
            fee_bps=fee_bps,
            price_impact_pct=impact_pct,
            router=router,
            signature="DRY_RUN_SIMULATED",
        )

    def sweep_usdc(self, amount_usdc: float, destination: str) -> SweepResult:
        if not self._settings.profit_sweep_address or destination != self._settings.profit_sweep_address:
            return SweepResult(
                executed=False,
                dry_run=True,
                amount_usdc=0.0,
                destination=destination,
                status="REJECTED_NOT_ALLOWLISTED",
                error="Destination does not match PROFIT_SWEEP_ADDRESS",
            )
        if self._balances is None or self._balances.get("USDC", 0.0) < amount_usdc:
            return SweepResult(
                executed=False,
                dry_run=True,
                amount_usdc=0.0,
                destination=destination,
                status="SKIPPED_INSUFFICIENT_USDC",
                error="Insufficient free USDC balance for sweep",
            )
        self._balances["USDC"] = max(0.0, self._balances["USDC"] - amount_usdc)
        return SweepResult(
            executed=True,
            dry_run=True,
            amount_usdc=amount_usdc,
            destination=destination,
            status="DRY_RUN_SWEPT",
            signature="DRY_RUN_SWEEP",
        )


class LiveJupiterBroker(ExecutionBroker):
    """Executes real Solana spot swaps via Jupiter Swap API v2 and allowlisted USDC sweeps."""

    def __init__(
        self,
        settings: BotSettings,
        jupiter: JupiterSwapClient,
        wallet: SolanaWalletClient,
    ) -> None:
        self._settings = settings
        self._jupiter = jupiter
        self._wallet = wallet

    def get_balances(self, prices_usd: Dict[str, float]) -> Dict[str, float]:
        return self._wallet.fetch_balances()

    def execute_order(
        self, order: RebalanceOrder, prices_usd: Dict[str, float]
    ) -> ExecutionResult:
        in_spec = ALL_TOKENS[order.input_symbol]
        out_spec = ALL_TOKENS[order.output_symbol]

        try:
            quote = self._jupiter.get_order(
                input_mint=order.input_mint,
                output_mint=order.output_mint,
                amount_raw=order.input_raw_amount,
                slippage_bps=self._settings.max_slippage_bps,
                taker=self._wallet.pubkey,
            )
            if quote.price_impact_pct > self._settings.max_price_impact_pct:
                raise JupiterSwapError(
                    f"Price impact {quote.price_impact_pct:.3f}% > {self._settings.max_price_impact_pct:.3f}%"
                )
            if quote.fee_bps > self._settings.max_fee_bps:
                raise JupiterSwapError(
                    f"Fee {quote.fee_bps}bps > {self._settings.max_fee_bps}bps"
                )
            if not quote.transaction_b64 or not quote.request_id:
                raise JupiterSwapError("Jupiter /order did not return a signable transaction")

            signed_b64 = self._wallet.sign_versioned_transaction_b64(quote.transaction_b64)
            exec_resp = self._jupiter.execute_order(
                signed_transaction_b64=signed_b64,
                request_id=quote.request_id,
                last_valid_block_height=quote.last_valid_block_height,
            )

            in_raw = int(exec_resp.get("totalInputAmount", quote.in_amount))
            out_raw = int(exec_resp.get("totalOutputAmount", quote.out_amount))
            in_ui = in_spec.from_raw_amount(in_raw)
            out_ui = out_spec.from_raw_amount(out_raw)
            if order.side == "BUY":
                eff_price = in_ui / max(out_ui, 1e-12)
            elif order.side == "ROTATE":
                in_usd_val = in_ui * prices_usd.get(order.input_symbol, 0.0)
                eff_price = in_usd_val / max(out_ui, 1e-12)
            else:
                eff_price = out_ui / max(in_ui, 1e-12)
            return ExecutionResult(
                order=order,
                executed=True,
                dry_run=False,
                status="CONFIRMED",
                input_ui_filled=in_ui,
                output_ui_filled=out_ui,
                effective_price_usd=eff_price,
                fee_bps=quote.fee_bps,
                price_impact_pct=quote.price_impact_pct,
                router=quote.router,
                signature=exec_resp.get("signature"),
            )
        except Exception as exc:
            logger.error("Live Jupiter swap failed for %s: %s", order.symbol, exc)
            return ExecutionResult(
                order=order,
                executed=False,
                dry_run=False,
                status="FAILED",
                input_ui_filled=0.0,
                output_ui_filled=0.0,
                effective_price_usd=prices_usd[order.symbol],
                fee_bps=0,
                price_impact_pct=0.0,
                router="jupiter_v2",
                error=str(exc),
            )

    def sweep_usdc(self, amount_usdc: float, destination: str) -> SweepResult:
        try:
            sig = self._wallet.transfer_usdc_to_allowlisted(
                destination_wallet=destination,
                allowlisted_destination=self._settings.profit_sweep_address or "",
                amount_usdc=amount_usdc,
            )
            return SweepResult(
                executed=True,
                dry_run=False,
                amount_usdc=amount_usdc,
                destination=destination,
                status="CONFIRMED",
                signature=sig,
            )
        except Exception as exc:
            logger.error("Live USDC profit sweep failed: %s", exc)
            return SweepResult(
                executed=False,
                dry_run=False,
                amount_usdc=0.0,
                destination=destination,
                status="FAILED",
                error=str(exc),
            )
