"""Lightweight scale-to-zero read-only monitoring dashboard for Antigravity-bot."""

from __future__ import annotations

import hmac
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from antigravity_bot.analytics import compute_dashboard_metrics
from antigravity_bot.config import BotSettings
from antigravity_bot.storage.state import StateStore

logger = logging.getLogger(__name__)

DASHBOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Antigravity Bot — Live Monitor</title>
<style>
  :root {
    --bg: #0b1020; --card: #131a2e; --border: #222d4a;
    --text: #e6ecff; --muted: #8b98bc; --green: #22c55e;
    --red: #ef4444; --amber: #f59e0b; --blue: #38bdf8;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: ui-sans-serif, system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); padding: 20px; }
  .wrap { max-width: 1180px; margin: 0 auto; }
  header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 18px; }
  h1 { font-size: 1.35rem; margin: 0; letter-spacing: 0.2px; }
  .badge { display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 0.78rem; font-weight: 700; }
  .badge.ok { background: rgba(34,197,94,.16); color: var(--green); border: 1px solid rgba(34,197,94,.4); }
  .badge.warn { background: rgba(245,158,11,.16); color: var(--amber); border: 1px solid rgba(245,158,11,.4); }
  .badge.err { background: rgba(239,68,68,.16); color: var(--red); border: 1px solid rgba(239,68,68,.4); }
  .badge.info { background: rgba(56,189,248,.16); color: var(--blue); border: 1px solid rgba(56,189,248,.4); }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin-bottom: 18px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }
  .label { color: var(--muted); font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 6px; }
  .val { font-size: 1.35rem; font-weight: 700; }
  .sub { font-size: 0.8rem; color: var(--muted); margin-top: 4px; }
  .pos { color: var(--green); }
  .neg { color: var(--red); }
  h2 { font-size: 1rem; margin: 0 0 10px 0; color: #cbd5f5; }
  .section { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; margin-bottom: 16px; overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 0.84rem; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); white-space: nowrap; }
  th { color: var(--muted); font-weight: 600; font-size: 0.74rem; text-transform: uppercase; }
  button { background: #1e2946; color: var(--text); border: 1px solid var(--border); padding: 6px 12px; border-radius: 8px; cursor: pointer; font-weight: 600; }
  button:hover { background: #29385f; }
  svg { width: 100%; height: 170px; display: block; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Antigravity Bot — Live System &amp; PnL Monitor</h1>
      <div class="sub" id="meta-line">Loading telemetry...</div>
    </div>
    <div style="display:flex;gap:8px;align-items:center;">
      <span id="health-badge" class="badge info">LOADING</span>
      <span id="mode-badge" class="badge info">DRY RUN</span>
      <button onclick="loadMetrics()">Refresh</button>
    </div>
  </header>

  <div class="grid" id="kpi-grid"></div>
  <div class="grid" id="pnl-grid"></div>

  <div class="section">
    <h2>Equity Curve (Total Wealth = Hot Wallet + Swept USDC)</h2>
    <div id="chart-box"></div>
  </div>

  <div class="section">
    <h2>Latest Regime &amp; GARCH Signals</h2>
    <table>
      <thead>
        <tr>
          <th>Token</th><th>Price (USD)</th><th>HMM P(Bull)</th><th>Regime</th>
          <th>GARCH Ann Vol</th><th>24h Mom</th><th>72h Mom</th><th>Macro EMA</th>
          <th>Target Wt</th><th>Status / Gate</th>
        </tr>
      </thead>
      <tbody id="signals-body"></tbody>
    </table>
  </div>

  <div class="section">
    <h2>Trade Statistics &amp; Execution History</h2>
    <div class="grid" id="stats-grid" style="margin-bottom:12px;"></div>
    <table>
      <thead>
        <tr>
          <th>Time (UTC)</th><th>Side</th><th>Token</th><th>In</th><th>Out</th>
          <th>Eff Price</th><th>Fee</th><th>Impact</th><th>Router</th><th>Status</th><th>Reason</th>
        </tr>
      </thead>
      <tbody id="trades-body"></tbody>
    </table>
  </div>

  <div class="section">
    <h2>Profit Auto-Sweep History</h2>
    <table>
      <thead><tr><th>Time (UTC)</th><th>Amount (USDC)</th><th>Destination</th><th>Status</th><th>Signature</th></tr></thead>
      <tbody id="sweeps-body"></tbody>
    </table>
  </div>
</div>

<script>
const tokenParam = new URLSearchParams(window.location.search).get("token") || "";
const fmtUsd = v => v == null ? "—" : "$" + Number(v).toFixed(2);
const fmtPct = v => v == null ? "—" : (Number(v) >= 0 ? "+" : "") + Number(v).toFixed(2) + "%";
const cls = v => v == null ? "" : (Number(v) >= 0 ? "pos" : "neg");

function renderChart(points) {
  const box = document.getElementById("chart-box");
  if (!points || points.length < 2) {
    box.innerHTML = '<div class="sub">Need at least 2 recorded cycles to render equity curve.</div>';
    return;
  }
  const vals = points.map(p => p.total_wealth_usd);
  const minV = Math.min(...vals) * 0.995;
  const maxV = Math.max(...vals) * 1.005;
  const span = Math.max(maxV - minV, 0.5);
  const W = 900, H = 160, pad = 16;
  const coords = vals.map((v, i) => {
    const x = pad + (i / (vals.length - 1)) * (W - 2 * pad);
    const y = H - pad - ((v - minV) / span) * (H - 2 * pad);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(" ");
  const color = vals[vals.length - 1] >= vals[0] ? "#22c55e" : "#ef4444";
  box.innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
      <polyline fill="none" stroke="${color}" stroke-width="2.5" points="${coords}" />
    </svg>
    <div class="sub">Start: ${fmtUsd(vals[0])} &nbsp;|&nbsp; Latest: ${fmtUsd(vals[vals.length-1])} &nbsp;|&nbsp; Min: ${fmtUsd(Math.min(...vals))} &nbsp;|&nbsp; Max: ${fmtUsd(Math.max(...vals))} &nbsp;|&nbsp; Points: ${vals.length}</div>
  `;
}

async function loadMetrics() {
  const qs = tokenParam ? `?token=${encodeURIComponent(tokenParam)}` : "";
  const resp = await fetch(`/api/metrics${qs}`);
  if (!resp.ok) {
    document.getElementById("meta-line").textContent = `Error ${resp.status}: Unauthorized or unavailable.`;
    return;
  }
  const d = await resp.json();
  const h = d.health, p = d.portfolio, r = d.risk, st = d.trade_stats, cfg = d.config;

  const hb = document.getElementById("health-badge");
  hb.textContent = h.status;
  hb.className = "badge " + (h.status === "HEALTHY" ? "ok" : (h.status === "KILL_SWITCH" ? "err" : "warn"));

  const mb = document.getElementById("mode-badge");
  mb.textContent = `${cfg.dry_run ? "DRY RUN" : "LIVE"} · ${cfg.strategy_profile.toUpperCase()} · ${cfg.bar_interval}`;
  mb.className = "badge " + (cfg.dry_run ? "info" : "warn");

  document.getElementById("meta-line").textContent =
    `Last cycle: ${h.last_cycle_at || "none"} (${h.minutes_since_last_cycle ?? "—"}m ago) · Regime: ${p.regime_summary}`;

  document.getElementById("kpi-grid").innerHTML = [
    ["Total Wealth", fmtUsd(p.total_wealth_usd), `Hot: ${fmtUsd(p.current_equity_usd)} | Swept: ${fmtUsd(p.cumulative_swept_usdc)}`],
    ["SOL Gas Reserve", `${Number(h.sol_balance).toFixed(4)} SOL`, `Floor: ${h.gas_reserve_sol} SOL (${h.gas_reserve_ok ? "OK" : "LOW"})`],
    ["Kill Switch ($" + cfg.equity_floor_usd + ")", h.kill_switch_active ? "TRIGGERED" : "ARMED (OK)", h.kill_switch_reason || "No breach"],
    ["Max Drawdown", `${r.max_drawdown_pct}%`, `Current DD: ${r.current_drawdown_pct}% · Sharpe: ${r.annualized_sharpe}`],
    ["4h 95% VaR / ES", `${fmtUsd(r.var_95_usd)} / ${fmtUsd(r.es_95_usd)}`, `Cycles recorded: ${h.total_cycles}`],
  ].map(([k, v, sub]) => `<div class="card"><div class="label">${k}</div><div class="val">${v}</div><div class="sub">${sub}</div></div>`).join("");

  document.getElementById("pnl-grid").innerHTML = [
    ["1h PnL (Live)", d.pnl["1h"]],
    ["4h PnL", d.pnl["4h"]],
    ["24h PnL", d.pnl["24h"]],
    ["7d PnL", d.pnl["7d"]],
    ["30d PnL", d.pnl["30d"]],
    ["All-Time PnL", d.pnl["all_time"]],
  ].map(([label, obj]) => `
    <div class="card">
      <div class="label">${label}</div>
      <div class="val ${cls(obj.pnl_usd)}">${obj.pnl_usd >= 0 ? "+" : ""}${fmtUsd(obj.pnl_usd)}</div>
      <div class="sub ${cls(obj.pnl_pct)}">${fmtPct(obj.pnl_pct)} (base ${fmtUsd(obj.baseline_usd)})</div>
    </div>
  `).join("");

  renderChart(d.equity_curve);

  const sigs = d.latest_signals || {};
  const syms = Object.keys(sigs);
  document.getElementById("signals-body").innerHTML = syms.length ? syms.map(sym => {
    const s = sigs[sym];
    const tw = (p.target_weights || {})[sym] || 0;
    const livePx = (p.live_prices_usd || {})[sym] || s.last_close;
    return `<tr>
      <td><b>${sym}</b></td>
      <td>$${Number(livePx).toPrecision(5)}</td>
      <td>${(s.bull_prob * 100).toFixed(1)}%</td>
      <td><span class="badge ${s.regime_label === "BULL" ? "ok" : "warn"}">${s.regime_label}</span></td>
      <td>${(s.ann_vol * 100).toFixed(1)}%</td>
      <td class="${cls(s.momentum_24h)}">${fmtPct(s.momentum_24h * 100)}</td>
      <td class="${cls(s.momentum_72h)}">${fmtPct(s.momentum_72h * 100)}</td>
      <td>${s.above_macro_ema ? "ABOVE" : "BELOW"}</td>
      <td><b>${(tw * 100).toFixed(1)}%</b></td>
      <td style="color:var(--muted)">${s.eligible ? "ELIGIBLE" : (s.rejection_reason || "—")}</td>
    </tr>`;
  }).join("") : `<tr><td colspan="10" style="color:var(--muted)">No signal data recorded yet.</td></tr>`;

  document.getElementById("stats-grid").innerHTML = [
    ["Executed Trades", st.total_executed_trades, `Closed round-trips: ${st.closed_round_trips}`],
    ["Win Rate", st.win_rate_pct != null ? st.win_rate_pct + "%" : "—", `W: ${st.winning_trades} / L: ${st.losing_trades}`],
    ["Median Gain", st.median_gain_usd != null ? `+${fmtUsd(st.median_gain_usd)}` : "—", fmtPct(st.median_gain_pct)],
    ["Median Loss", st.median_loss_usd != null ? fmtUsd(st.median_loss_usd) : "—", fmtPct(st.median_loss_pct)],
    ["Profit Factor", st.profit_factor != null ? st.profit_factor : "—", `Est fees: ${fmtUsd(st.estimated_fees_usd)}`],
  ].map(([k, v, sub]) => `<div class="card"><div class="label">${k}</div><div class="val">${v}</div><div class="sub">${sub}</div></div>`).join("");

  const trades = d.recent_trades || [];
  document.getElementById("trades-body").innerHTML = trades.length ? trades.map(t => `<tr>
    <td>${t.timestamp.replace("T"," ").slice(0,19)}</td>
    <td><b>${t.side}</b></td>
    <td>${t.symbol}</td>
    <td>${Number(t.input_ui).toFixed(4)} ${t.input_symbol}</td>
    <td>${Number(t.output_ui).toFixed(4)} ${t.output_symbol}</td>
    <td>$${Number(t.effective_price_usd).toPrecision(5)}</td>
    <td>${t.fee_bps} bps</td>
    <td>${Number(t.price_impact_pct).toFixed(2)}%</td>
    <td>${t.router}</td>
    <td>${t.status}</td>
    <td style="color:var(--muted)">${t.reason}</td>
  </tr>`).join("") : `<tr><td colspan="11" style="color:var(--muted)">No trades executed yet.</td></tr>`;

  const sweeps = d.recent_sweeps || [];
  document.getElementById("sweeps-body").innerHTML = sweeps.length ? sweeps.map(sw => `<tr>
    <td>${sw.timestamp.replace("T"," ").slice(0,19)}</td>
    <td><b>${fmtUsd(sw.amount_usdc)}</b></td>
    <td>${sw.destination}</td>
    <td>${sw.status}</td>
    <td>${sw.signature || "—"}</td>
  </tr>`).join("") : `<tr><td colspan="5" style="color:var(--muted)">No profit sweeps executed yet.</td></tr>`;
}

loadMetrics();
setInterval(loadMetrics, 60000);
</script>
</body>
</html>
"""


class DashboardService:
    """Caches GCS state sync + analytics to keep GCP operations well inside free tier."""

    def __init__(self, settings: BotSettings, store: Optional[StateStore] = None) -> None:
        self._settings = settings
        self._store = store or StateStore(
            db_path=settings.state_db_path,
            gcs_bucket=settings.gcs_state_bucket,
            gcs_object=settings.gcs_state_object,
        )
        self._lock = threading.Lock()
        self._last_refresh = 0.0
        self._cached: Optional[Dict[str, Any]] = None

    def get_metrics(self, force: bool = False) -> Dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            if (
                not force
                and self._cached is not None
                and (now - self._last_refresh) < self._settings.dashboard_cache_seconds
            ):
                return self._cached
            self._store.pull_from_gcs()
            self._cached = compute_dashboard_metrics(
                self._store,
                self._settings,
                fetch_live_prices=True,
            )
            self._last_refresh = now
            return self._cached


def _is_authorized(headers: Any, query: Dict[str, list[str]], expected_token: Optional[str]) -> bool:
    if not expected_token:
        return True
    auth = headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        candidate = auth[7:].strip()
        if hmac.compare_digest(candidate, expected_token):
            return True
    header_tok = headers.get("X-Dashboard-Token", "").strip()
    if header_tok and hmac.compare_digest(header_tok, expected_token):
        return True
    qs_tok = (query.get("token") or [""])[0].strip()
    if qs_tok and hmac.compare_digest(qs_tok, expected_token):
        return True
    return False


def serve_dashboard(settings: BotSettings, port: Optional[int] = None) -> None:
    """Start the read-only HTTP monitoring dashboard server."""
    listen_port = int(port or os.environ.get("PORT", settings.health_port))
    service = DashboardService(settings)

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)

            if parsed.path in ("/health", "/healthz"):
                metrics = service.get_metrics()
                status = metrics["health"]["status"]
                code = 200 if status in ("HEALTHY", "NO_DATA") else 503
                self._send(
                    code,
                    json.dumps(metrics["health"]).encode("utf-8"),
                    "application/json",
                )
                return

            if not _is_authorized(self.headers, query, settings.dashboard_token):
                self._send(
                    401,
                    json.dumps({"error": "Unauthorized. Pass ?token=<DASHBOARD_TOKEN>"}).encode("utf-8"),
                    "application/json",
                )
                return

            if parsed.path == "/api/metrics":
                force = (query.get("refresh") or [""])[0] == "1"
                metrics = service.get_metrics(force=force)
                self._send(
                    200,
                    json.dumps(metrics, default=str).encode("utf-8"),
                    "application/json",
                )
                return

            if parsed.path in ("/", "/index.html"):
                self._send(200, DASHBOARD_HTML.encode("utf-8"), "text/html; charset=utf-8")
                return

            self._send(404, b'{"error":"not found"}', "application/json")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            logger.debug("Dashboard HTTP: " + format, *args)

    server = ThreadingHTTPServer(("0.0.0.0", listen_port), Handler)
    logger.info("Monitoring dashboard listening on 0.0.0.0:%d", listen_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
