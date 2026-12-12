"""Jupiter Price API v3 client for live Solana on-chain spot pricing."""

from __future__ import annotations

import logging
from typing import Dict, Optional, Sequence

import httpx

from antigravity_bot.config import TRADEABLE_TOKENS, TokenSpec

logger = logging.getLogger(__name__)


class JupiterPriceClient:
    """Fetches real-time Solana USD spot prices from https://api.jup.ag/price/v3."""

    def __init__(
        self,
        base_url: str = "https://api.jup.ag",
        api_key: Optional[str] = None,
        timeout_seconds: float = 15.0,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key or None
        self._owns_client = client is None
        headers = {"User-Agent": "Antigravity-bot/0.1"}
        if self._api_key:
            headers["x-api-key"] = self._api_key
        self._client = client or httpx.Client(timeout=timeout_seconds, headers=headers)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "JupiterPriceClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def fetch_usd_prices(
        self,
        tokens: Sequence[TokenSpec] = TRADEABLE_TOKENS,
        fallback_prices: Optional[Dict[str, float]] = None,
    ) -> Dict[str, float]:
        """Return USD price map including USDC=1.0 and every requested token."""
        prices: Dict[str, float] = {"USDC": 1.0}
        ids = ",".join(t.mint for t in tokens)

        try:
            resp = self._client.get(
                f"{self._base_url}/price/v3",
                params={"ids": ids},
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict):
                for token in tokens:
                    entry = data.get(token.mint)
                    if isinstance(entry, dict) and entry.get("usdPrice"):
                        px = float(entry["usdPrice"])
                        if px > 0:
                            prices[token.symbol] = px
        except Exception as exc:  # pragma: no cover - network resilience
            logger.warning("Jupiter Price API v3 failed, using fallback prices: %s", exc)

        fallback = fallback_prices or {}
        for token in tokens:
            if token.symbol not in prices:
                if token.symbol in fallback and fallback[token.symbol] > 0:
                    logger.warning(
                        "Using fallback OHLCV close price for %s: %.8f",
                        token.symbol,
                        fallback[token.symbol],
                    )
                    prices[token.symbol] = float(fallback[token.symbol])
                else:
                    raise RuntimeError(
                        f"Missing USD price for {token.symbol} from Jupiter Price v3 and no fallback available"
                    )

        return prices
