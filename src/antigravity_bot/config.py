"""Configuration, token universe registry, strategy profiles, and hard safety constraints."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Literal, Optional, Tuple

import base58
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


@dataclass(frozen=True)
class TokenSpec:
    """Canonical Solana mainnet SPL token specification and OHLCV mappings."""

    symbol: str
    mint: str
    decimals: int
    binance_symbol: Optional[str] = None
    kraken_pair: Optional[str] = None
    geckoterminal_pool: Optional[str] = None
    is_native_sol: bool = False
    is_quote: bool = False
    is_high_beta: bool = False

    def to_raw_amount(self, ui_amount: float) -> int:
        return max(0, int(round(ui_amount * (10**self.decimals))))

    def from_raw_amount(self, raw_amount: int) -> float:
        return raw_amount / float(10**self.decimals)


USDC_TOKEN = TokenSpec(
    symbol="USDC",
    mint="EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
    decimals=6,
    binance_symbol="USDCUSDT",
    kraken_pair="USDCUSD",
    is_quote=True,
)

TRADEABLE_TOKENS: Tuple[TokenSpec, ...] = (
    TokenSpec(
        symbol="SOL",
        mint="So11111111111111111111111111111111111111112",
        decimals=9,
        binance_symbol="SOLUSDT",
        kraken_pair="SOLUSD",
        is_native_sol=True,
    ),
    TokenSpec(
        symbol="JUP",
        mint="JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN",
        decimals=6,
        binance_symbol="JUPUSDT",
        kraken_pair="JUPUSD",
    ),
    TokenSpec(
        symbol="RAY",
        mint="4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R",
        decimals=6,
        binance_symbol="RAYUSDT",
        kraken_pair="RAYUSD",
    ),
    TokenSpec(
        symbol="BONK",
        mint="DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263",
        decimals=5,
        binance_symbol="BONKUSDT",
        kraken_pair="BONKUSD",
        is_high_beta=True,
    ),
    TokenSpec(
        symbol="WIF",
        mint="EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm",
        decimals=6,
        binance_symbol="WIFUSDT",
        kraken_pair="WIFUSD",
        is_high_beta=True,
    ),
    TokenSpec(
        symbol="TROLL",
        mint="5UUH9RTDiSpq6HKS6bp4NdU9PNJpXRXuiw6ShBTBhgH2",
        decimals=6,
        binance_symbol=None,
        kraken_pair=None,
        geckoterminal_pool="4w2cysotX6czaUGmmWg13hDpY4QEMG2CzeKYEQyK9Ama",
        is_high_beta=True,
    ),
)

ALL_TOKENS: Dict[str, TokenSpec] = {
    USDC_TOKEN.symbol: USDC_TOKEN,
    **{token.symbol: token for token in TRADEABLE_TOKENS},
}

TOKENS_BY_MINT: Dict[str, TokenSpec] = {
    token.mint: token for token in ALL_TOKENS.values()
}

BARS_PER_YEAR_4H: int = 6 * 365  # 2,190 four-hour bars per year
BARS_PER_YEAR_1H: int = 24 * 365  # 8,760 one-hour bars per year


def is_valid_solana_pubkey(address: str) -> bool:
    try:
        raw = base58.b58decode(address.strip())
        return len(raw) == 32
    except Exception:
        return False


class BotSettings(BaseSettings):
    """Runtime settings loaded from environment variables or .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Mode & logging
    dry_run: bool = Field(default=True, description="Simulate swaps without signing or submitting on-chain")
    log_level: str = Field(default="INFO")
    log_format: str = Field(default="json", description="json or text")

    # Active universe & strategy profile
    enabled_symbols: str = Field(
        default="SOL,JUP,RAY,BONK,WIF,TROLL",
        description="Comma-separated allowlisted risk tokens to evaluate",
    )
    strategy_profile: Literal["balanced", "aggressive"] = Field(
        default="balanced",
        description="balanced (macro EMA + conservative vol target) or aggressive (faster breakout/higher beta)",
    )
    use_macro_trend_filter: bool = Field(
        default=True,
        description="Require price above slow EMA to avoid bear-market dead-cat-bounce whipsaws",
    )
    macro_ema_bars: int = Field(
        default=120,
        ge=12,
        le=300,
        description="EMA length in bars for macro trend filter (120 4h bars = 20 days)",
    )

    # Capital & hard safety rails
    initial_capital_usd: float = Field(default=50.0, gt=0.0)
    equity_floor_usd: float = Field(default=40.0, gt=0.0, description="Hard equity kill switch floor in USD")
    gas_reserve_sol: float = Field(default=0.05, ge=0.01, description="Minimum untouched SOL kept for fees/rent")
    kill_switch_liquidate_to_usdc: bool = Field(
        default=True,
        description="Unwind risk assets (preserving 0.05 SOL gas reserve) to USDC when kill switch trips",
    )

    # Optional allowlisted USDC profit auto-sweep (disabled by default)
    profit_sweep_enabled: bool = Field(
        default=False,
        description="Automatically sweep excess free USDC profits to PROFIT_SWEEP_ADDRESS",
    )
    profit_sweep_threshold_usd: float = Field(
        default=100.0,
        gt=10.0,
        description="Trigger USDC profit sweep when total equity exceeds this USD amount",
    )
    profit_sweep_retain_usd: float = Field(
        default=50.0,
        gt=10.0,
        description="Retain at least this much total equity in the hot trading wallet after sweeping",
    )
    profit_sweep_min_usdc: float = Field(
        default=10.0,
        ge=1.0,
        description="Minimum USDC amount required to execute a profit sweep",
    )
    profit_sweep_address: Optional[str] = Field(
        default=None,
        description="Immutable allowlisted Solana wallet address to receive swept USDC profits",
    )

    # Portfolio & turnover controls (tuned for $50 spot wallet)
    max_positions: int = Field(default=1, ge=1, le=6, description="Max simultaneous risk tokens held")
    max_risk_allocation: float = Field(default=0.95, gt=0.0, le=1.0)
    max_single_asset_weight: float = Field(default=0.95, gt=0.0, le=1.0)
    min_trade_usd: float = Field(default=5.0, ge=1.0, description="Skip trades smaller than this USD notional")
    rebalance_drift_threshold: float = Field(
        default=0.10,
        ge=0.0,
        le=0.50,
        description="Minimum weight delta required to rebalance existing holding",
    )
    direct_swap_rotation_enabled: bool = Field(
        default=True,
        description="Use 1 direct Jupiter token-to-token swap (A -> B) instead of A -> USDC -> B when rotating",
    )
    adaptive_sol_base_enabled: bool = Field(
        default=True,
        description="Park unallocated cushion in SOL (instead of USDC) only when SOL is in a confirmed bull trend",
    )
    adaptive_sol_min_bull_prob: float = Field(
        default=0.60,
        ge=0.50,
        le=0.99,
        description="Minimum SOL HMM bull probability required to use SOL as bull-market base",
    )
    adaptive_sol_max_ann_vol: float = Field(
        default=1.40,
        gt=0.20,
        le=5.0,
        description="Maximum SOL GARCH annualized vol allowed for SOL bull-market base",
    )
    leader_switch_margin: float = Field(
        default=0.25,
        ge=0.0,
        le=2.0,
        description=(
            "Minimum score margin (e.g. 0.25 = +25%) a new challenger must beat an "
            "already-held eligible bull token by before rotating; never delays RISK_OFF exits"
        ),
    )

    # Quant model parameters (4h bars default)
    bar_interval: Literal["4h", "1h"] = Field(default="4h")
    lookback_bars: int = Field(default=360, ge=60, le=1000, description="Closed bars fetched per cycle")
    hmm_n_states: int = Field(default=2, ge=2, le=3)
    hmm_n_iter: int = Field(default=100, ge=20, le=500)
    hmm_seed: int = Field(default=42)
    hmm_bull_prob_threshold: float = Field(default=0.55, gt=0.50, lt=0.99)
    target_annual_vol: float = Field(default=0.65, gt=0.05, le=5.0)
    max_asset_annual_vol: float = Field(default=2.20, gt=0.20, le=15.0)
    kelly_fraction: float = Field(default=0.35, gt=0.0, le=1.0)
    garch_forecast_horizon: int = Field(default=6, ge=1, le=42, description="Forecast horizon in bars")
    estimated_roundtrip_cost_bps: float = Field(
        default=35.0,
        ge=0.0,
        le=500.0,
        description="Minimum edge hurdle in bps before rotating into a risk asset",
    )

    # Jupiter & Solana execution
    jupiter_base_url: str = Field(default="https://api.jup.ag")
    jupiter_api_key: Optional[str] = Field(default=None)
    max_slippage_bps: int = Field(default=75, ge=5, le=1000)
    max_price_impact_pct: float = Field(default=1.0, gt=0.0, le=10.0)
    max_fee_bps: int = Field(default=50, ge=0, le=500)
    http_timeout_seconds: float = Field(default=20.0, gt=1.0, le=120.0)
    jupiter_min_request_interval_s: float = Field(
        default=2.2,
        ge=0.0,
        description="Client-side throttle (keyless Jupiter limit is 0.5 RPS)",
    )

    # Solana RPC / wallet (required only in live mode)
    solana_rpc_url: str = Field(default="https://api.mainnet-beta.solana.com")
    solana_private_key: Optional[str] = Field(default=None)

    # Persistence (SQLite + optional GCS bucket sync for stateless Cloud Run Jobs)
    state_db_path: str = Field(default="data/bot_state.db")
    gcs_state_bucket: Optional[str] = Field(default=None)
    gcs_state_object: str = Field(default="state/bot_state.db")

    # Daemon & Dashboard HTTP server
    health_port: int = Field(default=8080, ge=1, le=65535)
    cycle_interval_seconds: int = Field(default=14400, ge=60)
    dashboard_token: Optional[str] = Field(
        default=None,
        description="Optional access token protecting the read-only monitoring dashboard",
    )
    dashboard_cache_seconds: int = Field(default=30, ge=5, le=600)

    @model_validator(mode="after")
    def _validate_safety_rails(self) -> "BotSettings":
        # Only enforce floor < initial_capital for fresh local dry-run simulations;
        # live and GCS-persisted wallets routinely grow or receive top-up deposits
        # above their original initial_capital_usd.
        if self.dry_run and not self.gcs_state_bucket and self.equity_floor_usd >= self.initial_capital_usd:
            raise ValueError(
                f"equity_floor_usd ({self.equity_floor_usd}) must be below "
                f"initial_capital_usd ({self.initial_capital_usd})"
            )
        if not self.dry_run and not self.solana_private_key:
            raise ValueError("SOLANA_PRIVATE_KEY is required when DRY_RUN=false")

        syms = self.tradeable_symbols
        if not syms:
            raise ValueError("enabled_symbols must include at least one allowlisted token")
        for sym in syms:
            if sym not in ALL_TOKENS or sym == "USDC":
                raise ValueError(f"Unsupported symbol in enabled_symbols: {sym}")

        if self.profit_sweep_enabled:
            if not self.profit_sweep_address or not is_valid_solana_pubkey(self.profit_sweep_address):
                raise ValueError(
                    "PROFIT_SWEEP_ADDRESS must be a valid base58 Solana public key when PROFIT_SWEEP_ENABLED=true"
                )
            if self.profit_sweep_retain_usd <= self.equity_floor_usd:
                raise ValueError(
                    f"profit_sweep_retain_usd ({self.profit_sweep_retain_usd}) must be above "
                    f"equity_floor_usd ({self.equity_floor_usd}) so sweeps never trip the kill switch"
                )
            if self.profit_sweep_threshold_usd <= self.profit_sweep_retain_usd:
                raise ValueError(
                    "profit_sweep_threshold_usd must be greater than profit_sweep_retain_usd"
                )
        return self

    @property
    def tradeable_symbols(self) -> Tuple[str, ...]:
        parts = [p.strip().upper() for p in self.enabled_symbols.split(",") if p.strip()]
        return tuple(dict.fromkeys(parts))

    @property
    def tradeable_tokens(self) -> Tuple[TokenSpec, ...]:
        return tuple(ALL_TOKENS[sym] for sym in self.tradeable_symbols)

    @property
    def periods_per_year(self) -> int:
        return BARS_PER_YEAR_1H if self.bar_interval == "1h" else BARS_PER_YEAR_4H
