"""Typed domain models for market data, quant signals, risk, sweeps, and execution."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class OHLCVBar:
    """Single closed OHLCV bar."""

    open_time_ms: int
    close_time_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class HMMRegimeResult:
    """Output from qtmath Gaussian HMM fit + causal forward filter."""

    symbol: str
    n_states: int
    bull_prob: float
    bear_prob: float
    state_probs: List[float]
    state_means: List[float]
    state_stds: List[float]
    stationary_bull_prob: float
    expected_bull_duration_bars: float
    log_likelihood: float
    regime_label: str  # "BULL" or "BEAR"


@dataclass(frozen=True)
class GARCHVolatilityResult:
    """Output from qtmath GARCH(1,1) MLE fit and multi-step forecast."""

    symbol: str
    omega: float
    alpha: float
    beta: float
    persistence: float
    current_bar_vol: float
    forecast_1bar_vol: float
    forecast_horizon_vol: float
    long_run_bar_vol: float
    annualized_vol: float
    vol_ratio: float
    converged: bool


@dataclass(frozen=True)
class AssetSignal:
    """Combined HMM + GARCH + momentum + macro EMA + qtmath Kelly/vol-drag score."""

    symbol: str
    last_close: float
    hmm: HMMRegimeResult
    garch: GARCHVolatilityResult
    momentum_24h: float
    momentum_72h: float
    expected_bar_return: float
    vol_drag_growth_bar: float
    kelly_weight: float
    vol_target_weight: float
    composite_score: float
    eligible: bool
    macro_ema: float = 0.0
    above_macro_ema: bool = True
    breakout_signal: bool = False
    rejection_reason: Optional[str] = None


@dataclass(frozen=True)
class RotationDecision:
    """Target long-only spot weights across deployable capital (excluding 0.05 SOL reserve)."""

    timestamp: str
    signals: Dict[str, AssetSignal]
    target_weights: Dict[str, float]  # includes USDC + tradeable tokens; sums to 1.0
    selected_assets: List[str]
    portfolio_ann_vol: float
    ledoit_wolf_shrinkage: float
    regime_summary: str


@dataclass(frozen=True)
class PortfolioSnapshot:
    """Mark-to-market snapshot of spot wallet balances."""

    timestamp: str
    balances: Dict[str, float]  # UI units for USDC + tradeable tokens
    prices_usd: Dict[str, float]
    values_usd: Dict[str, float]
    total_equity_usd: float
    reserved_sol: float
    reserved_sol_usd: float
    deployable_equity_usd: float
    deployable_weights: Dict[str, float]  # weights over deployable_equity_usd


@dataclass(frozen=True)
class RebalanceOrder:
    """Planned spot swap between a tradeable token and USDC."""

    side: str  # "SELL" or "BUY"
    symbol: str  # risk token symbol (SOL, JUP, RAY, BONK, WIF, TROLL)
    input_symbol: str
    output_symbol: str
    input_mint: str
    output_mint: str
    input_ui_amount: float
    input_raw_amount: int
    estimated_usd: float
    reason: str


@dataclass(frozen=True)
class SwapQuote:
    """Normalized response from Jupiter Swap API v2 /swap/v2/order."""

    input_mint: str
    output_mint: str
    in_amount: int
    out_amount: int
    other_amount_threshold: int
    slippage_bps: int
    price_impact_pct: float
    fee_bps: int
    router: str
    request_id: Optional[str] = None
    transaction_b64: Optional[str] = None
    last_valid_block_height: Optional[str] = None
    in_usd_value: Optional[float] = None
    out_usd_value: Optional[float] = None
    raw_response: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExecutionResult:
    """Outcome of a simulated (dry-run) or live Jupiter swap."""

    order: RebalanceOrder
    executed: bool
    dry_run: bool
    status: str
    input_ui_filled: float
    output_ui_filled: float
    effective_price_usd: float
    fee_bps: int
    price_impact_pct: float
    router: str
    signature: Optional[str] = None
    error: Optional[str] = None


@dataclass(frozen=True)
class SweepResult:
    """Outcome of an allowlisted USDC profit auto-sweep."""

    executed: bool
    dry_run: bool
    amount_usdc: float
    destination: str
    status: str
    signature: Optional[str] = None
    error: Optional[str] = None


@dataclass(frozen=True)
class RiskEvaluation:
    """Output of hard safety checks before execution."""

    kill_switch_active: bool
    kill_switch_newly_triggered: bool
    kill_switch_reason: Optional[str]
    gas_reserve_ok: bool
    gas_reserve_sol: float
    parametric_var_95_usd: float
    parametric_es_95_usd: float
    drawdown_from_peak: float
    approved_orders: List[RebalanceOrder]
    rejected_orders: List[Dict[str, Any]]


@dataclass(frozen=True)
class CycleReport:
    """Complete audit record for a single trading cycle."""

    cycle_id: str
    timestamp: str
    dry_run: bool
    portfolio_before: PortfolioSnapshot
    portfolio_after: PortfolioSnapshot
    decision: Optional[RotationDecision]
    risk: RiskEvaluation
    executions: List[ExecutionResult]
    sweep: Optional[SweepResult] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
