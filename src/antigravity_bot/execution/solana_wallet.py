"""Solana JSON-RPC balance queries, transaction signing, and allowlisted USDC sweeps."""

from __future__ import annotations

import base64
import json
import struct
from typing import Dict, Optional

import base58
import httpx
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import MessageV0, to_bytes_versioned
from solders.pubkey import Pubkey
from solders.transaction import VersionedTransaction

from antigravity_bot.config import ALL_TOKENS, TOKENS_BY_MINT, USDC_TOKEN

LAMPORTS_PER_SOL = 1_000_000_000
SPL_TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
ASSOCIATED_TOKEN_PROGRAM_ID = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"


def derive_ata(owner: Pubkey, mint: Pubkey) -> Pubkey:
    """Derive the canonical SPL Associated Token Account address."""
    token_prog = Pubkey.from_string(SPL_TOKEN_PROGRAM_ID)
    ata_prog = Pubkey.from_string(ASSOCIATED_TOKEN_PROGRAM_ID)
    pda, _bump = Pubkey.find_program_address(
        [bytes(owner), bytes(token_prog), bytes(mint)],
        ata_prog,
    )
    return pda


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
    """Queries on-chain SOL + SPL token balances, signs swaps, and executes allowlisted USDC sweeps."""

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
        """Deserialize, sign our wallet's required signer slot, and re-encode as base64.

        Supports both single-signer transactions and multi-signer transactions
        (such as JupiterZ RFQ or gas-sponsored swaps where Jupiter or a market
        maker occupies another required signer slot).
        """
        raw_bytes = base64.b64decode(tx_b64)
        unsigned_tx = VersionedTransaction.from_bytes(raw_bytes)
        msg = unsigned_tx.message
        num_req = msg.header.num_required_signatures
        signer_keys = list(msg.account_keys[:num_req])
        my_pubkey = self._keypair.pubkey()
        if my_pubkey not in signer_keys:
            raise ValueError(
                f"Configured wallet {my_pubkey} is not among the transaction's required signers"
            )
        signer_idx = signer_keys.index(my_pubkey)
        sigs = list(unsigned_tx.signatures)
        sigs[signer_idx] = self._keypair.sign_message(to_bytes_versioned(msg))
        signed_tx = VersionedTransaction.populate(msg, sigs)
        return base64.b64encode(bytes(signed_tx)).decode("ascii")

    def transfer_usdc_to_allowlisted(
        self,
        destination_wallet: str,
        allowlisted_destination: str,
        amount_usdc: float,
    ) -> str:
        """Send SPL USDC strictly to an allowlisted cold wallet's existing USDC ATA."""
        if not allowlisted_destination or destination_wallet.strip() != allowlisted_destination.strip():
            raise ValueError("Refusing USDC sweep: destination does not match allowlisted address")

        raw_amount = USDC_TOKEN.to_raw_amount(amount_usdc)
        if raw_amount <= 0:
            raise ValueError("USDC sweep amount must be positive")

        owner_pk = self._keypair.pubkey()
        dest_pk = Pubkey.from_string(destination_wallet.strip())
        usdc_mint = Pubkey.from_string(USDC_TOKEN.mint)
        token_prog = Pubkey.from_string(SPL_TOKEN_PROGRAM_ID)

        src_ata = derive_ata(owner_pk, usdc_mint)
        dst_ata = derive_ata(dest_pk, usdc_mint)

        # SPL Token TransferChecked instruction (opcode 12: u8 opcode + u64 amount + u8 decimals)
        ix_data = struct.pack("<BQB", 12, raw_amount, USDC_TOKEN.decimals)
        ix = Instruction(
            program_id=token_prog,
            accounts=[
                AccountMeta(pubkey=src_ata, is_signer=False, is_writable=True),
                AccountMeta(pubkey=usdc_mint, is_signer=False, is_writable=False),
                AccountMeta(pubkey=dst_ata, is_signer=False, is_writable=True),
                AccountMeta(pubkey=owner_pk, is_signer=True, is_writable=False),
            ],
            data=ix_data,
        )

        bh_res = self._rpc("getLatestBlockhash", [{"commitment": "confirmed"}])
        recent_blockhash = Hash.from_string(bh_res["value"]["blockhash"])
        msg = MessageV0.try_compile(
            payer=owner_pk,
            instructions=[ix],
            address_lookup_table_accounts=[],
            recent_blockhash=recent_blockhash,
        )
        tx = VersionedTransaction(msg, [self._keypair])
        tx_b64 = base64.b64encode(bytes(tx)).decode("ascii")
        sig = self._rpc(
            "sendTransaction",
            [tx_b64, {"encoding": "base64", "preflightCommitment": "confirmed"}],
        )
        return str(sig)
