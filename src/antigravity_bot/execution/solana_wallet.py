"""Solana JSON-RPC balance queries and solders VersionedTransaction signing."""

from __future__ import annotations

import base64
import json
from typing import Dict, Optional

import base58
import httpx
from solders.keypair import Keypair
from solders.transaction import VersionedTransaction

from antigravity_bot.config import ALL_TOKENS, TOKENS_BY_MINT

LAMPORTS_PER_SOL = 1_000_000_000
SPL_TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"


def load_keypair(secret: str) -> Keypair:
    """Parse a Solana private key from base58 string or JSON byte array."""
    raw_secret = secret.strip()
    if raw_secret.startswith("["):
        byte_list = json.loads(raw_secret)
        return Keypair.from_bytes(bytes(byte_list))
    decoded = base58.b58decode(raw_secret)
    if len(decoded) == 64:
        return Keypair.from_bytes(decoded)
    if len(decoded) == 32:
        return Keypair.from_seed(decoded)
    raise ValueError(f"Unsupported Solana private key length: {len(decoded)} bytes")


class SolanaWalletClient:
    """Queries on-chain SOL + SPL token balances and signs Jupiter transactions."""

    def __init__(
        self,
        rpc_url: str,
        private_key: str,
        timeout_seconds: float = 20.0,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self._rpc_url = rpc_url
        self._keypair = load_keypair(private_key)
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=timeout_seconds,
            headers={"Content-Type": "application/json"},
        )

    @property
    def pubkey(self) -> str:
        return str(self._keypair.pubkey())

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _rpc(self, method: str, params: list) -> dict:
        resp = self._client.post(
            self._rpc_url,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )
        resp.raise_for_status()
        payload = resp.json()
        if "error" in payload:
            raise RuntimeError(f"Solana RPC {method} error: {payload['error']}")
        return payload["result"]

    def fetch_balances(self) -> Dict[str, float]:
        """Fetch live native SOL and allowlisted SPL token balances (UI units)."""
        balances: Dict[str, float] = {sym: 0.0 for sym in ALL_TOKENS}

        sol_res = self._rpc("getBalance", [self.pubkey, {"commitment": "confirmed"}])
        balances["SOL"] = int(sol_res["value"]) / float(LAMPORTS_PER_SOL)

        tok_res = self._rpc(
            "getTokenAccountsByOwner",
            [
                self.pubkey,
                {"programId": SPL_TOKEN_PROGRAM_ID},
                {"encoding": "jsonParsed", "commitment": "confirmed"},
            ],
        )
        for acct in tok_res.get("value", []):
            info = acct.get("account", {}).get("data", {}).get("parsed", {}).get("info", {})
            mint = info.get("mint")
            if mint in TOKENS_BY_MINT:
                sym = TOKENS_BY_MINT[mint].symbol
                ui_amt = info.get("tokenAmount", {}).get("uiAmount")
                if ui_amt is not None:
                    balances[sym] += float(ui_amt)

        return balances

    def sign_versioned_transaction_b64(self, tx_b64: str) -> str:
        """Deserialize, sign with the configured Keypair, and re-encode as base64."""
        raw_bytes = base64.b64decode(tx_b64)
        unsigned_tx = VersionedTransaction.from_bytes(raw_bytes)
        signed_tx = VersionedTransaction(unsigned_tx.message, [self._keypair])
        return base64.b64encode(bytes(signed_tx)).decode("ascii")
