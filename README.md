# Antigravity-bot

Modular quantitative spot trading bot for Solana powered by [`qtmath`](https://github.com/51bodila/quant-trading-math) and **Jupiter Swap API v2**, engineered specifically for a **$50 spot wallet** with strict downside and gas protection.

## Strategy & Safety Architecture

- **Universe (Long-Only Spot + USDC Safe Harbor)**:
  - `SOL/USDC` (`So11111111111111111111111111111111111111112`)
  - `JUP/USDC` (`JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN`)
  - `RAY/USDC` (`4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R`)
  - `BONK/USDC` (`DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263`)
  - Cash / Defensive Reserve: `USDC` (`EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v`)
- **Timeframe**: Closed **4-hour bars** (`2,190` bars/year) via Binance Vision public klines with automatic Kraken OHLC fallback (currently forming bars are strictly excluded to prevent look-ahead bias). Live mark-to-market pricing uses **Jupiter Price API v3**.
- **`qtmath` Quant Pipeline**:
  - **Regime Detection**: 2-state Gaussian HMM (`qtmath.research.fit_gaussian_hmm`) + strictly causal forward filtering (`qtmath.research.hmm_filter`), `stationary_distribution`, and `expected_duration`.
  - **Volatility Forecasting**: Stationary GARCH(1,1) MLE (`qtmath.time_series.garch_neg_loglik`, `garch_variance_path`, `garch_forecast`, `annualize_vol`).
  - **Sizing & Risk**: Volatility-dragged growth (`qtmath.optimization.volatility_drag_growth`), fractional continuous Kelly (`qtmath.risk.kelly_continuous`), GARCH volatility targeting, Ledoit-Wolf shrinkage portfolio volatility (`qtmath.linear_algebra.ledoit_wolf_covariance`, `portfolio_volatility`), and 95% Parametric VaR / Expected Shortfall (`qtmath.risk.parametric_var`, `parametric_es`).
  - **Concentrated $50 Rotation**: Defaults to `MAX_POSITIONS=1` with `MIN_TRADE_USD=5.0`, `REBALANCE_DRIFT_THRESHOLD=0.10`, and an edge-over-cost hurdle so fees and dust don't erode a $50 wallet. Parks 100% in USDC during bear or high-volatility regimes.
- **Non-Negotiable Hard Risk Rails**:
  - **`0.05 SOL` Gas Reserve**: Always excluded from deployable equity and blocked from being swapped—even during emergency liquidation.
  - **`$40.00` Equity Floor Kill Switch**: Persisted in SQLite (and synced to GCS on Cloud Run Jobs). When total wallet equity drops to or below `$40.00`, all risk-on entries halt permanently until manual operator reset, and risky spot holdings (above the `0.05 SOL` reserve) are unwound to USDC.
  - **Jupiter Swap API v2 (`/swap/v2/order` + `/swap/v2/execute`)**: Enforces `MAX_SLIPPAGE_BPS=75`, `MAX_PRICE_IMPACT_PCT=1.0`, and `MAX_FEE_BPS=50`. Always executes SELLs before BUYs.

## Project Layout

```text
src/antigravity_bot/
├── config.py              # Pydantic settings & canonical Solana SPL mint registry
├── models.py              # Typed domain dataclasses
├── data/
│   ├── ohlcv.py           # 4h closed-bar client (Binance Vision + Kraken fallback)
│   └── prices.py          # Jupiter Price API v3 client
├── quant/
│   ├── hmm.py             # qtmath Gaussian HMM + causal forward filter
│   ├── garch.py           # qtmath GARCH(1,1) MLE & multi-step forecast
│   └── strategy.py        # Long-only HMM + GARCH regime rotation
├── risk/
│   └── manager.py         # 0.05 SOL reserve, $40 kill switch, order planner, VaR/ES
├── execution/
│   ├── jupiter.py         # Jupiter Swap API v2 (/order + /execute)
│   ├── solana_wallet.py   # Solana JSON-RPC balances + solders VersionedTransaction signer
│   └── broker.py          # DryRunBroker (real Jupiter quotes) & LiveJupiterBroker
├── storage/
│   └── state.py           # SQLite ledger + GCS state sync for Cloud Run Jobs
├── backtest/
│   └── runner.py          # Causal walk-forward backtester with qtmath metrics & DSR
├── engine.py              # Single 4h cycle orchestrator
└── cli.py                 # run-once, daemon, backtest, status, reset-kill-switch
```

## Quick Start (Local Dry-Run)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -e ".[dev]"

# Run full test suite
pytest -v

# Execute one live-data dry-run cycle (uses real 4h bars + real Jupiter quotes, zero on-chain tx)
DRY_RUN=true antigravity-bot run-once --pretty

# Run a walk-forward 4h backtest on live market history
antigravity-bot backtest --bars 400 --warmup 140

# Inspect persisted SQLite state
antigravity-bot status
```

## Docker

```bash
docker compose run --rm antigravity-bot
```

## Google Cloud Deployment (Dry-Run First)

The recommended architecture for a 4-hour spot bot is **Cloud Run Jobs + Cloud Scheduler** (`2 */4 * * *` UTC) with SQLite state persisted in **Google Cloud Storage**—virtually `$0/month` within GCP free tier.

```bash
chmod +x deploy/gcp/deploy.sh
PROJECT_ID=<your-gcp-project-id> REGION=us-central1 ./deploy/gcp/deploy.sh
```

This script:
1. Enables Cloud Run, Cloud Build, Artifact Registry, Cloud Scheduler, GCS, and Secret Manager APIs.
2. Creates a private GCS bucket (`gs://<PROJECT_ID>-antigravity-bot-state`) for the persistent SQLite ledger & kill-switch latch.
3. Builds and pushes the container image via Cloud Build (`deploy/gcp/cloudbuild.yaml`).
4. Deploys the `antigravity-bot` Cloud Run Job with `DRY_RUN=true`.
5. Schedules automatic runs every 4 hours at `:02` UTC (`2 */4 * * *`).
6. Triggers an immediate dry-run execution to verify end-to-end operation.

### Promoting from Dry-Run to Live Trading

Only after validating dry-run logs across multiple 4h cycles:
1. Store your burner trading wallet private key in **GCP Secret Manager** (`solana-private-key`)—never commit keys or pass them in plain env vars.
2. Grant `roles/secretmanager.secretAccessor` on that secret to `antigravity-bot-sa@<PROJECT_ID>.iam.gserviceaccount.com`.
3. Update the Cloud Run Job:
   ```bash
   gcloud run jobs update antigravity-bot \
     --region=us-central1 \
     --update-env-vars="DRY_RUN=false" \
     --set-secrets="SOLANA_PRIVATE_KEY=solana-private-key:latest"
   ```
4. If the `$40` equity floor kill switch ever trips, inspect logs and wallet balances, then explicitly reset only when ready:
   ```bash
   antigravity-bot reset-kill-switch --confirm
   ```
