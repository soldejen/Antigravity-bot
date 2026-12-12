"""SQLite persistent ledger with optional GCS sync, sweeps log, and telemetry queries."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from antigravity_bot.models import CycleReport, ExecutionResult, SweepResult, utc_now_iso

logger = logging.getLogger(__name__)


class StateStore:
    """Stores kill-switch latch, dry-run paper balances, cycles, trades, and profit sweeps."""

    def __init__(
        self,
        db_path: str = "data/bot_state.db",
        gcs_bucket: Optional[str] = None,
        gcs_object: str = "state/bot_state.db",
    ) -> None:
        self._db_path = Path(db_path)
        self._gcs_bucket = gcs_bucket or None
        self._gcs_object = gcs_object
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS bot_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS cycles (
                    cycle_id TEXT PRIMARY KEY,
                    timestamp TEXT NOT NULL,
                    dry_run INTEGER NOT NULL,
                    equity_before_usd REAL NOT NULL,
                    equity_after_usd REAL NOT NULL,
                    reserved_sol REAL NOT NULL,
                    kill_switch_active INTEGER NOT NULL,
                    drawdown_from_peak REAL NOT NULL,
                    var_95_usd REAL NOT NULL,
                    es_95_usd REAL NOT NULL,
                    regime_summary TEXT NOT NULL,
                    target_weights_json TEXT NOT NULL,
                    balances_after_json TEXT NOT NULL,
                    signals_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_id TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    dry_run INTEGER NOT NULL,
                    side TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    input_symbol TEXT NOT NULL,
                    output_symbol TEXT NOT NULL,
                    input_ui REAL NOT NULL,
                    output_ui REAL NOT NULL,
                    effective_price_usd REAL NOT NULL,
                    fee_bps INTEGER NOT NULL,
                    price_impact_pct REAL NOT NULL,
                    router TEXT NOT NULL,
                    status TEXT NOT NULL,
                    signature TEXT,
                    reason TEXT NOT NULL,
                    error TEXT
                );

                CREATE TABLE IF NOT EXISTS sweeps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_id TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    dry_run INTEGER NOT NULL,
                    amount_usdc REAL NOT NULL,
                    destination TEXT NOT NULL,
                    status TEXT NOT NULL,
                    signature TEXT,
                    error TEXT
                );
                """
            )
            # Forward-compatible migration for existing bot_state.db files on GCS
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(cycles)").fetchall()
            }
            if "signals_json" not in cols:
                conn.execute(
                    "ALTER TABLE cycles ADD COLUMN signals_json TEXT NOT NULL DEFAULT '{}'"
                )

    def pull_from_gcs(self) -> bool:
        """Download SQLite state file from GCS if configured and object exists."""
        if not self._gcs_bucket:
            return False
        try:
            from google.cloud import storage

            client = storage.Client()
            bucket = client.bucket(self._gcs_bucket)
            blob = bucket.blob(self._gcs_object)
            if not blob.exists():
                logger.info(
                    "No existing GCS state at gs://%s/%s; starting fresh",
                    self._gcs_bucket,
                    self._gcs_object,
                )
                return False
            tmp_path = str(self._db_path) + ".download"
            blob.download_to_filename(tmp_path)
            os.replace(tmp_path, str(self._db_path))
            self._init_schema()
            logger.info("Restored state from gs://%s/%s", self._gcs_bucket, self._gcs_object)
            return True
        except Exception as exc:  # pragma: no cover - requires live GCS
            logger.warning("Failed to pull state from GCS: %s", exc)
            return False

    def push_to_gcs(self) -> bool:
        """Upload SQLite state file to GCS if configured."""
        if not self._gcs_bucket:
            return False
        try:
            from google.cloud import storage

            client = storage.Client()
            bucket = client.bucket(self._gcs_bucket)
            blob = bucket.blob(self._gcs_object)
            blob.upload_from_filename(str(self._db_path))
            logger.info("Uploaded state to gs://%s/%s", self._gcs_bucket, self._gcs_object)
            return True
        except Exception as exc:  # pragma: no cover - requires live GCS
            logger.warning("Failed to push state to GCS: %s", exc)
            return False

    def _set_meta(self, key: str, value: Any) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO bot_meta (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, json.dumps(value), utc_now_iso()),
            )

    def _get_meta(self, key: str, default: Any = None) -> Any:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM bot_meta WHERE key = ?", (key,)).fetchone()
            if row is None:
                return default
            return json.loads(row["value"])

    def get_kill_switch_state(self) -> Tuple[bool, Optional[str], Optional[str]]:
        data = self._get_meta("kill_switch")
        if not isinstance(data, dict):
            return False, None, None
        return (
            bool(data.get("active", False)),
            data.get("reason"),
            data.get("triggered_at"),
        )

    def set_kill_switch(self, active: bool, reason: Optional[str] = None) -> None:
        self._set_meta(
            "kill_switch",
            {
                "active": bool(active),
                "reason": reason,
                "triggered_at": utc_now_iso() if active else None,
            },
        )

    def get_dry_run_balances(self) -> Optional[Dict[str, float]]:
        data = self._get_meta("dry_run_balances")
        if isinstance(data, dict):
            return {k: float(v) for k, v in data.items()}
        return None

    def set_dry_run_balances(self, balances: Dict[str, float]) -> None:
        self._set_meta("dry_run_balances", {k: float(v) for k, v in balances.items()})

    def get_equity_history(self, limit: int = 500) -> List[float]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT equity_after_usd FROM cycles ORDER BY timestamp ASC LIMIT ?",
                (limit,),
            ).fetchall()
            return [float(r["equity_after_usd"]) for r in rows]

    def get_cycles(self, limit: int = 1000) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM cycles ORDER BY timestamp ASC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_trades(self, limit: int = 1000) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM trades ORDER BY timestamp ASC, id ASC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_sweeps(self, limit: int = 500) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sweeps ORDER BY timestamp ASC, id ASC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_total_swept_usdc(self) -> float:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(amount_usdc), 0.0) AS total FROM sweeps "
                "WHERE status IN ('CONFIRMED', 'DRY_RUN_SWEPT')"
            ).fetchone()
            return float(row["total"]) if row else 0.0

    def record_cycle(self, report: CycleReport) -> None:
        if report.risk.kill_switch_newly_triggered:
            self.set_kill_switch(True, report.risk.kill_switch_reason)

        if report.dry_run:
            self.set_dry_run_balances(report.portfolio_after.balances)

        regime_summary = (
            report.decision.regime_summary
            if report.decision is not None
            else (report.risk.kill_switch_reason or "NO_DECISION")
        )
        target_weights = report.decision.target_weights if report.decision is not None else {}
        signals_summary: Dict[str, Any] = {}
        if report.decision is not None:
            for sym, sig in report.decision.signals.items():
                signals_summary[sym] = {
                    "last_close": sig.last_close,
                    "bull_prob": sig.hmm.bull_prob,
                    "regime_label": sig.hmm.regime_label,
                    "ann_vol": sig.garch.annualized_vol,
                    "vol_ratio": sig.garch.vol_ratio,
                    "momentum_24h": sig.momentum_24h,
                    "momentum_72h": sig.momentum_72h,
                    "macro_ema": sig.macro_ema,
                    "above_macro_ema": sig.above_macro_ema,
                    "breakout_signal": sig.breakout_signal,
                    "composite_score": sig.composite_score,
                    "eligible": sig.eligible,
                    "rejection_reason": sig.rejection_reason,
                }

        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO cycles (
                    cycle_id, timestamp, dry_run, equity_before_usd, equity_after_usd,
                    reserved_sol, kill_switch_active, drawdown_from_peak, var_95_usd,
                    es_95_usd, regime_summary, target_weights_json, balances_after_json,
                    signals_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report.cycle_id,
                    report.timestamp,
                    int(report.dry_run),
                    report.portfolio_before.total_equity_usd,
                    report.portfolio_after.total_equity_usd,
                    report.portfolio_after.reserved_sol,
                    int(report.risk.kill_switch_active),
                    report.risk.drawdown_from_peak,
                    report.risk.parametric_var_95_usd,
                    report.risk.parametric_es_95_usd,
                    regime_summary,
                    json.dumps(target_weights),
                    json.dumps(report.portfolio_after.balances),
                    json.dumps(signals_summary),
                ),
            )
            for ex in report.executions:
                self._insert_trade(conn, report.cycle_id, report.timestamp, ex)
            if report.sweep is not None:
                self._insert_sweep(conn, report.cycle_id, report.timestamp, report.sweep)

    def _insert_trade(
        self,
        conn: sqlite3.Connection,
        cycle_id: str,
        timestamp: str,
        ex: ExecutionResult,
    ) -> None:
        conn.execute(
            """
            INSERT INTO trades (
                cycle_id, timestamp, dry_run, side, symbol, input_symbol, output_symbol,
                input_ui, output_ui, effective_price_usd, fee_bps, price_impact_pct,
                router, status, signature, reason, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cycle_id,
                timestamp,
                int(ex.dry_run),
                ex.order.side,
                ex.order.symbol,
                ex.order.input_symbol,
                ex.order.output_symbol,
                ex.input_ui_filled,
                ex.output_ui_filled,
                ex.effective_price_usd,
                ex.fee_bps,
                ex.price_impact_pct,
                ex.router,
                ex.status,
                ex.signature,
                ex.order.reason,
                ex.error,
            ),
        )

    def _insert_sweep(
        self,
        conn: sqlite3.Connection,
        cycle_id: str,
        timestamp: str,
        sweep: SweepResult,
    ) -> None:
        conn.execute(
            """
            INSERT INTO sweeps (
                cycle_id, timestamp, dry_run, amount_usdc, destination, status, signature, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cycle_id,
                timestamp,
                int(sweep.dry_run),
                sweep.amount_usdc,
                sweep.destination,
                sweep.status,
                sweep.signature,
                sweep.error,
            ),
        )

    def get_status_summary(self, recent_cycles: int = 5) -> Dict[str, Any]:
        ks_active, ks_reason, ks_ts = self.get_kill_switch_state()
        dry_balances = self.get_dry_run_balances()
        with self._connect() as conn:
            cycles = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM cycles ORDER BY timestamp DESC LIMIT ?",
                    (recent_cycles,),
                ).fetchall()
            ]
            trade_count = int(conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0])
        return {
            "db_path": str(self._db_path),
            "kill_switch": {
                "active": ks_active,
                "reason": ks_reason,
                "triggered_at": ks_ts,
            },
            "dry_run_balances": dry_balances,
            "total_recorded_trades": trade_count,
            "total_swept_usdc": self.get_total_swept_usdc(),
            "recent_cycles": cycles,
        }
