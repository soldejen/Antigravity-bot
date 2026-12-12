"""End-to-end tests for StateStore persistence and BotEngine cycle execution."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Sequence

import numpy as np

from antigravity_bot.config import BotSettings, TokenSpec
from antigravity_bot.engine import BotEngine
from antigravity_bot.execution.broker import DryRunBroker
from antigravity_bot.execution.jupiter import JupiterSwapClient
from antigravity_bot.models import OHLCVBar, SwapQuote
from antigravity_bot.storage.state import StateStore


def _series_bars(returns: np.ndarray, start_px: float) -> List[OHLCVBar]:
    bars: List[OHLCVBar] = []
    px = start_px
    t0 = 1_700_000_000_000
    step = 4 * 3600 * 1000
    bars.append(OHLCVBar(t0, t0 + step - 1, px, px, px, px, 500.0))
    for i, r in enumerate(returns, start=1):
        px = px * float(np.exp(r))
        ts = t0 + i * step
        bars.append(OHLCVBar(ts, ts + step - 1, px, px * 1.003, px * 0.997, px, 500.0))
    return bars


class StubMarketData:
    def __init__(self, data: Dict[str, List[OHLCVBar]]) -> None:
        self._data = data

    def fetch_universe_4h_bars(
        self, tokens: Sequence[TokenSpec], limit: int = 360, interval: str = "4h"
    ) -> Dict[str, List[OHLCVBar]]:
        return {t.symbol: self._data[t.symbol][-limit:] for t in tokens}


class StubPriceClient:
    def __init__(self, prices: Dict[str, float]) -> None:
        self._prices = prices

    def fetch_usd_prices(
        self, tokens: Sequence[TokenSpec], fallback_prices: Dict[str, float] | None = None
    ) -> Dict[str, float]:
        return dict(self._prices)


class StubJupiter(JupiterSwapClient):
    def __init__(self, prices: Dict[str, float]) -> None:
        self._prices = prices
        self._min_interval_s = 0.0

    def get_order(
        self,
        input_mint: str,
        output_mint: str,
        amount_raw: int,
        slippage_bps: int = 75,
        taker: str | None = None,
    ) -> SwapQuote:
        from antigravity_bot.config import TOKENS_BY_MINT

        in_spec = TOKENS_BY_MINT[input_mint]
        out_spec = TOKENS_BY_MINT[output_mint]
        in_ui = in_spec.from_raw_amount(amount_raw)
        in_usd = in_ui * self._prices[in_spec.symbol]
        out_ui = (in_usd * 0.999) / self._prices[out_spec.symbol]
        out_raw = out_spec.to_raw_amount(out_ui)
        return SwapQuote(
            input_mint=input_mint,
            output_mint=output_mint,
            in_amount=amount_raw,
            out_amount=out_raw,
            other_amount_threshold=out_raw,
            slippage_bps=slippage_bps,
            price_impact_pct=0.05,
            fee_bps=10,
            router="stub_jupiter",
        )


def test_engine_cycle_persists_state_and_enforces_kill_switch_across_restarts(
    tmp_path: Path,
) -> None:
    db_file = str(tmp_path / "bot_state.db")
    rng = np.random.default_rng(11)
    bull = np.concatenate([rng.normal(-0.01, 0.015, 90), rng.normal(0.012, 0.007, 110)])
    bear = np.concatenate([rng.normal(0.005, 0.015, 90), rng.normal(-0.012, 0.02, 110)])

    bars = {
        "SOL": _series_bars(bear, 100.0),
        "JUP": _series_bars(bull, 0.40),
        "RAY": _series_bars(bear, 1.50),
        "BONK": _series_bars(bear, 0.000002),
    }
    prices = {
        "USDC": 1.0,
        "SOL": bars["SOL"][-1].close,
        "JUP": bars["JUP"][-1].close,
        "RAY": bars["RAY"][-1].close,
        "BONK": bars["BONK"][-1].close,
    }

    settings = BotSettings(
        dry_run=True,
        state_db_path=db_file,
        enabled_symbols="SOL,JUP,RAY,BONK",
        initial_capital_usd=50.0,
        equity_floor_usd=40.0,
        gas_reserve_sol=0.05,
    )
    store = StateStore(db_path=db_file)
    engine = BotEngine(
        settings=settings,
        market_data=StubMarketData(bars),  # type: ignore[arg-type]
        price_client=StubPriceClient(prices),  # type: ignore[arg-type]
        jupiter_client=StubJupiter(prices),
        state_store=store,
    )

    # Cycle 1: enters JUP from $50 initial dry-run wallet
    report1 = engine.run_cycle()
    assert report1.risk.kill_switch_active is False
    assert report1.portfolio_after.balances["JUP"] > 0.0
    assert report1.portfolio_after.balances["SOL"] >= 0.05 - 1e-9

    # Verify StateStore persisted dry-run balances across fresh instance
    reloaded_store = StateStore(db_path=db_file)
    saved_balances = reloaded_store.get_dry_run_balances()
    assert saved_balances is not None
    assert saved_balances["JUP"] > 0.0

    # Cycle 2: simulate JUP crash so total equity drops below $40 floor!
    crashed_prices = dict(prices)
    crashed_prices["JUP"] = prices["JUP"] * 0.40
    engine2 = BotEngine(
        settings=settings,
        market_data=StubMarketData(bars),  # type: ignore[arg-type]
        price_client=StubPriceClient(crashed_prices),  # type: ignore[arg-type]
        jupiter_client=StubJupiter(crashed_prices),
        state_store=reloaded_store,
    )
    report2 = engine2.run_cycle()
    assert report2.risk.kill_switch_active is True
    assert report2.risk.kill_switch_newly_triggered is True
    assert report2.portfolio_after.balances["JUP"] < 1e-6  # Liquidated to USDC
    assert report2.portfolio_after.balances["SOL"] >= 0.05 - 1e-9  # Gas reserve preserved!

    # Confirm kill switch stays latched in fresh StateStore
    ks_active, ks_reason, _ = StateStore(db_path=db_file).get_kill_switch_state()
    assert ks_active is True
    assert ks_reason is not None and "Equity floor breached" in ks_reason
