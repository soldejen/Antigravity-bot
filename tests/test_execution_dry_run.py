"""Tests for Jupiter Swap v2 client parsing and DryRunBroker simulation."""

from __future__ import annotations

import httpx

from antigravity_bot.config import ALL_TOKENS, BotSettings, USDC_TOKEN
from antigravity_bot.execution.broker import DryRunBroker
from antigravity_bot.execution.jupiter import JupiterSwapClient
from antigravity_bot.models import RebalanceOrder

PRICES = {
    "USDC": 1.0,
    "SOL": 100.0,
    "JUP": 0.50,
    "RAY": 2.00,
    "BONK": 0.000002,
}


def _mock_jupiter_client(payload: dict, status_code: int = 200) -> JupiterSwapClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=status_code, json=payload)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    return JupiterSwapClient(min_request_interval_s=0.0, client=http_client)


def test_dry_run_broker_initializes_50_usd_with_gas_reserve_and_simulates_buy() -> None:
    settings = BotSettings(
        dry_run=True,
        initial_capital_usd=50.0,
        gas_reserve_sol=0.05,
        max_price_impact_pct=1.0,
        max_fee_bps=50,
    )
    # 20 USDC -> 40 JUP (decimals=6)
    jup = _mock_jupiter_client(
        {
            "inputMint": USDC_TOKEN.mint,
            "outputMint": ALL_TOKENS["JUP"].mint,
            "inAmount": "20000000",
            "outAmount": "40000000",
            "otherAmountThreshold": "39700000",
            "slippageBps": 75,
            "priceImpact": -0.12,
            "feeBps": 10,
            "router": "jupiterz",
        }
    )
    broker = DryRunBroker(settings=settings, jupiter=jup)

    init_bal = broker.get_balances(PRICES)
    assert abs(init_bal["SOL"] - 0.05) < 1e-9
    assert abs(init_bal["USDC"] - 45.0) < 1e-9

    order = RebalanceOrder(
        side="BUY",
        symbol="JUP",
        input_symbol="USDC",
        output_symbol="JUP",
        input_mint=USDC_TOKEN.mint,
        output_mint=ALL_TOKENS["JUP"].mint,
        input_ui_amount=20.0,
        input_raw_amount=20_000_000,
        estimated_usd=20.0,
        reason="TEST_BUY",
    )
    res = broker.execute_order(order, PRICES)
    assert res.executed is True
    assert res.dry_run is True
    assert res.router == "jupiterz"
    assert abs(res.input_ui_filled - 20.0) < 1e-6
    assert abs(res.output_ui_filled - 40.0) < 1e-6
    assert abs(res.price_impact_pct - 0.12) < 1e-6

    after = broker.get_balances(PRICES)
    assert abs(after["USDC"] - 25.0) < 1e-6
    assert abs(after["JUP"] - 40.0) < 1e-6
    assert abs(after["SOL"] - 0.05) < 1e-9


def test_dry_run_broker_rejects_excessive_price_impact() -> None:
    settings = BotSettings(dry_run=True, max_price_impact_pct=0.5)
    jup = _mock_jupiter_client(
        {
            "inputMint": USDC_TOKEN.mint,
            "outputMint": ALL_TOKENS["BONK"].mint,
            "inAmount": "20000000",
            "outAmount": "900000000000",
            "slippageBps": 75,
            "priceImpact": -2.5,
            "feeBps": 10,
            "router": "metis",
        }
    )
    broker = DryRunBroker(settings=settings, jupiter=jup)
    order = RebalanceOrder(
        side="BUY",
        symbol="BONK",
        input_symbol="USDC",
        output_symbol="BONK",
        input_mint=USDC_TOKEN.mint,
        output_mint=ALL_TOKENS["BONK"].mint,
        input_ui_amount=20.0,
        input_raw_amount=20_000_000,
        estimated_usd=20.0,
        reason="TEST_HIGH_IMPACT",
    )
    res = broker.execute_order(order, PRICES)
    assert res.executed is False
    assert res.status == "REJECTED_PRICE_IMPACT"


def test_wallet_signs_multi_signer_jupiter_v2_transaction() -> None:
    import base64
    import json

    from solders.hash import Hash
    from solders.instruction import AccountMeta, Instruction
    from solders.keypair import Keypair
    from solders.message import MessageV0
    from solders.pubkey import Pubkey
    from solders.signature import Signature
    from solders.transaction import VersionedTransaction

    from antigravity_bot.execution.solana_wallet import SolanaWalletClient

    sponsor = Keypair()
    taker = Keypair()
    wallet = SolanaWalletClient(
        rpc_url="https://api.mainnet-beta.solana.com",
        private_key=json.dumps(list(bytes(taker))),
    )
    ix = Instruction(
        program_id=Pubkey.from_string("11111111111111111111111111111111"),
        accounts=[
            AccountMeta(sponsor.pubkey(), is_signer=True, is_writable=True),
            AccountMeta(taker.pubkey(), is_signer=True, is_writable=True),
        ],
        data=b"\x01",
    )
    msg = MessageV0.try_compile(sponsor.pubkey(), [ix], [], Hash.default())
    unsigned = VersionedTransaction.populate(msg, [Signature.default(), Signature.default()])
    signed_b64 = wallet.sign_versioned_transaction_b64(
        base64.b64encode(bytes(unsigned)).decode("ascii")
    )
    decoded = VersionedTransaction.from_bytes(base64.b64decode(signed_b64))
    assert len(decoded.signatures) == 2
    assert decoded.signatures[0] == Signature.default()
    assert decoded.signatures[1] != Signature.default()

