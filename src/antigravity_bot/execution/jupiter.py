"""Jupiter Swap API v2 client (/swap/v2/order and /swap/v2/execute)."""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

import httpx

from antigravity_bot.models import SwapQuote

logger = logging.getLogger(__name__)


class JupiterSwapError(RuntimeError):
    """Raised on Jupiter API errors or violated execution guardrails."""


class JupiterSwapClient:
    """REST client for Jupiter Swap API v2 Meta-Aggregator (/order + /execute)."""

    def __init__(
        self,
        base_url: str = "https://api.jup.ag",
        api_key: Optional[str] = None,
        timeout_seconds: float = 20.0,
        min_request_interval_s: float = 2.2,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key or None
        self._min_interval_s = max(0.0, min_request_interval_s)
        self._last_request_ts = 0.0
        self._owns_client = client is None
        headers = {"User-Agent": "Antigravity-bot/0.1"}
        if self._api_key:
            headers["x-api-key"] = self._api_key
        self._client = client or httpx.Client(timeout=timeout_seconds, headers=headers)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "JupiterSwapClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _throttle(self) -> None:
        if self._min_interval_s <= 0:
            return
        elapsed = time.monotonic() - self._last_request_ts
        if elapsed < self._min_interval_s:
            time.sleep(self._min_interval_s - elapsed)
        self._last_request_ts = time.monotonic()

    def get_order(
        self,
        input_mint: str,
        output_mint: str,
        amount_raw: int,
        slippage_bps: int = 75,
        taker: Optional[str] = None,
    ) -> SwapQuote:
        """Call GET /swap/v2/order.

        - Without ``taker``: returns a live routed quote (``transaction=None``), ideal for dry-run.
        - With ``taker``: returns a quote + base64 unsigned transaction ready to sign and POST to /execute.
        """
        if amount_raw <= 0:
            raise JupiterSwapError("amount_raw must be positive")

        self._throttle()
        params: Dict[str, Any] = {
            "inputMint": input_mint,
            "outputMint": output_mint,
            "amount": str(amount_raw),
            "slippageBps": int(slippage_bps),
        }
        if taker:
            params["taker"] = taker

        resp = self._client.get(f"{self._base_url}/swap/v2/order", params=params)
        if resp.status_code >= 400:
            raise JupiterSwapError(
                f"Jupiter /swap/v2/order HTTP {resp.status_code}: {resp.text[:300]}"
            )
        data = resp.json()

        if data.get("errorCode") is not None or data.get("error"):
            raise JupiterSwapError(
                f"Jupiter order error (code={data.get('errorCode')}, router={data.get('router')}): "
                f"{data.get('errorMessage') or data.get('error')}"
            )

        # Jupiter v2 reports priceImpact in percentage points (e.g. -0.1 = -0.1%),
        # while deprecated priceImpactPct is a decimal string (e.g. "-0.001").
        if data.get("priceImpact") is not None:
            impact_pct = abs(float(data["priceImpact"]))
        elif data.get("priceImpactPct") is not None:
            impact_pct = abs(float(data["priceImpactPct"])) * 100.0
        else:
            impact_pct = 0.0

        return SwapQuote(
            input_mint=str(data.get("inputMint", input_mint)),
            output_mint=str(data.get("outputMint", output_mint)),
            in_amount=int(data["inAmount"]),
            out_amount=int(data["outAmount"]),
            other_amount_threshold=int(data.get("otherAmountThreshold", data["outAmount"])),
            slippage_bps=int(data.get("slippageBps", slippage_bps)),
            price_impact_pct=impact_pct,
            fee_bps=int(data.get("feeBps", 0)),
            router=str(data.get("router", "unknown")),
            request_id=data.get("requestId"),
            transaction_b64=data.get("transaction"),
            last_valid_block_height=(
                str(data["lastValidBlockHeight"])
                if data.get("lastValidBlockHeight") is not None
                else None
            ),
            in_usd_value=(
                float(data["inUsdValue"]) if data.get("inUsdValue") is not None else None
            ),
            out_usd_value=(
                float(data["outUsdValue"]) if data.get("outUsdValue") is not None else None
            ),
            raw_response=data,
        )

    def execute_order(
        self,
        signed_transaction_b64: str,
        request_id: str,
        last_valid_block_height: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Submit a signed /swap/v2/order transaction to POST /swap/v2/execute."""
        payload: Dict[str, Any] = {
            "signedTransaction": signed_transaction_b64,
            "requestId": request_id,
        }
        if last_valid_block_height:
            payload["lastValidBlockHeight"] = last_valid_block_height

        resp = self._client.post(f"{self._base_url}/swap/v2/execute", json=payload)
        if resp.status_code >= 400:
            raise JupiterSwapError(
                f"Jupiter /swap/v2/execute HTTP {resp.status_code}: {resp.text[:300]}"
            )
        data = resp.json()
        if data.get("status") != "Success":
            raise JupiterSwapError(
                f"Jupiter execute failed (status={data.get('status')}, code={data.get('code')}): "
                f"{data.get('error')}"
            )
        return data
