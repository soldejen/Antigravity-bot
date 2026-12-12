"""Command-line interface for Antigravity-bot."""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Optional, Sequence

from antigravity_bot.analytics import compute_dashboard_metrics
from antigravity_bot.backtest.runner import run_walk_forward_backtest
from antigravity_bot.config import BotSettings
from antigravity_bot.dashboard import serve_dashboard
from antigravity_bot.data.ohlcv import MarketDataClient
from antigravity_bot.engine import BotEngine
from antigravity_bot.logging_utils import configure_logging
from antigravity_bot.storage.state import StateStore

logger = logging.getLogger(__name__)


def _start_health_server(port: int, state_ref: dict) -> HTTPServer:
    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path in ("/", "/health", "/healthz"):
                body = json.dumps({"status": "ok", **state_ref}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _cmd_run_once(settings: BotSettings, pretty: bool) -> int:
    engine = BotEngine(settings)
    report = engine.run_cycle()
    indent = 2 if pretty else None
    print(json.dumps(report.to_dict(), indent=indent, default=str))
    return 0


def _cmd_daemon(settings: BotSettings) -> int:
    stop_event = threading.Event()
    health_state = {
        "dry_run": settings.dry_run,
        "last_cycle_id": None,
        "last_equity_usd": None,
        "kill_switch_active": False,
    }

    def _handle_signal(signum: int, _frame: object) -> None:
        logger.info("Received signal %s; shutting down daemon", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    server = _start_health_server(settings.health_port, health_state)
    logger.info("Health server listening on :%d/healthz", settings.health_port)

    engine = BotEngine(settings)
    try:
        while not stop_event.is_set():
            try:
                report = engine.run_cycle()
                health_state.update(
                    {
                        "last_cycle_id": report.cycle_id,
                        "last_equity_usd": round(report.portfolio_after.total_equity_usd, 4),
                        "kill_switch_active": report.risk.kill_switch_active,
                    }
                )
            except Exception:
                logger.exception("Cycle failed; will retry after sleep interval")

            stop_event.wait(timeout=settings.cycle_interval_seconds)
    finally:
        server.shutdown()
    return 0


def _cmd_backtest(
    settings: BotSettings,
    bars: int,
    warmup: int,
    fee_bps: float,
    rebalance_every: int = 1,
) -> int:
    with MarketDataClient(timeout_seconds=settings.http_timeout_seconds) as client:
        data = client.fetch_universe_4h_bars(
            tokens=settings.tradeable_tokens,
            limit=bars,
            interval=settings.bar_interval,
        )
    result = run_walk_forward_backtest(
        bars_by_symbol=data,
        settings=settings,
        warmup_bars=warmup,
        rebalance_every_n_bars=rebalance_every,
        fee_bps=fee_bps,
    )
    print(json.dumps(result.to_dict(), indent=2))
    return 0


def _cmd_status(settings: BotSettings) -> int:
    store = StateStore(
        db_path=settings.state_db_path,
        gcs_bucket=settings.gcs_state_bucket,
        gcs_object=settings.gcs_state_object,
    )
    store.pull_from_gcs()
    print(json.dumps(store.get_status_summary(), indent=2, default=str))
    return 0


def _cmd_metrics(settings: BotSettings, no_live_prices: bool) -> int:
    store = StateStore(
        db_path=settings.state_db_path,
        gcs_bucket=settings.gcs_state_bucket,
        gcs_object=settings.gcs_state_object,
    )
    store.pull_from_gcs()
    report = compute_dashboard_metrics(
        store,
        settings,
        fetch_live_prices=not no_live_prices,
    )
    print(json.dumps(report, indent=2, default=str))
    return 0


def _cmd_dashboard(settings: BotSettings, port: Optional[int]) -> int:
    serve_dashboard(settings, port=port)
    return 0


def _cmd_reset_kill_switch(settings: BotSettings, confirm: bool) -> int:
    if not confirm:
        print(
            "Refusing to reset kill switch without --confirm. Verify wallet equity > "
            f"${settings.equity_floor_usd:.2f} first.",
            file=sys.stderr,
        )
        return 2
    store = StateStore(
        db_path=settings.state_db_path,
        gcs_bucket=settings.gcs_state_bucket,
        gcs_object=settings.gcs_state_object,
    )
    store.pull_from_gcs()
    store.set_kill_switch(False, reason=None)
    store.push_to_gcs()
    print(json.dumps({"kill_switch_active": False, "message": "Kill switch reset by operator"}))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="antigravity-bot",
        description="Modular qtmath + Solana Jupiter $50 spot HMM/GARCH rotation bot",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_once = sub.add_parser("run-once", help="Run a single bar cycle (Cloud Run Job entrypoint)")
    p_once.add_argument("--pretty", action="store_true", help="Pretty-print JSON cycle report")

    sub.add_parser("daemon", help="Run continuous loop with /healthz HTTP endpoint")

    p_bt = sub.add_parser("backtest", help="Run walk-forward backtest on live market data")
    p_bt.add_argument("--bars", type=int, default=400, help="Total closed bars to fetch")
    p_bt.add_argument("--warmup", type=int, default=140, help="Initial warmup bars for HMM/GARCH")
    p_bt.add_argument("--fee-bps", type=float, default=20.0, help="Simulated one-way swap fee bps")
    p_bt.add_argument(
        "--rebalance-every",
        type=int,
        default=1,
        help="Re-evaluate HMM/GARCH every N bars (default: 1)",
    )

    sub.add_parser("status", help="Inspect persisted equity, paper balances, and kill switch")

    p_metrics = sub.add_parser("metrics", help="Print 1h/24h/all-time PnL, win rate, and trade stats")
    p_metrics.add_argument("--no-live-prices", action="store_true", help="Skip live Jupiter price query")

    p_dash = sub.add_parser("dashboard", help="Serve read-only web monitoring & PnL dashboard")
    p_dash.add_argument("--port", type=int, default=None, help="HTTP listen port (defaults to $PORT or 8080)")

    p_reset = sub.add_parser("reset-kill-switch", help="Manually clear a tripped equity kill switch")
    p_reset.add_argument("--confirm", action="store_true", help="Confirm manual kill-switch reset")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = BotSettings()
    configure_logging(level=settings.log_level, log_format=settings.log_format)

    if args.command == "run-once":
        return _cmd_run_once(settings, pretty=args.pretty)
    if args.command == "daemon":
        return _cmd_daemon(settings)
    if args.command == "backtest":
        return _cmd_backtest(
            settings,
            bars=args.bars,
            warmup=args.warmup,
            fee_bps=args.fee_bps,
            rebalance_every=args.rebalance_every,
        )
    if args.command == "status":
        return _cmd_status(settings)
    if args.command == "metrics":
        return _cmd_metrics(settings, no_live_prices=args.no_live_prices)
    if args.command == "dashboard":
        return _cmd_dashboard(settings, port=args.port)
    if args.command == "reset-kill-switch":
        return _cmd_reset_kill_switch(settings, confirm=args.confirm)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
