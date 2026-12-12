"""4h OHLCV market data client with Binance Vision primary and Kraken fallback.

Strictly drops any currently forming (unclosed) 4h candle so downstream HMM
and GARCH models never consume partial-bar look-ahead data.
"""

from __future__ import annotations

import logging
import time
from typing import Dict, List, Optional, Sequence

import httpx

from antigravity_bot.config import TRADEABLE_TOKENS, TokenSpec
from antigravity_bot.models import OHLCVBar

logger = logging.getLogger(__name__)

FOUR_HOURS_MS = 4 * 60 * 60 * 1000


class MarketDataError(RuntimeError):
    """Raised when OHLCV data cannot be fetched from any configured provider."""


class MarketDataClient:
    """Fetches closed 4h OHLCV bars for SOL, JUP, RAY, and BONK."""

    BINANCE_VISION_URL = "https://data-api.binance.vision/api/v3/klines"
    KRAKEN_OHLC_URL = "https://api.kraken.com/0/public/OHLC"

    def __init__(
        self,
        timeout_seconds: float = 20.0,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=timeout_seconds,
            headers={"User-Agent": "Antigravity-bot/0.1"},
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "MarketDataClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def fetch_4h_bars(
        self,
        token: TokenSpec,
        limit: int = 360,
        now_ms: Optional[int] = None,
    ) -> List[OHLCVBar]:
        """Fetch closed 4h OHLCV bars for a single token with provider fallback."""
        current_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        errors: List[str] = []

        for provider_name, fetcher in (
            ("binance_vision", self._fetch_binance_vision),
            ("kraken", self._fetch_kraken),
        ):
            try:
                bars = fetcher(token, limit=limit, now_ms=current_ms)
                if len(bars) >= min(60, limit):
                    logger.debug(
                        "Fetched %d closed 4h bars for %s from %s",
                        len(bars),
                        token.symbol,
                        provider_name,
                    )
                    return bars[-limit:]
                errors.append(f"{provider_name}: only {len(bars)} closed bars returned")
            except Exception as exc:  # pragma: no cover - network resilience
                errors.append(f"{provider_name}: {exc}")
                logger.warning(
                    "OHLCV fetch failed for %s on %s: %s",
                    token.symbol,
                    provider_name,
                    exc,
                )

        raise MarketDataError(
            f"Failed to fetch 4h OHLCV for {token.symbol}: {'; '.join(errors)}"
        )

    def fetch_universe_4h_bars(
        self,
        tokens: Sequence[TokenSpec] = TRADEABLE_TOKENS,
        limit: int = 360,
        now_ms: Optional[int] = None,
    ) -> Dict[str, List[OHLCVBar]]:
        """Fetch closed 4h bars for every token in the tradeable universe."""
        result: Dict[str, List[OHLCVBar]] = {}
        for token in tokens:
            result[token.symbol] = self.fetch_4h_bars(token, limit=limit, now_ms=now_ms)
        return result

    def _fetch_binance_vision(
        self,
        token: TokenSpec,
        limit: int,
        now_ms: int,
    ) -> List[OHLCVBar]:
        # Request one extra bar in case the latest bar is still open/forming
        req_limit = min(1000, limit + 2)
        resp = self._client.get(
            self.BINANCE_VISION_URL,
            params={
                "symbol": token.binance_symbol,
                "interval": "4h",
                "limit": req_limit,
            },
        )
        resp.raise_for_status()
        rows = resp.json()
        if not isinstance(rows, list) or not rows:
            raise MarketDataError(f"Empty Binance Vision response for {token.binance_symbol}")

        bars: List[OHLCVBar] = []
        for row in rows:
            open_time = int(row[0])
            close_time = int(row[6])
            # Exclude still-forming candle
            if close_time >= now_ms:
                continue
            close_px = float(row[4])
            if close_px <= 0:
                continue
            bars.append(
                OHLCVBar(
                    open_time_ms=open_time,
                    close_time_ms=close_time,
                    open=float(row[1]),
                    high=float(row[2]),
                    low=float(row[3]),
                    close=close_px,
                    volume=float(row[5]),
                )
            )
        bars.sort(key=lambda b: b.open_time_ms)
        return bars

    def _fetch_kraken(
        self,
        token: TokenSpec,
        limit: int,
        now_ms: int,
    ) -> List[OHLCVBar]:
        resp = self._client.get(
            self.KRAKEN_OHLC_URL,
            params={"pair": token.kraken_pair, "interval": 240},
        )
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("error"):
            raise MarketDataError(f"Kraken API error: {payload['error']}")
        result = payload.get("result", {})
        series_key = next((k for k in result.keys() if k != "last"), None)
        if not series_key:
            raise MarketDataError(f"Missing OHLC series for {token.kraken_pair}")

        bars: List[OHLCVBar] = []
        for row in result[series_key]:
            open_time_ms = int(row[0]) * 1000
            close_time_ms = open_time_ms + FOUR_HOURS_MS - 1
            if close_time_ms >= now_ms:
                continue
            close_px = float(row[4])
            if close_px <= 0:
                continue
            bars.append(
                OHLCVBar(
                    open_time_ms=open_time_ms,
                    close_time_ms=close_time_ms,
                    open=float(row[1]),
                    high=float(row[2]),
                    low=float(row[3]),
                    close=close_px,
                    volume=float(row[6]),
                )
            )
        bars.sort(key=lambda b: b.open_time_ms)
        return bars[-limit:]
