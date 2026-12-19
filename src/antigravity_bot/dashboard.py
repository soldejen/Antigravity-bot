"""Lightweight scale-to-zero read-only monitoring dashboard for Antigravity-bot.

Designed mobile-first with:
- Plain-English executive summary banner & $40 kill-switch safety meter
- Interactive scrubbable equity curve (mouse hover + touch drag) with 24h/7d/30d/All filters
- Clean completed round-trip trade cards & current holdings breakdown
- Collapsible Advanced Quant Signals drawer with interactive `?` info tooltips
"""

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
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=5" />
<title>Antigravity Bot — Monitor</title>
<style>
  :root {
    --bg: #0a0f1d; --card: #121a2f; --card2: #16203a; --border: #233052;
    --text: #eef3ff; --muted: #8e9cc0; --green: #22c55e;
    --red: #ef4444; --amber: #f59e0b; --blue: #38bdf8;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 14px; background: var(--bg); color: var(--text);
    font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    line-height: 1.45;
  }
  .wrap { max-width: 960px; margin: 0 auto; }

  /* Header */
  .topbar { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 14px; }
  .brand { display: flex; align-items: center; gap: 8px; }
  .brand h1 { font-size: 1.15rem; margin: 0; font-weight: 700; }
  .pill { display: inline-flex; align-items: center; gap: 5px; padding: 4px 10px; border-radius: 999px; font-size: 0.74rem; font-weight: 700; letter-spacing: 0.3px; }
  .pill.ok { background: rgba(34,197,94,.16); color: var(--green); border: 1px solid rgba(34,197,94,.38); }
  .pill.warn { background: rgba(245,158,11,.16); color: var(--amber); border: 1px solid rgba(245,158,11,.38); }
  .pill.err { background: rgba(239,68,68,.18); color: var(--red); border: 1px solid rgba(239,68,68,.42); }
  .pill.info { background: rgba(56,189,248,.14); color: var(--blue); border: 1px solid rgba(56,189,248,.35); }
  .btn {
    background: var(--card2); color: var(--text); border: 1px solid var(--border);
    padding: 6px 12px; border-radius: 8px; font-size: 0.8rem; font-weight: 600; cursor: pointer;
  }
  .btn:hover, .btn.active { background: #22325a; border-color: var(--blue); }

  /* Cards & Hero */
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 16px; margin-bottom: 14px; }
  .hero { display: grid; grid-template-columns: 1.2fr 1fr; gap: 16px; align-items: center; }
  @media (max-width: 680px) { .hero { grid-template-columns: 1fr; } }
  .hero-balance { font-size: 2.2rem; font-weight: 800; letter-spacing: -0.5px; margin: 4px 0; }
  .hero-summary { font-size: 0.92rem; color: #c7d5f8; margin-top: 6px; }
  .muted { color: var(--muted); font-size: 0.8rem; }
  .pos { color: var(--green); }
  .neg { color: var(--red); }

  .pnl-row { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-top: 12px; }
  @media (max-width: 480px) { .pnl-row { grid-template-columns: repeat(2, 1fr); } }
  .mini { background: var(--card2); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; }
  .mini-label { font-size: 0.7rem; text-transform: uppercase; color: var(--muted); letter-spacing: 0.4px; }
  .mini-val { font-size: 1.02rem; font-weight: 700; margin-top: 3px; }

  /* Safety meter */
  .meter-wrap { background: var(--card2); border: 1px solid var(--border); border-radius: 12px; padding: 12px 14px; }
  .meter-bar { height: 8px; background: #1e2946; border-radius: 999px; overflow: hidden; margin: 8px 0; }
  .meter-fill { height: 100%; border-radius: 999px; transition: width 0.3s ease; }

  /* Holdings pills */
  .holdings { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
  .holding-chip { background: var(--card2); border: 1px solid var(--border); border-radius: 10px; padding: 8px 12px; font-size: 0.84rem; }

  /* Interactive Chart */
  .chart-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
  .chart-readout { font-size: 0.86rem; background: var(--card2); border: 1px solid var(--border); border-radius: 10px; padding: 8px 12px; margin-bottom: 10px; display: flex; flex-wrap: wrap; gap: 12px; align-items: center; }
  .range-btns { display: flex; gap: 6px; flex-wrap: wrap; }
  .chart-stage { position: relative; width: 100%; touch-action: none; user-select: none; cursor: crosshair; }
  .chart-stage svg { width: 100%; height: 210px; display: block; }

  /* Trade cards (mobile friendly) */
  .rt-list { display: flex; flex-direction: column; gap: 8px; }
  .rt-item {
    display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap;
    background: var(--card2); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px;
  }

  /* Collapsible drawers */
  details { background: var(--card); border: 1px solid var(--border); border-radius: 14px; margin-bottom: 14px; overflow: hidden; }
  summary {
    padding: 14px 16px; cursor: pointer; font-weight: 700; font-size: 0.95rem;
    list-style: none; display: flex; justify-content: space-between; align-items: center;
  }
  summary::-webkit-details-marker { display: none; }
  summary::after { content: "▸"; color: var(--muted); font-size: 1rem; transition: transform 0.15s; }
  details[open] summary::after { transform: rotate(90deg); }
  .drawer-body { padding: 0 16px 16px 16px; overflow-x: auto; }

  /* Tables */
  table { width: 100%; border-collapse: collapse; font-size: 0.83rem; }
  th, td { text-align: left; padding: 9px 10px; border-bottom: 1px solid var(--border); white-space: nowrap; }
  th { color: var(--muted); font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.4px; }

  /* Interactive ? Tooltips (hover + mobile tap) */
  .tip {
    display: inline-flex; align-items: center; justify-content: center;
    width: 15px; height: 15px; border-radius: 50%; margin-left: 4px;
    background: #243356; color: #b9caf3; font-size: 0.68rem; font-weight: 800;
    cursor: pointer; vertical-align: middle; border: 1px solid #354a7a;
  }
  .tip:hover, .tip:focus { background: var(--blue); color: #081020; outline: none; }
  #tip-pop {
    position: fixed; z-index: 9999; max-width: 280px; background: #0c1428;
    color: var(--text); border: 1px solid var(--blue); border-radius: 10px;
    padding: 10px 12px; font-size: 0.8rem; line-height: 1.4;
    box-shadow: 0 10px 30px rgba(0,0,0,0.55); display: none;
  }
  #tip-pop b { color: var(--blue); display: block; margin-bottom: 4px; }
  .section-title { font-size: 0.96rem; font-weight: 700; margin: 0 0 8px 0; display: flex; align-items: center; justify-content: space-between; }
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="brand">
      <h1>Antigravity Bot</h1>
      <span id="health-pill" class="pill info">LOADING</span>
      <span id="mode-pill" class="pill info">DRY RUN</span>
    </div>
    <div style="display:flex;gap:8px;align-items:center;">
      <span id="last-run-short" class="muted"></span>
      <button class="btn" onclick="loadMetrics(true)">Refresh</button>
    </div>
  </div>

  <!-- HERO SUMMARY -->
  <div class="card">
    <div class="hero">
      <div>
        <div class="muted">TOTAL BALANCE <span class="tip" tabindex="0" data-title="Total Balance" data-body="Current wallet value plus any profits previously swept to cold storage. In Dry Run mode this tracks simulated paper money.">?</span></div>
        <div class="hero-balance" id="hero-balance">$—</div>
        <div id="hero-delta" class="muted">Loading...</div>
        <div class="hero-summary" id="hero-summary">Loading bot status...</div>
        <div class="holdings" id="holdings-row"></div>
      </div>

      <div class="meter-wrap">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <span class="mini-label">Safety Cushion Above Kill Switch <span class="tip" tabindex="0" data-title="$40 Kill Switch" data-body="If total wallet balance drops to or below $40.00, the bot automatically sells risky tokens back to USDC cash and stops all new buys until you manually reset it.">?</span></span>
          <span id="ks-badge" class="pill ok">ARMED</span>
        </div>
        <div class="meter-bar"><div id="ks-bar" class="meter-fill" style="width:100%;background:var(--green);"></div></div>
        <div id="ks-text" class="muted" style="margin-bottom:10px;">—</div>

        <div style="display:flex;justify-content:space-between;align-items:center;padding-top:8px;border-top:1px solid var(--border);">
          <span class="muted">SOL Gas Reserve <span class="tip" tabindex="0" data-title="0.05 SOL Gas Reserve" data-body="Untouchable SOL kept in the wallet so Solana transaction fees never run dry — even during an emergency sell-off.">?</span></span>
          <span id="gas-text" style="font-weight:700;font-size:0.86rem;">—</span>
        </div>
      </div>
    </div>

    <div class="pnl-row" id="pnl-row"></div>
  </div>

  <!-- INTERACTIVE SCRUBBABLE EQUITY CHART -->
  <div class="card">
    <div class="chart-head">
      <div>
        <div class="section-title" style="margin-bottom:2px;">Balance Over Time</div>
        <div class="muted">Hover or drag across the chart to inspect balance at any point in time</div>
      </div>
      <div class="range-btns" id="range-btns">
        <button class="btn" data-hours="0.25">15m</button>
        <button class="btn" data-hours="1">1h</button>
        <button class="btn" data-hours="4">4h</button>
        <button class="btn" data-hours="12">12h</button>
        <button class="btn" data-hours="24">24h</button>
        <button class="btn" data-hours="168">7d</button>
        <button class="btn" data-hours="720">30d</button>
        <button class="btn active" data-hours="0">All</button>
      </div>
    </div>
    <div class="chart-readout" id="chart-readout">Move cursor or finger over chart to inspect a timestamp.</div>
    <div class="chart-stage" id="chart-stage"></div>
  </div>

  <!-- SIMPLE PERFORMANCE & COMPLETED TRADES -->
  <div class="card">
    <div class="section-title">
      <span>Completed Trades</span>
      <span class="muted" id="trade-summary-inline"></span>
    </div>
    <div class="pnl-row" id="stats-row" style="margin-top:0;margin-bottom:12px;"></div>
    <div class="rt-list" id="roundtrips-list"></div>
  </div>

  <!-- COLLAPSIBLE: MARKET SIGNALS WITH TOOLTIPS -->
  <details id="signals-drawer">
    <summary>
      <span>Market Signals &amp; Math Inputs (6 Tokens)</span>
      <span class="muted" style="font-weight:500;margin-right:8px;">Tap any ? to explain</span>
    </summary>
    <div class="drawer-body">
      <table>
        <thead>
          <tr>
            <th>Token</th>
            <th>Price</th>
            <th>Target Wt <span class="tip" tabindex="0" data-title="Target Weight" data-body="Percentage of deployable USDC cash the bot wants allocated to this token right now (0% = stay in cash).">?</span></th>
            <th>HMM P(Bull) <span class="tip" tabindex="0" data-title="HMM Bull Probability" data-body="Statistical probability (0–100%) from a 2-state Hidden Markov Model that this token is currently in an upward-trending regime, computed strictly causally with no look-ahead.">?</span></th>
            <th>Regime <span class="tip" tabindex="0" data-title="Regime Label" data-body="BULL when HMM bull probability clears the entry threshold with positive state drift; otherwise BEAR.">?</span></th>
            <th>GARCH Vol <span class="tip" tabindex="0" data-title="GARCH Annualized Volatility" data-body="Next-24h forecasted price choppiness from a GARCH(1,1) model. Higher volatility automatically shrinks position size or blocks buying during crashes.">?</span></th>
            <th>24h / 72h Mom <span class="tip" tabindex="0" data-title="24h &amp; 72h Momentum" data-body="Recent 1-day and 3-day price change. Positive momentum is required so the bot doesn't buy falling knives.">?</span></th>
            <th>Macro EMA <span class="tip" tabindex="0" data-title="Macro Trend EMA" data-body="Multi-bar exponential moving average (48 bars in Aggressive = 2d on 1h bars or 8d on 4h bars; 120 bars in Balanced). Requiring price above this line cuts bear-market whipsaw trades.">?</span></th>
            <th>Decision / Why Skipped</th>
          </tr>
        </thead>
        <tbody id="signals-body"></tbody>
      </table>
    </div>
  </details>

  <!-- COLLAPSIBLE: ADVANCED RISK & RAW SWAP LOG -->
  <details>
    <summary>
      <span>Advanced Risk Metrics, Raw Swaps &amp; Profit Sweeps</span>
    </summary>
    <div class="drawer-body">
      <div class="pnl-row" id="adv-risk-row" style="margin-top:0;margin-bottom:14px;"></div>

      <div class="section-title" style="margin-top:8px;">Raw Swap Executions</div>
      <table>
        <thead>
          <tr><th>Time</th><th>Side</th><th>Token</th><th>In</th><th>Out</th><th>Price</th><th>Fee</th><th>Impact</th><th>Router</th><th>Reason</th></tr>
        </thead>
        <tbody id="raw-trades-body"></tbody>
      </table>

      <div class="section-title" style="margin-top:16px;">Profit Auto-Sweeps</div>
      <table>
        <thead><tr><th>Time</th><th>Amount (USDC)</th><th>Destination</th><th>Status</th><th>Signature</th></tr></thead>
        <tbody id="sweeps-body"></tbody>
      </table>
    </div>
  </details>
</div>

<div id="tip-pop"></div>

<script>
const tokenParam = new URLSearchParams(window.location.search).get("token") || "";
const fmtUsd = v => v == null ? "—" : "$" + Number(v).toFixed(2);
const fmtSignedUsd = v => v == null ? "—" : (Number(v) >= 0 ? "+$" : "-$") + Math.abs(Number(v)).toFixed(2);
const fmtPct = v => v == null ? "—" : (Number(v) >= 0 ? "+" : "") + Number(v).toFixed(2) + "%";
const cls = v => v == null ? "" : (Number(v) >= 0 ? "pos" : "neg");
const fmtLocalTime = iso => {
  if (!iso) return "—";
  const d = new Date(iso);
  return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
};
const fmtCadence = sec => {
  const s = Number(sec || 14400);
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))}m`;
  return `${Math.round(s / 3600)}h`;
};

let latestData = null;
let selectedHours = 0; // 0 = All

// Interactive Tooltip handler (hover on desktop + tap on mobile)
const tipPop = document.getElementById("tip-pop");
function showTip(el) {
  const title = el.getAttribute("data-title") || "";
  const body = el.getAttribute("data-body") || "";
  tipPop.innerHTML = `<b>${title}</b>${body}`;
  tipPop.style.display = "block";
  const rect = el.getBoundingClientRect();
  const popW = tipPop.offsetWidth, popH = tipPop.offsetHeight;
  let left = rect.left + rect.width / 2 - popW / 2;
  left = Math.max(10, Math.min(window.innerWidth - popW - 10, left));
  let top = rect.bottom + 8;
  if (top + popH > window.innerHeight - 10) top = rect.top - popH - 8;
  tipPop.style.left = left + "px";
  tipPop.style.top = Math.max(10, top) + "px";
}
function hideTip() { tipPop.style.display = "none"; }
document.addEventListener("mouseover", e => { if (e.target.classList.contains("tip")) showTip(e.target); });
document.addEventListener("mouseout", e => { if (e.target.classList.contains("tip")) hideTip(); });
document.addEventListener("click", e => {
  if (e.target.classList.contains("tip")) {
    e.stopPropagation();
    e.preventDefault();
    showTip(e.target);
  } else {
    hideTip();
  }
});

// Chart timeframe switcher
document.querySelectorAll("#range-btns button").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#range-btns button").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    selectedHours = Number(btn.getAttribute("data-hours") || 0);
    if (latestData) renderInteractiveChart(latestData);
  });
});

function buildPlainEnglishSummary(d) {
  const h = d.health, p = d.portfolio, cfg = d.config;
  const cad = fmtCadence(cfg.cycle_interval_seconds);
  const bar = cfg.bar_interval || "1h";
  if (h.kill_switch_active) {
    return "Kill switch is triggered — trading is halted and funds are parked safely in USDC cash.";
  }
  const held = Object.entries(p.balances || {})
    .filter(([sym, amt]) => sym !== "USDC" && sym !== "SOL" && Number(amt) > 1e-6);
  const tradeableSol = Math.max(0, Number((p.balances || {}).SOL || 0) - Number(h.gas_reserve_sol || 0.05));
  if (held.length > 0) {
    const names = held.map(([s]) => s).join(", ");
    return `Bot is actively holding ${names} in an uptrend (checking every ${cad} on ${bar} bars).`;
  }
  if (tradeableSol > 0.03) {
    return `Bot is actively holding SOL above its gas reserve (checking every ${cad} on ${bar} bars).`;
  }
  return `Bot is healthy and parked 100% in USDC cash — checking every ${cad} on ${bar} bars for an uptrend.`;
}

function renderInteractiveChart(d) {
  const stage = document.getElementById("chart-stage");
  const readout = document.getElementById("chart-readout");
  let pts = (d.equity_curve || []).slice();

  // Append current live mark-to-market point so the right edge matches the hero balance
  if (pts.length > 0) {
    pts.push({
      timestamp: d.generated_at,
      equity_usd: d.portfolio.current_equity_usd,
      total_wealth_usd: d.portfolio.total_wealth_usd,
      net_deposits_usd: d.portfolio.net_external_deposits_usd || 0,
      twr_pct: (d.pnl && d.pnl.all_time) ? d.pnl.all_time.pnl_pct : 0,
      regime_summary: d.portfolio.regime_summary + " (Live)",
    });
  }

  if (selectedHours > 0 && pts.length > 1) {
    const cutoff = Date.now() - selectedHours * 3600 * 1000;
    const filtered = pts.filter(p => new Date(p.timestamp).getTime() >= cutoff);
    pts = filtered.length >= 2 ? filtered : pts.slice(-2);
  }

  if (pts.length < 2) {
    stage.innerHTML = '<div class="muted" style="padding:24px 0;">Waiting for at least 2 cycles to draw chart.</div>';
    readout.textContent = "Not enough history yet.";
    return;
  }

  const vals = pts.map(p => Number(p.total_wealth_usd));
  const floor = Number(d.config.equity_floor_usd || 40);
  const isShortZoom = selectedHours > 0 && selectedHours <= 12;
  const minVal = isShortZoom ? Math.min(...vals) : Math.min(...vals, floor);
  const maxVal = Math.max(...vals, vals[0]);
  const padY = Math.max((maxVal - minVal) * (isShortZoom ? 0.18 : 0.14), isShortZoom ? 0.25 : 0.5);
  const yMin = minVal - padY, yMax = maxVal + padY;
  const W = 880, H = 210, padL = 58, padR = 16, padT = 16, padB = 26;
  const innerW = W - padL - padR, innerH = H - padT - padB;

  const xAt = i => padL + (i / (pts.length - 1)) * innerW;
  const yAt = v => padT + (1 - (v - yMin) / Math.max(yMax - yMin, 1e-6)) * innerH;

  const lineCoords = pts.map((p, i) => `${xAt(i).toFixed(1)},${yAt(vals[i]).toFixed(1)}`).join(" ");
  const areaCoords = `${xAt(0).toFixed(1)},${(H - padB).toFixed(1)} ${lineCoords} ${xAt(pts.length - 1).toFixed(1)},${(H - padB).toFixed(1)}`;
  const startDep = Number(pts[0].net_deposits_usd || 0);
  const endDep = Number(pts[pts.length - 1].net_deposits_usd || 0);
  const netGain = (vals[vals.length - 1] - vals[0]) - (endDep - startDep);
  const isUp = netGain >= 0;
  const stroke = isUp ? "#22c55e" : "#ef4444";
  const floorY = yAt(floor);
  const showFloorLine = floor >= yMin && floor <= yMax;
  const floorSvg = showFloorLine
    ? `<line x1="${padL}" y1="${floorY.toFixed(1)}" x2="${W - padR}" y2="${floorY.toFixed(1)}" stroke="#f59e0b" stroke-opacity="0.55" stroke-dasharray="5 5" />
       <text x="${W - padR - 2}" y="${(floorY - 4).toFixed(1)}" text-anchor="end" fill="#f59e0b" font-size="10">Kill Switch $${floor}</text>`
    : "";

  const ticks = [yMax, (yMax + yMin) / 2, yMin];
  const gridSvg = ticks.map(t => {
    const y = yAt(t).toFixed(1);
    return `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="#1f2c4d" stroke-dasharray="3 4" />
            <text x="${padL - 8}" y="${Number(y) + 4}" text-anchor="end" fill="#8e9cc0" font-size="11">$${t.toFixed(2)}</text>`;
  }).join("");

  stage.innerHTML = `
    <svg id="eq-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
      <defs>
        <linearGradient id="eqGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="${stroke}" stop-opacity="0.28" />
          <stop offset="100%" stop-color="${stroke}" stop-opacity="0.0" />
        </linearGradient>
      </defs>
      ${gridSvg}
      ${floorSvg}
      <polygon points="${areaCoords}" fill="url(#eqGrad)" />
      <polyline fill="none" stroke="${stroke}" stroke-width="2.6" points="${lineCoords}" />
      <line id="scrub-line" x1="0" y1="${padT}" x2="0" y2="${H - padB}" stroke="#38bdf8" stroke-width="1.5" stroke-dasharray="3 3" visibility="hidden" />
      <circle id="scrub-dot" cx="0" cy="0" r="5.5" fill="#38bdf8" stroke="#0a0f1d" stroke-width="2" visibility="hidden" />
      <text x="${padL}" y="${H - 6}" fill="#8e9cc0" font-size="10">${fmtLocalTime(pts[0].timestamp)}</text>
      <text x="${W - padR}" y="${H - 6}" text-anchor="end" fill="#8e9cc0" font-size="10">${fmtLocalTime(pts[pts.length - 1].timestamp)}</text>
    </svg>
  `;

  const svg = document.getElementById("eq-svg");
  const scrubLine = document.getElementById("scrub-line");
  const scrubDot = document.getElementById("scrub-dot");

  function showPoint(idx) {
    const p = pts[idx];
    const v = vals[idx];
    const depDelta = Number(p.net_deposits_usd || 0) - startDep;
    const delta = (v - vals[0]) - depDelta;
    const nav0 = 1 + Number(pts[0].twr_pct || 0) / 100;
    const navI = 1 + Number(p.twr_pct || 0) / 100;
    const deltaPct = (p.twr_pct != null && pts[0].twr_pct != null && nav0 > 0)
      ? ((navI / nav0) - 1) * 100
      : (vals[0] > 0 ? (delta / vals[0]) * 100 : 0);
    const cx = xAt(idx), cy = yAt(v);
    scrubLine.setAttribute("x1", cx.toFixed(1));
    scrubLine.setAttribute("x2", cx.toFixed(1));
    scrubLine.setAttribute("visibility", "visible");
    scrubDot.setAttribute("cx", cx.toFixed(1));
    scrubDot.setAttribute("cy", cy.toFixed(1));
    scrubDot.setAttribute("visibility", "visible");

    const modeShort = (p.regime_summary || "").includes("RISK_ON") ? "Invested" : "100% USDC Cash";
    readout.innerHTML = `
      <span><b>${fmtLocalTime(p.timestamp)}</b></span>
      <span>Balance: <b>${fmtUsd(v)}</b></span>
      <span class="${cls(delta)}"><b>${fmtSignedUsd(delta)} (${fmtPct(deltaPct)})</b> vs window start</span>
      <span class="muted">${modeShort}</span>
    `;
  }

  function handlePointer(clientX) {
    const rect = svg.getBoundingClientRect();
    const relX = ((clientX - rect.left) / Math.max(rect.width, 1)) * W;
    const norm = Math.max(0, Math.min(1, (relX - padL) / innerW));
    const idx = Math.round(norm * (pts.length - 1));
    showPoint(idx);
  }

  svg.addEventListener("pointermove", e => handlePointer(e.clientX));
  svg.addEventListener("pointerdown", e => handlePointer(e.clientX));
  svg.addEventListener("touchmove", e => {
    if (e.touches && e.touches[0]) handlePointer(e.touches[0].clientX);
  }, { passive: false });

  // Show latest point by default
  showPoint(pts.length - 1);
}

async function loadMetrics(force = false) {
  const params = new URLSearchParams();
  if (tokenParam) params.set("token", tokenParam);
  if (force) params.set("refresh", "1");
  const qs = params.toString() ? `?${params.toString()}` : "";

  const resp = await fetch(`/api/metrics${qs}`);
  if (!resp.ok) {
    document.getElementById("hero-summary").textContent = `Error ${resp.status}: Unauthorized or unavailable.`;
    return;
  }
  const d = await resp.json();
  latestData = d;
  const h = d.health, p = d.portfolio, r = d.risk, st = d.trade_stats, cfg = d.config;

  // Top bar pills
  const hp = document.getElementById("health-pill");
  hp.textContent = h.status;
  hp.className = "pill " + (h.status === "HEALTHY" ? "ok" : (h.status === "KILL_SWITCH" ? "err" : "warn"));

  const mp = document.getElementById("mode-pill");
  mp.textContent = `${cfg.dry_run ? "DRY RUN" : "LIVE"} · ${cfg.strategy_profile.toUpperCase()} · ${cfg.bar_interval || "1h"}/${fmtCadence(cfg.cycle_interval_seconds)}`;
  mp.className = "pill " + (cfg.dry_run ? "info" : "warn");

  document.getElementById("last-run-short").textContent =
    h.minutes_since_last_cycle != null ? `Updated ${Math.round(h.minutes_since_last_cycle)}m ago` : "";

  // Hero summary
  document.getElementById("hero-balance").textContent = fmtUsd(p.total_wealth_usd);
  const allPnl = d.pnl.all_time;
  document.getElementById("hero-delta").innerHTML =
    `<span class="${cls(allPnl.pnl_usd)}" style="font-weight:700;">${fmtSignedUsd(allPnl.pnl_usd)} (${fmtPct(allPnl.pnl_pct)})</span> all-time` +
    (p.cumulative_swept_usdc > 0 ? ` · Swept: ${fmtUsd(p.cumulative_swept_usdc)}` : "");
  document.getElementById("hero-summary").textContent = buildPlainEnglishSummary(d);

  // Non-zero holdings chips
  const holdingsHtml = Object.entries(p.balances || {})
    .filter(([sym, amt]) => Number(amt) > 1e-6)
    .map(([sym, amt]) => {
      const px = sym === "USDC" ? 1 : Number((p.live_prices_usd || {})[sym] || 0);
      const usd = Number(amt) * px;
      const note = sym === "SOL" ? " (gas reserve)" : "";
      return `<div class="holding-chip"><b>${sym}</b>: ${sym === "USDC" ? fmtUsd(amt) : Number(amt).toFixed(4)} <span class="muted">(${fmtUsd(usd)}${note})</span></div>`;
    }).join("");
  document.getElementById("holdings-row").innerHTML = holdingsHtml;

  // Kill switch cushion meter
  const floor = Number(cfg.equity_floor_usd || 40);
  const startCap = Number(d.pnl.all_time.baseline_usd || 50);
  const cushion = Number(p.current_equity_usd) - floor;
  const maxSpan = Math.max(startCap - floor, 10);
  const pctFill = Math.max(0, Math.min(100, (cushion / maxSpan) * 100));
  const ksBadge = document.getElementById("ks-badge");
  ksBadge.textContent = h.kill_switch_active ? "TRIGGERED" : "ARMED (OK)";
  ksBadge.className = "pill " + (h.kill_switch_active ? "err" : "ok");
  const ksBar = document.getElementById("ks-bar");
  ksBar.style.width = `${pctFill.toFixed(0)}%`;
  ksBar.style.background = cushion <= 2 ? "var(--red)" : (cushion <= 5 ? "var(--amber)" : "var(--green)");
  document.getElementById("ks-text").textContent = h.kill_switch_active
    ? (h.kill_switch_reason || "Halted after breaching floor.")
    : `${fmtUsd(Math.max(0, cushion))} above the $${floor.toFixed(0)} auto-stop floor`;

  document.getElementById("gas-text").innerHTML =
    `<span class="${h.gas_reserve_ok ? "pos" : "neg"}">${Number(h.sol_balance).toFixed(4)} SOL (${h.gas_reserve_ok ? "OK" : "LOW"})</span>`;

  // Simple PnL cards
  document.getElementById("pnl-row").innerHTML = [
    ["1 Hour", d.pnl["1h"]],
    ["24 Hours", d.pnl["24h"]],
    ["7 Days", d.pnl["7d"]],
  ].map(([lbl, o]) => `
    <div class="mini">
      <div class="mini-label">${lbl}</div>
      <div class="mini-val ${cls(o.pnl_usd)}">${fmtSignedUsd(o.pnl_usd)} <span style="font-size:0.82rem;">(${fmtPct(o.pnl_pct)})</span></div>
    </div>
  `).join("");

  renderInteractiveChart(d);

  // Completed round-trip trades + concise stats
  document.getElementById("trade-summary-inline").textContent =
    `${st.closed_round_trips} completed · ${h.total_cycles} checks run`;
  document.getElementById("stats-row").innerHTML = [
    ["Win Rate", st.win_rate_pct != null ? `${st.win_rate_pct}%` : "—", `${st.winning_trades}W / ${st.losing_trades}L`, "Win Rate", "Percentage of completed buy-then-sell trades that ended in profit."],
    ["Median Gain", st.median_gain_usd != null ? fmtSignedUsd(st.median_gain_usd) : "—", fmtPct(st.median_gain_pct), "Median Gain", "Typical dollar and % profit on winning completed trades."],
    ["Median Loss", st.median_loss_usd != null ? fmtSignedUsd(st.median_loss_usd) : "—", fmtPct(st.median_loss_pct), "Median Loss", "Typical dollar and % loss on losing completed trades."],
  ].map(([lbl, val, sub, tTitle, tBody]) => `
    <div class="mini">
      <div class="mini-label">${lbl} <span class="tip" tabindex="0" data-title="${tTitle}" data-body="${tBody}">?</span></div>
      <div class="mini-val">${val}</div>
      <div class="muted">${sub}</div>
    </div>
  `).join("");

  const rts = d.recent_round_trips || [];
  document.getElementById("roundtrips-list").innerHTML = rts.length ? rts.map(rt => {
    const hrs = Math.max(0.1, (new Date(rt.exit_timestamp) - new Date(rt.entry_timestamp)) / 3600000);
    return `<div class="rt-item">
      <div>
        <b>${rt.symbol}</b> <span class="muted">· ${fmtLocalTime(rt.entry_timestamp)} → ${fmtLocalTime(rt.exit_timestamp)} (${hrs.toFixed(0)}h)</span>
        <div class="muted">Invested ${fmtUsd(rt.cost_usd)} → Sold for ${fmtUsd(rt.proceeds_usd)}</div>
      </div>
      <div class="${cls(rt.pnl_usd)}" style="font-weight:800;font-size:1rem;text-align:right;">
        ${fmtSignedUsd(rt.pnl_usd)}<div style="font-size:0.78rem;">${fmtPct(rt.pnl_pct)}</div>
      </div>
    </div>`;
  }).join("") : '<div class="muted">No completed trades yet — the bot will show each buy→sell result here.</div>';

  // Signals drawer
  const sigs = d.latest_signals || {};
  const syms = Object.keys(sigs);
  document.getElementById("signals-body").innerHTML = syms.length ? syms.map(sym => {
    const s = sigs[sym];
    const tw = (p.target_weights || {})[sym] || 0;
    const livePx = (p.live_prices_usd || {})[sym] || s.last_close;
    return `<tr>
      <td><b>${sym}</b></td>
      <td>$${Number(livePx).toPrecision(5)}</td>
      <td><b>${(tw * 100).toFixed(0)}%</b></td>
      <td>${(s.bull_prob * 100).toFixed(1)}%</td>
      <td><span class="pill ${s.regime_label === "BULL" ? "ok" : "warn"}">${s.regime_label}</span></td>
      <td>${(s.ann_vol * 100).toFixed(0)}%</td>
      <td><span class="${cls(s.momentum_24h)}">${fmtPct(s.momentum_24h * 100)}</span> / <span class="${cls(s.momentum_72h)}">${fmtPct(s.momentum_72h * 100)}</span></td>
      <td>${s.above_macro_ema ? '<span class="pos">ABOVE</span>' : '<span class="neg">BELOW</span>'}</td>
      <td class="muted">${s.eligible ? '<span class="pos">ELIGIBLE</span>' : (s.rejection_reason || "—")}</td>
    </tr>`;
  }).join("") : '<tr><td colspan="9" class="muted">No signals recorded yet.</td></tr>';

  // Advanced risk cards inside second drawer
  const barLbl = cfg.bar_interval || "1h";
  document.getElementById("adv-risk-row").innerHTML = [
    ["Max Drawdown", `${r.max_drawdown_pct}%`, "Largest peak-to-trough percentage drop since tracking started."],
    [`${barLbl} 95% VaR / ES`, `${fmtUsd(r.var_95_usd)} / ${fmtUsd(r.es_95_usd)}`, `Estimated ${barLbl} 95% Value-at-Risk and tail Expected Shortfall of current open holdings ($0 when in 100% USDC).`],
    ["Profit Factor / Fees", `${st.profit_factor ?? "—"} · ${fmtUsd(st.estimated_fees_usd)}`, "Profit Factor = total gross gains divided by gross losses (>1.0 is profitable). Fees = estimated Jupiter swap fees."],
  ].map(([lbl, val, body]) => `
    <div class="mini">
      <div class="mini-label">${lbl} <span class="tip" tabindex="0" data-title="${lbl}" data-body="${body}">?</span></div>
      <div class="mini-val" style="font-size:0.95rem;">${val}</div>
    </div>
  `).join("");

  // Raw swaps
  const trades = d.recent_trades || [];
  document.getElementById("raw-trades-body").innerHTML = trades.length ? trades.map(t => `<tr>
    <td>${fmtLocalTime(t.timestamp)}</td>
    <td><b>${t.side}</b></td>
    <td>${t.symbol}</td>
    <td>${Number(t.input_ui).toFixed(4)} ${t.input_symbol}</td>
    <td>${Number(t.output_ui).toFixed(4)} ${t.output_symbol}</td>
    <td>$${Number(t.effective_price_usd).toPrecision(5)}</td>
    <td>${t.fee_bps} bps</td>
    <td>${Number(t.price_impact_pct).toFixed(2)}%</td>
    <td>${t.router}</td>
    <td class="muted">${t.reason}</td>
  </tr>`).join("") : '<tr><td colspan="10" class="muted">No raw swaps yet.</td></tr>';

  // Sweeps
  const sweeps = d.recent_sweeps || [];
  document.getElementById("sweeps-body").innerHTML = sweeps.length ? sweeps.map(sw => `<tr>
    <td>${fmtLocalTime(sw.timestamp)}</td>
    <td><b>${fmtUsd(sw.amount_usdc)}</b></td>
    <td>${sw.destination}</td>
    <td>${sw.status}</td>
    <td>${sw.signature || "—"}</td>
  </tr>`).join("") : '<tr><td colspan="5" class="muted">No profit sweeps yet (enable PROFIT_SWEEP_ENABLED=true when ready).</td></tr>';
}

loadMetrics();
setInterval(() => loadMetrics(false), 60000);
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
