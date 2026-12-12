"""4h/1h OHLCV market data client with Binance Vision, Kraken, and GeckoTerminal support.

Strictly drops any currently forming (unclosed) candle so downstream HMM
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


def _interval_ms(interval: str) -> int:
    return 60 * 60 * 1000 if interval == "1h" else 4 * 60 * 60 * 1000


class MarketDataError(RuntimeError):
    """Raised when OHLCV data cannot be fetched from any configured provider."""


class MarketDataClient:
    """Fetches closed 4h or 1h OHLCV bars for CEX-listed and on-chain Solana tokens."""

    BINANCE_VISION_URL = "https://data-api.binance.vision/api/v3/klines"
    KRAKEN_OHLC_URL = "https://api.kraken.com/0/public/OHLC"
    GECKOTERMINAL_URL = (
        "https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/hour"
    )

    def __init__(
        self,
        timeout_seconds: float = 20.0,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=timeout_seconds,
            headers={"User-Agent": "Antigravity-bot/0.2"},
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
        interval: str = "4h",
    ) -> List[OHLCVBar]:
        """Fetch closed OHLCV bars for a single token with automatic provider fallback."""
        current_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        errors: List[str] = []

        providers = []
        if token.binance_symbol:
            providers.append(("binance_vision", self._fetch_binance_vision))
        if token.kraken_pair:
            providers.append(("kraken", self._fetch_kraken))
        if token.geckoterminal_pool:
            providers.append(("geckoterminal", self._fetch_geckoterminal))

        for provider_name, fetcher in providers:
            try:
                bars = fetcher(token, limit=limit, now_ms=current_ms, interval=interval)
                if len(bars) >= min(60, limit):
                    logger.debug(
                        "Fetched %d closed %s bars for %s from %s",
                        len(bars),
                        interval,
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
            f"Failed to fetch {interval} OHLCV for {token.symbol}: {'; '.join(errors)}"
        )

    def fetch_universe_4h_bars(
        self,
        tokens: Sequence[TokenSpec] = TRADEABLE_TOKENS,
        limit: int = 360,
        now_ms: Optional[int] = None,
        interval: str = "4h",
    ) -> Dict[str, List[OHLCVBar]]:
        """Fetch closed bars for every token in the active universe."""
        result: Dict[str, List[OHLCVBar]] = {}
        for token in tokens:
            result[token.symbol] = self.fetch_4h_bars(
                token, limit=limit, now_ms=now_ms, interval=interval
            )
        return result

    def _fetch_binance_vision(
        self,
        token: TokenSpec,
        limit: int,
        now_ms: int,
        interval: str,
    ) -> List[OHLCVBar]:
        assert token.binance_symbol is not None
        req_limit = min(1000, limit + 2)
        resp = self._client.get(
            self.BINANCE_VISION_URL,
            params={
                "symbol": token.binance_symbol,
                "interval": interval,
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
        interval: str,
    ) -> List[OHLCVBar]:
        assert token.kraken_pair is not None
        step_ms = _interval_ms(interval)
        kraken_min = 60 if interval == "1h" else 240
        resp = self._client.get(
            self.KRAKEN_OHLC_URL,
            params={"pair": token.kraken_pair, "interval": kraken_min},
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
            close_time_ms = open_time_ms + step_ms - 1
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

    def _fetch_geckoterminal(
        self,
        token: TokenSpec,
        limit: int,
        now_ms: int,
        interval: str,
    ) -> List[OHLCVBar]:
        assert token.geckoterminal_pool is not None
        step_ms = _interval_ms(interval)
        aggregate = 1 if interval == "1h" else 4
        url = self.GECKOTERMINAL_URL.format(pool=token.geckoterminal_pool)
        resp = self._client.get(
            url,
            params={
                "aggregate": aggregate,
                "limit": min(1000, limit + 2),
                "currency": "usd",
            },
        )
        resp.raise_for_status()
        payload = resp.json()
        ohlcv_list = payload.get("data", {}).get("attributes", {}).get("ohlcv_list", [])
        if not ohlcv_list:
            raise MarketDataError(f"Empty GeckoTerminal OHLCV for {token.symbol}")

        bars: List[OHLCVBar] = []
        for row in ohlcv_list:
            open_time_ms = int(row[0]) * 1000
            close_time_ms = open_time_ms + step_ms - 1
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
                    volume=float(row[5]),
                )
            )
        bars.sort(key=lambda b: b.open_time_ms)
        return bars[-limit:]
