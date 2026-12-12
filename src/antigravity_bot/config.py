"""Configuration, token universe registry, and hard safety constraints."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Tuple

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


@dataclass(frozen=True)
class TokenSpec:
    """Canonical Solana mainnet SPL token specification and OHLCV mappings."""

    symbol: str
    mint: str
    decimals: int
    binance_symbol: str
    kraken_pair: str
    is_native_sol: bool = False
    is_quote: bool = False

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

    # Capital & hard safety rails
    initial_capital_usd: float = Field(default=50.0, gt=0.0)
    equity_floor_usd: float = Field(default=40.0, gt=0.0, description="Hard equity kill switch floor in USD")
    gas_reserve_sol: float = Field(default=0.05, ge=0.01, description="Minimum untouched SOL kept for fees/rent")
    kill_switch_liquidate_to_usdc: bool = Field(
        default=True,
        description="Unwind risk assets (preserving 0.05 SOL gas reserve) to USDC when kill switch trips",
    )

    # Portfolio & turnover controls (tuned for $50 spot wallet)
    max_positions: int = Field(default=1, ge=1, le=4, description="Max simultaneous risk tokens held")
    max_risk_allocation: float = Field(default=0.95, gt=0.0, le=1.0)
    max_single_asset_weight: float = Field(default=0.95, gt=0.0, le=1.0)
    min_trade_usd: float = Field(default=5.0, ge=1.0, description="Skip trades smaller than this USD notional")
    rebalance_drift_threshold: float = Field(
        default=0.10,
        ge=0.0,
        le=0.50,
        description="Minimum weight delta required to rebalance existing holding",
    )

    # Quant model parameters (4h bars)
    bar_interval: str = Field(default="4h")
    lookback_bars: int = Field(default=360, ge=60, le=1000, description="Closed 4h bars fetched per cycle (~60 days)")
    hmm_n_states: int = Field(default=2, ge=2, le=3)
    hmm_n_iter: int = Field(default=100, ge=20, le=500)
    hmm_seed: int = Field(default=42)
    hmm_bull_prob_threshold: float = Field(default=0.55, gt=0.50, lt=0.99)
    target_annual_vol: float = Field(default=0.65, gt=0.05, le=3.0)
    max_asset_annual_vol: float = Field(default=2.20, gt=0.20, le=10.0)
    kelly_fraction: float = Field(default=0.35, gt=0.0, le=1.0)
    garch_forecast_horizon: int = Field(default=6, ge=1, le=42, description="Forecast horizon in 4h bars (6 = 24h)")
    estimated_roundtrip_cost_bps: float = Field(
        default=35.0,
        ge=0.0,
        le=500.0,
        description="Minimum edge hurdle in bps before rotating into a risk asset",
    )

    # Jupiter & Solana execution
    jupiter_base_url: str = Field(default="https://api.jup.ag")
    jupiter_api_key: str | None = Field(default=None)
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
    solana_private_key: str | None = Field(default=None)

    # Persistence (SQLite + optional GCS bucket sync for stateless Cloud Run Jobs)
    state_db_path: str = Field(default="data/bot_state.db")
    gcs_state_bucket: str | None = Field(default=None)
    gcs_state_object: str = Field(default="state/bot_state.db")

    # Daemon & health server
    health_port: int = Field(default=8080, ge=1, le=65535)
    cycle_interval_seconds: int = Field(default=14400, ge=60)

    @model_validator(mode="after")
    def _validate_safety_rails(self) -> "BotSettings":
        if self.equity_floor_usd >= self.initial_capital_usd:
            raise ValueError(
                f"equity_floor_usd ({self.equity_floor_usd}) must be below "
                f"initial_capital_usd ({self.initial_capital_usd})"
            )
        if not self.dry_run and not self.solana_private_key:
            raise ValueError("SOLANA_PRIVATE_KEY is required when DRY_RUN=false")
        return self

    @property
    def tradeable_symbols(self) -> Tuple[str, ...]:
        return tuple(t.symbol for t in TRADEABLE_TOKENS)
