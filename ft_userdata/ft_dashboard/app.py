"""master-trader dashboard backend — FastAPI + bot REST polling.

Two tabs in frontend:
  LIVE      — real-money operational state
  DRY-RUN   — pre-flight graduation tracking

Endpoints:
  /                    static index.html
  /static/...          CSS + JS
  /api/state           full snapshot (cached)
  /api/equity/{key}    live cumulative + scaled backtest expected curve
  /api/candles/{key}   OHLC candles for current open trade pairs
  /api/killers/state   killers copy-trader paper-sim state (SQLite)
  /healthz             liveness
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import math
import os
import re
import sqlite3 as _sqlite
import time
from datetime import datetime
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import epoch_records
from epoch_records import trade_identity
from hyperliquid_reconciliation import reconcile_trades

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("ft-dashboard")

# These are executable-ready times, not commit or container-create times. The
# receiver bots use the later Freqtrade API-ready edge of their round-3 deploy;
# OI uses the final strategy process startup after its custom-exit correction.
# Every affected live DB was empty at its cutover.
KILLERS_ROUND3_EPOCH_TS_MS = 1787589161248  # 2026-08-24T16:32:41.248Z
# Round-5 epochs (2026-08-27): risk contract widened to admit the channel's
# wide stops ($2/$1.50 stop-risk) and entry limits now wait 24h in the zone
# instead of 4h. Both copy-trader DBs had zero trades at this cutover.
KILLERS_ROUND5_EPOCH_TS_MS = 1787854748304  # 2026-08-27T18:19:08.304Z
OI_ROUND4_EPOCH_TS_MS = 1787619881124  # 2026-08-25T01:04:41.124Z

BOTS: list[dict[str, Any]] = [
    {
        "key": "fundingfade",
        "name": "FundingFadeV1",
        "label": "funding-fade",
        "url": "http://ft-funding-fade:8080",
        "account_group": "binance-spot",
        "strategy_kind": "autonomous-quant",
        "epoch_start_ts_ms": 1787509045565,
        "epoch_label": "strategy v2 · isolated live DB",
        "strategy_version": "FundingFadeV1 · v2",
        "entry_gate_label": "funding divergence + BTC macro gate",
        "lineage": {
            # The former live DB is immutable after the V2 split and is now
            # historical lineage only. It must never feed current gates.
            "legacy_db": "tradesv3.live.FundingFadeV1.sqlite",
            "legacy_starting_capital": 90.59,
            "transition_ts_ms": 1787509045565,
            "transition_label": "live + strategy v2",
            "legacy_label": "FundingFade pre-v2 live",
            "live_label": "FundingFade v2 live",
        },
        "baseline_status": "stale-pre-v2",
        "baseline_label": "historical lab · pre-v2",
        "baseline": {
            "annual_return_pct": 18.4, "profit_factor": 1.29, "win_rate": 0.657,
            "max_dd_pct": 19.6, "trades_per_year": 131, "worst_trade_pct": -5.0,
            "starting_equity_in_csv": 200.0,
        },
    },
    {
        "key": "keltner",
        "name": "KeltnerBounceV1",
        "label": "keltner-bounce",
        "url": "http://ft-keltner-bounce:8080",
        "account_group": "binance-spot",
        "strategy_kind": "autonomous-quant",
        "epoch_start_ts_ms": 1787509045565,
        "epoch_label": "strategy v2 · fresh live epoch",
        "strategy_version": "KeltnerBounceV1 · v2",
        "entry_gate_label": "lower-band reversal + volume confirmation",
        "lineage": {
            "legacy_db": "tradesv3.dryrun.KeltnerBounceV1.sqlite",
            "legacy_starting_capital": 200.0,
            "transition_ts_ms": 1787509045565,
            "transition_label": "live + strategy v2",
            "legacy_label": "Binance spot dry-run",
            "live_label": "Binance spot live",
        },
        "baseline_status": "stale-pre-v2",
        "baseline_label": "historical lab · pre-v2",
        "baseline": {
            "annual_return_pct": 15.6, "profit_factor": 1.58, "win_rate": 0.64,
            "max_dd_pct": 12.9, "trades_per_year": 46, "worst_trade_pct": -5.0,
            "starting_equity_in_csv": 200.0,
        },
    },
    # OITrendPullback is a forward-only spot strategy. Its OI gate depends on
    # live Binance Futures public data, so there is no transferable historical
    # baseline yet. It shares the same Binance spot wallet as Funding/Keltner.
    {
        "key": "oi-trend",
        "name": "OITrendPullbackV1",
        "label": "oi-trend-pullback",
        "url": "http://ft-oi-trend-pullback:8080",
        "account_group": "binance-spot",
        "strategy_kind": "autonomous-quant",
        "epoch_start_ts_ms": OI_ROUND4_EPOCH_TS_MS,
        "epoch_label": "round 4 · price-only exit guard",
        "strategy_version": "OITrendPullbackV1 · r4",
        "entry_gate_label": "EMA20 reclaim + fresh OI at executor threshold + BTC trend",
        "observational": True,
        "no_baseline": True,
        "baseline": None,
    },
    # The original HL dry-run remains available as visual strategy lineage,
    # while fleet accounting follows the fresh, independently funded epoch.
    {
        "key": "short-keltner-hl",
        "name": "ShortKeltnerV2HL",
        "label": "short-keltner-hl",
        "url": "http://ft-short-keltner-hl-live:8080",
        "container": "ft-short-keltner-hl-live",
        "freqtrade_ui": None,
        "account_group": "hyperliquid-short-keltner",
        "strategy_kind": "autonomous-quant",
        "venue": "hyperliquid",
        "wallet_env": "HYPERLIQUID_SHORT_KELTNER_WALLET_ADDRESS",
        "epoch_start_ts_ms": 1787525718059,
        "epoch_label": "live v1 · dedicated 40 USDC account",
        "strategy_version": "ShortKeltnerV2HL · live v1",
        "entry_gate_label": "4h Keltner rejection + bearish trend",
        "lineage": {
            # Separate host bind: this DB lives outside the shared Freqtrade
            # volume, so it is mounted at an absolute read-only path.
            "legacy_db": "/var/lib/short-keltner-history.sqlite",
            "legacy_starting_capital": 200.0,
            "transition_ts_ms": 1787525718059,
            "transition_label": "live + 40 USDC account",
            "legacy_label": "Hyperliquid dry-run",
            "live_label": "Hyperliquid live",
        },
        # Fresh $40 live account; the old $200 dry-run curve is normalized for
        # continuity but excluded from every real-money fleet total.
        "observational": True,
        "no_baseline": True,
        "baseline": None,
    },
    {
        "key": "killers-ft",
        "name": "KillersScalpV1",
        "label": "killers-scalp",
        "url": "http://ft-killers-scalp:8080",
        "account_group": "hyperliquid-killers",
        # Verified 2026-09-13 from the exchange ledger: 98 USDC transferred
        # to perps at 1787524880866; zero fills/funding before round 5 and
        # no subsequent transfers. This fixed epoch basis must not drift
        # with Freqtrade's available-margin-derived starting_capital.
        "performance_starting_capital": 98.0,
        "strategy_kind": "copy-trader",
        # Copy-trader of the Binance Killers VIP private channel, executed on
        # Hyperliquid because Binance Futures is unavailable to the operator.
        # Forward/live evolution uses posted stops and fixed stop-risk sizing.
        # It remains no_baseline because an external signal stream is not a
        # deterministic quant strategy; the dashboard should show realised
        # performance without comparing it to an invented backtest baseline.
        "venue": "hyperliquid",
        "wallet_env": "HYPERLIQUID_KILLERS_WALLET_ADDRESS",
        "epoch_start_ts_ms": KILLERS_ROUND5_EPOCH_TS_MS,
        "epoch_label": "round 5 · wide-stop admission · 24h zone patience",
        "strategy_version": "KillersScalpV1 · r5",
        "entry_gate_label": "external signal + valid zone + posted stop",
        "receiver_url": "http://killers-receiver:8089",
        "receiver_token_env": "KILLERS_RECEIVER_TOKEN",
        "lineage": {
            "legacy_db": "tradesv3.dryrun.KillersScalpV1.sqlite",
            "legacy_starting_capital": 200.0,
            "transition_ts_ms": KILLERS_ROUND5_EPOCH_TS_MS,
            "transition_label": "live + wide-stop admission",
            "legacy_label": "Binance futures dry-run",
            "live_label": "Hyperliquid live",
        },
        "observational": True,
        "no_baseline": True,
        "baseline": None,
    },
    {
        "key": "upbit-fade-hl",
        "name": "UpbitFadeLiveV1",
        "label": "upbit-fade-hl",
        "url": "http://ft-upbit-fade-hl:8080",
        "container": "ft-upbit-fade-hl",
        "freqtrade_ui": None,
        "account_group": "hyperliquid-upbit-fade",
        # Exchange ledger 2026-11-09: 108.27 USDC funded before the live epoch,
        # no fills since. Fixed basis, as for Killers.
        "performance_starting_capital": 108.27,
        "strategy_kind": "autonomous-quant",
        "venue": "hyperliquid",
        "wallet_env": "HYPERLIQUID_UPBIT_FADE_WALLET_ADDRESS",
        # frozen.epoch_start of prereg upbit-krw-fade-live-pilot-2026-11
        "epoch_start_ts_ms": 1794006405445,
        "epoch_label": "live pilot · dedicated account",
        "strategy_version": "UpbitFadeLiveV1 · live pilot",
        "entry_gate_label": "Upbit KRW listing notice + 7 min entry window",
        "observational": True,
        "no_baseline": True,
        "baseline": None,
    },
]

# Keep reporting the old fleet until the corresponding runtime cutover is complete.
def _after_paper_archive(bots, stage, krw=False):
    if stage not in ("quant", "all"):
        return bots
    archived = {"oi-trend", "short-keltner-hl"}
    if stage == "all":
        archived.add("killers-ft")
    remaining = [bot for bot in bots if bot["key"] not in archived]
    if stage == "all" and krw:
        remaining.append({
            "key": "krw-open-hl", "name": "KRWMarketOpenV1", "label": "krw-open-hl",
            "url": "http://ft-krw-open:8080", "container": "ft-krw-open",
            "freqtrade_ui": None, "account_group": "hyperliquid-killers",
            "strategy_kind": "autonomous-quant", "venue": "hyperliquid",
            "wallet_env": "HYPERLIQUID_KILLERS_WALLET_ADDRESS",
            "epoch_label": "KRW market open", "strategy_version": "KRWMarketOpenV1",
            "entry_gate_label": "KRW market open · first 30 seconds",
            "observational": True, "no_baseline": True, "baseline": None,
        })
    return remaining


BOTS = _after_paper_archive(BOTS, os.getenv("PAPER_ARCHIVE_STAGE"),
                            os.getenv("KRW_OPEN_ENABLED") == "true")

# Exits that Freqtrade's API does not report: each strategy's custom_exit()
# time rules and dataframe exit signals. The ROI table, stoploss and trailing
# settings come from the running bot's /show_config instead. Keyed by bot key;
# "strategy" names the class the container runs. tests/test_exit_policy.py
# parses the strategy source and fails if a threshold or exit reason here
# drifts from it. These describe the strategy's own rules: they are not
# exchange orders or observed exits.
STRATEGY_EXIT_RULES: dict[str, dict[str, Any]] = {
    "fundingfade": {"strategy": "FundingFadeV1", "rules": [
        {"kind": "time", "after_hours": 96, "profit_below": 0.0, "reason": "v2_failed_reversion"},
        {"kind": "time", "after_hours": 168, "profit_below": 0.01, "reason": "v2_expired_episode"},
    ]},
    "keltner": {"strategy": "KeltnerBounceV1", "rules": [
        {"kind": "time", "after_hours": 120, "profit_below": 0.0, "reason": "v2_stale_bounce"},
    ]},
    "oi-trend": {"strategy": "OITrendPullbackV1", "rules": [
        {"kind": "signal", "reason": "ema50_break",
         "text": "a 1h candle that opened after entry closes below EMA50"},
    ]},
    "short-keltner-hl": {"strategy": "ShortKeltnerV2HL", "rules": [
        {"kind": "time", "after_hours": 36, "profit_below": None, "reason": "time_exit_36h"},
        {"kind": "signal", "reason": "regime_flip_or_oversold",
         "text": "BTC's 1h close is above its 1h SMA50, or RSI(14) is below 30"},
    ]},
    "killers-ft": {"strategy": "KillersScalpV1", "rules": [], "receiver_driven": True},
    # Its 24 h time exit is the ROI table, which /show_config reports.
    "upbit-fade-hl": {"strategy": "UpbitFadeLiveV1", "rules": [], "exit_signals": False},
}

if any(bot["key"] == "krw-open-hl" for bot in BOTS):
    STRATEGY_EXIT_RULES["krw-open-hl"] = {
        "strategy": "KRWMarketOpenV1", "rules": [], "exit_signals": False,
    }


def _exit_policy(cfg: dict | None, bot_key: str) -> dict:
    """Normalize the bot's reported exit configuration for position cards.

    ``roi`` is ``[[minutes, ratio], ...]`` ascending, or None when the bot did
    not report a table. ``trailing`` is None when the bot did not report the
    setting, else ``{"enabled": bool, ...}``. Nothing here is an order.
    """
    cfg = cfg or {}
    roi = None
    if isinstance(cfg.get("minimal_roi"), dict):
        roi = []
        for minutes, ratio in cfg["minimal_roi"].items():
            try:
                step = [int(float(minutes)), float(ratio)]
            except (TypeError, ValueError):
                continue
            if step[0] >= 0 and math.isfinite(step[1]):
                roi.append(step)
        roi.sort()

    def ratio(name: str) -> float | None:
        try:
            value = float(cfg[name])
        except (KeyError, TypeError, ValueError):
            return None
        return value if math.isfinite(value) else None

    trailing = None
    if "trailing_stop" in cfg:
        trailing = {"enabled": bool(cfg.get("trailing_stop"))}
        if trailing["enabled"]:
            trailing.update({
                "positive": ratio("trailing_stop_positive"),
                "offset": ratio("trailing_stop_positive_offset") or 0.0,
                "only_offset_reached": bool(cfg.get("trailing_only_offset_is_reached")),
            })
    declared = STRATEGY_EXIT_RULES.get(bot_key, {})
    return {
        "roi": roi,
        "stoploss": ratio("stoploss"),
        "trailing": trailing,
        "rules": [dict(rule) for rule in declared.get("rules", [])],
        "receiver_driven": bool(declared.get("receiver_driven")),
    }


API_USER = os.environ.get("FREQTRADE__API_SERVER__USERNAME", "")
API_PASS = os.environ.get("FREQTRADE__API_SERVER__PASSWORD", "")
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "30"))
REQUEST_TIMEOUT = float(os.environ.get("REQUEST_TIMEOUT", "10"))
HL_INFO_URL = os.environ.get("HL_INFO_URL", "http://hl-gateway:8080/accounting/info")
HL_FILLS_CACHE_SECONDS = float(os.environ.get("HL_FILLS_CACHE_SECONDS", "300"))
_HL_FILLS_CACHE: dict[str, tuple[float, list[dict]]] = {}
OVERLAYS_DIR = Path(os.environ.get("OVERLAYS_DIR", "/overlays"))
KILLERS_DB = Path(os.environ.get("KILLERS_DB", "/var/lib/killers/state.sqlite"))
LINEAGE_DB_DIR = Path(os.environ.get("LINEAGE_DB_DIR", "/var/lib/freqtrade-history"))
# Immutable records of ended epochs (#277), written by deploy/vps/archive_bot_epoch.py.
EPOCH_RECORDS_DIR = LINEAGE_DB_DIR / "epoch-records"
COVERAGE_INTERVAL_S = 600
# Live killers-receiver SQLite (target_orders / positions) — separate DB from
# the observer state.sqlite above. Empty => TP-ladder pill disabled (bar-only).
KILLERS_RECEIVER_DB = os.environ.get("KILLERS_RECEIVER_DB", "")

# Phase 5 / Gate constants
GATE1_TRADES, GATE1_DAYS, GATE1_PAIRS = 30, 14, 5
GATE2_PROFIT_BAND, GATE2_PF_BAND, GATE2_DD_MULT = 0.25, 0.20, 1.5
GATE3_LOSS_MULT, GATE3_CONSEC_LOSSES = 1.5, 5
CONCENTRATION_WARN, CONCENTRATION_DANGER = 0.40, 0.50

# How long since last successful poll before a bot is considered stale.
STALE_THRESHOLD_S = 60

def compute_booked_pct(amount, filled_entry_amount, nr_successful_entries=None):
    """Percentage exited from actual fills, with unknown quantities left null.

    Both quantities must come from filled orders: ``amount`` is filled entry
    quantity minus filled exits. Requested quantities include rounding and
    unfilled volume and must never be used as the denominator.
    """
    # Entry not yet complete (e.g. a resting/partial limit entry) → booked is
    # not meaningful yet; report None so the UI shows "100% open", not "booked".
    if nr_successful_entries is not None:
        try:
            if float(nr_successful_entries) < 1:
                return None
        except (TypeError, ValueError):
            return None
    try:
        ar = float(filled_entry_amount) if filled_entry_amount is not None else 0.0
        a = float(amount) if amount is not None else 0.0
    except (TypeError, ValueError):
        return None
    if not math.isfinite(a) or not math.isfinite(ar):
        return None
    if ar <= 0 or a <= 0:
        return None
    pct = (ar - a) / ar * 100.0
    if pct < 0:
        pct = 0.0
    elif pct > 100:
        pct = 100.0
    return round(pct, 1)


def booked_pct_from_fills(trade: dict) -> float | None:
    """Account for real partial fills, including canceled partial exits."""
    entry_side = "sell" if trade.get("is_short") else "buy"
    exit_side = "buy" if trade.get("is_short") else "sell"
    entered = exited = 0.0
    for order in trade.get("orders") or []:
        try:
            filled = float(order.get("filled") or 0)
        except (ValueError, TypeError):
            return None
        if not math.isfinite(filled) or filled < 0:
            return None
        side = str(order.get("ft_order_side") or "").lower()
        if side == entry_side:
            entered += filled
        elif side in {exit_side, "stoploss"}:
            exited += filled
        elif filled:
            return None
    try:
        entries = float(trade.get("nr_of_successful_entries") or 0)
        exits = float(trade.get("nr_of_successful_exits") or 0)
    except (ValueError, TypeError):
        return None
    if not entered:
        # A fully filled entry with no exits is unambiguous even on older
        # API responses that omit orders; any claimed exit needs fill data.
        return 0.0 if entries >= 1 and exits == 0 else None
    if (exits > 0 and not exited) or exited > entered:
        return None
    if exited == entered:
        return 100.0
    return compute_booked_pct(entered - exited, entered, entries)


def exit_fills(trade: dict, closed: bool | None = None) -> list[list]:
    """Realized P&L of a trade's filled exits: [[fill_ts_ms | None, usd], ...].

    A closed trade's total is ``profit_abs`` (all of its exits). An open
    trade's is Freqtrade's ``realized_profit``: its filled partial exits (TP
    rungs), since /status ``profit_abs`` marks only the size still open. Each
    filled exit is valued as Freqtrade's recalc_trade_from_orders values it:
    average entry price, open and close fees, and the funding booked since the
    previous exit when the order records carry it (/trades does, /status does
    not). Whatever has no fill time (the remainder, an exit without a
    timestamp) is booked at a closed trade's close, by which it was certainly
    realized (the pre-#185 attribution of every closed trade; Freqtrade stamps
    filled orders, so in practice only legacy records without orders take this
    path); an open trade returns it undated (None). ``closed`` defaults to the
    record's own ``is_open`` flag.
    """
    if closed is None:
        closed = trade.get("is_open") is False
    try:
        total = float(trade.get("profit_abs" if closed else "realized_profit"))
    except (TypeError, ValueError):
        return []
    if not math.isfinite(total):
        return []
    short = bool(trade.get("is_short"))
    entry_side = "sell" if short else "buy"
    fee_open = _quantity(trade.get("fee_open")) or 0.0
    fee_close = _quantity(trade.get("fee_close")) or 0.0
    held = cost = funding = 0.0
    avg = None
    fills: list[list] = []
    for order in trade.get("orders") or []:
        amount = _quantity(order.get("filled"))
        price = _quantity(order.get("safe_price"))
        # Freqtrade skips orders that are still open, even partially filled.
        if order.get("is_open") or not amount or not price:
            continue
        try:
            fee = float(order.get("funding_fee") or 0.0)
        except (TypeError, ValueError):
            fee = 0.0
        funding += fee if math.isfinite(fee) else 0.0
        amount -= _quantity(order.get("ft_fee_base")) or 0.0
        if str(order.get("ft_order_side") or "").lower() == entry_side:
            held += amount
            cost += amount * price
            if held > 0:
                avg = cost / held
            continue
        if avg is None:
            funding = 0.0  # nothing to value it against: it stays in the remainder
            continue
        # Like Freqtrade, value every exit at the average entry price, even
        # when its records exit more than entered (#184).
        held -= amount
        cost -= avg * amount
        open_value = amount * avg * (1 - fee_open if short else 1 + fee_open)
        close_value = amount * price * (1 + fee_close if short else 1 - fee_close)
        pnl = open_value - close_value if short else close_value - open_value
        fills.append([_parse_ts_ms(order.get("order_filled_timestamp")) or None, pnl + funding])
        funding = 0.0
    remainder = total - sum(pnl for _, pnl in fills)
    if abs(remainder) > 1e-6:  # below that it is Freqtrade's rounding
        fills.append([None, remainder])
    if closed:
        close_ts = _parse_ts_ms(trade.get("close_timestamp")) or None
        fills = [[ts or close_ts, pnl] for ts, pnl in fills]
    return fills


def killers_tp_ladder(db_path: str, *, strict: bool = False) -> dict[int, dict]:
    """Map {ft_trade_id: {tps_total, tps_hit, next_tp}} for OPEN killers
    positions, read from the live receiver.sqlite. Read-only, busy-timeout'd,
    and fully guarded: any failure (missing/locked DB, query error) returns {}
    so the caller degrades to a bar-only render and never fails the snapshot.
    """
    if not db_path or not Path(db_path).exists():
        if strict:
            raise FileNotFoundError("receiver target ledger unavailable")
        return {}
    try:
        conn = _sqlite.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = _sqlite.Row
        conn.execute("PRAGMA busy_timeout=2000")
        rows = conn.execute(
            "SELECT p.ft_trade_id AS ftid, t.idx AS idx, t.price AS price, t.state AS state "
            "FROM target_orders t JOIN positions p ON p.pos_id = t.pos_id "
            "WHERE p.state = 'open' AND p.ft_trade_id IS NOT NULL "
            "ORDER BY p.ft_trade_id, t.idx ASC"
        ).fetchall()
    except _sqlite.Error:
        if strict:
            raise
        return {}
    finally:
        try:
            conn.close()
        except Exception:
            pass
    by_trade: dict[int, list] = {}
    for r in rows:
        by_trade.setdefault(int(r["ftid"]), []).append(r)
    out: dict[int, dict] = {}
    for ftid, rungs in by_trade.items():
        active = [x for x in rungs if x["state"] == "active"]
        pending = [x for x in rungs if x["state"] == "pending"]
        counts = {state: sum(x["state"] == state for x in rungs)
                  for state in {x["state"] for x in rungs}}
        failure = any(counts.get(state) for state in ("rejected", "blocked"))
        known_states = {"active", "pending", "filled", "cancelled", "skipped",
                        "rejected", "blocked"}
        uncertain = any(state not in known_states for state in counts)
        if failure:
            status = "degraded" if active else "blocked"
        elif uncertain:
            status = "degraded"
        elif active:
            status = "active"
        elif pending:
            status = "pending"
        elif counts.get("filled", 0) == len(rungs):
            status = "complete"
        elif all(state in {"filled", "cancelled", "skipped"} for state in counts):
            status = "cancelled"
        else:
            status = "unknown"
        out[ftid] = {
            "tps_total": len(rungs),
            "tps_hit": sum(1 for x in rungs if x["state"] == "filled"),
            # A planned target is not an active exchange order.
            "next_tp": active[0]["price"] if active else None,
            "planned_next_tp": pending[0]["price"] if pending else None,
            "status": status,
            "counts": counts,
            "levels": [{"price": x["price"], "state": x["state"], "label": f"TP {x['idx'] + 1}"} for x in rungs],
        }
    return out


def _tp_execution_health(open_trades: list[dict], ladders: dict[int, dict],
                         ledger_error: str | None = None) -> dict:
    issues = []
    for trade in open_trades:
        if not int(trade.get("nr_of_successful_entries") or 0):
            continue
        ladder = ladders.get(trade.get("trade_id"))
        status = (ladder or {}).get("status", "unavailable")
        if status in {"active", "complete"}:
            continue
        issues.append({
            "trade_id": trade.get("trade_id"), "pair": trade.get("pair"),
            "status": status,
            "severity": "critical" if status == "blocked" else "warning",
            "counts": (ladder or {}).get("counts", {}),
        })
    severity = ("critical" if any(i["severity"] == "critical" for i in issues)
                else "warning" if issues else "ok")
    return {
        "status": severity,
        "label": (f"{len(issues)} position(s) need TP execution review" if issues
                  else "no TP execution fault observed"),
        "issues": issues, "ledger_error": ledger_error,
    }


_cache: dict[str, Any] = {
    "last_poll_started_at": None,
    "last_poll_finished_at": None,
    "bots": {},
    "errors": {},
    # Maps bot_key → unix timestamp of last successful (reachable=True) poll.
    "last_reachable_at": {},
}
# Complete epoch trade ledgers stay server-side so /api/state remains compact.
_trade_cache: dict[str, list[dict]] = {}
# First dashboard observation of a fill when the API lacks a fill timestamp.
_fill_seen_at: dict[tuple[str, Any], float] = {}
# Closed live trades owned by neither a record nor a running epoch; slow cadence.
_epoch_coverage: dict[str, Any] = {"checked_at": None, "uncovered": [], "unverified": []}
# What a snapshot withholds when record ownership moved under it (#277): closed
# history only. Open positions, stop risk and protection evidence stay.
_HISTORICAL_FIELDS = ("stats", "recent_trades", "per_pair", "expectancy", "concentration",
                      "realized_events", "equity_realized", "equity_live", "drawdown_realized",
                      "drawdown_curve", "delta_24h", "gate1", "gate2", "gate3")
_REALIZED_PNL_FIELDS = ("closed", "closed_trades", "partial_exits", "all_coin", "closed_pct", "all_pct")


def _records() -> epoch_records.Records:
    return epoch_records.load_records(EPOCH_RECORDS_DIR, {b["key"] for b in BOTS})


def _cached_bots(owned: frozenset) -> dict:
    """Cached running snapshots that never count a trade twice, or not at all (#277).

    Each snapshot carries the closed trades it counted and those it left to a
    record (``_ledger``, built with it). If records changed since, while the
    bot awaits its next successful poll or stays unreachable on its last
    measurements, its closed history is withheld until a poll recomputes it.
    """
    out = {}
    for key, snap in _cache.get("bots", {}).items():
        counted, excluded = snap.get("_ledger") or (frozenset(), frozenset())
        snap = {k: v for k, v in snap.items() if k != "_ledger"}
        if counted & owned or excluded - owned:
            snap.update(dict.fromkeys(_HISTORICAL_FIELDS), measurements_withheld=True)
            snap["pnl"] = {**(snap.get("pnl") or {}), **dict.fromkeys(_REALIZED_PNL_FIELDS)}
            snap["history"] = {**(snap.get("history") or {}), "complete": False,
                               "error": "Epoch records changed since the last successful poll; "
                                        "closed-trade results return with the next one"}
        out[key] = snap
    return out

def _served_bots(records: epoch_records.Records) -> dict:
    """Running snapshots plus each stopped epoch's frozen one: /api/state and the widget (#280)."""
    return {**_cached_bots(records.owned),
            **{rid: record["snapshot"] for rid, record in records.by_id.items()}}


# ── Events store ──────────────────────────────────────────────────────────────
# events.yml lives alongside app.py.  We cache in module scope and hot-reload
# when the file modtime changes — no restart required.
_EVENTS_PATH = Path(__file__).parent / "events.yml"
_events_cache: dict[str, Any] = {"mtime": 0.0, "data": []}


def _load_events() -> list[dict]:
    """Load and cache fleet events from events.yml.

    Contract: each entry has {bot, ts, label, kind}.  Returns a list of dicts
    ready for JSON serialisation.  Hot-reloads on file modtime change so the
    operator can append events live without restarting the container.
    """
    try:
        mtime = _EVENTS_PATH.stat().st_mtime
    except FileNotFoundError:
        return []
    if mtime != _events_cache["mtime"]:
        try:
            with open(_EVENTS_PATH) as f:
                raw = yaml.safe_load(f) or []
            _events_cache["data"] = [
                {"bot": e.get("bot", "fleet"), "ts": str(e.get("ts", "")),
                 "label": str(e.get("label", "")), "kind": str(e.get("kind", "milestone"))}
                for e in raw if isinstance(e, dict)
            ]
            _events_cache["mtime"] = mtime
        except Exception as exc:
            log.warning("events.yml parse error: %s", exc)
    return _events_cache["data"]


def _global_events() -> list[dict]:
    """Return global events feed sorted newest-first."""
    events = _load_events()
    return sorted(events, key=lambda e: e["ts"], reverse=True)


def _bot_events(bot_key: str) -> list[dict]:
    """Return events for a specific bot, oldest-first (for equity chart annotations)."""
    events = _load_events()
    return sorted([e for e in events if e.get("bot") == bot_key], key=lambda e: e["ts"])


# ── HTTP ───────────────────────────────────────────────────────────────────
# Per-bot Freqtrade API credentials, keyed by the host in each bot's url (the
# container name on the compose network). Mirrors api_utils.SERVICE_API_SLUGS;
# the dashboard is built from its own context and cannot import it, so
# tests/test_fleet_hardening_2026_08_30.py locks the two together with compose.
# A bot with no per-bot secret issued falls through to the shared pair, so
# adoption is incremental and a fleet with none set behaves as it always did.
SERVICE_API_SLUGS = {
    "ft-keltner-bounce": "KELTNER",
    "keltnerbouncev1": "KELTNER",
    "ft-funding-fade": "FUNDINGFADE",
    "fundingfadev1": "FUNDINGFADE",
    "ft-oi-trend-pullback": "OITREND",
    "oi-trend-pullback": "OITREND",
    "ft-killers-scalp": "KILLERS",
    "ft-krw-open": "KILLERS",
    "ft-short-keltner-hl-live": "SHORTKELTNER",
    "ft-upbit-fade-hl": "UPBITFADE",
}


def _api_auth(url: str) -> tuple[str, str]:
    """Credentials for one bot: its own if issued, else the fleet pair."""
    host = urlparse(url).hostname or ""
    slug = SERVICE_API_SLUGS.get(host)
    if slug:
        user = os.environ.get(f"FT_API_USER_{slug}")
        password = os.environ.get(f"FT_API_PASS_{slug}")
        if user and password:
            return (user, password)
    return (API_USER, API_PASS)


async def _get(client: httpx.AsyncClient, url: str, path: str) -> tuple[Any, str | None]:
    # Live RPC price/balance reads can wait 12s for gateway capacity plus 15s
    # upstream. Keep their observer deadline outside that bounded request.
    timeout = REQUEST_TIMEOUT
    if path in {"profit", "status", "balance"} and any(
        b["url"] == url and b.get("venue") == "hyperliquid" for b in BOTS
    ):
        timeout = max(timeout, 30.0)
    try:
        r = await client.get(f"{url}/api/v1/{path}", auth=_api_auth(url), timeout=timeout)
        if r.status_code == 200:
            return r.json(), None
        return None, f"HTTP {r.status_code}"
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _receiver_headers(bot: dict) -> dict[str, str]:
    """Bearer header for a bot's signal receiver, empty when unconfigured.

    The receivers authenticate every route but /healthz. Each has its own
    token so a leak of one cannot drive the other funded account, hence the
    per-bot env name rather than one shared value.
    """
    env_name = bot.get("receiver_token_env")
    token = os.environ.get(env_name, "").strip() if env_name else ""
    return {"Authorization": f"Bearer {token}"} if token else {}


async def _get_plain(
    client: httpx.AsyncClient,
    url: str,
    path: str,
    headers: dict[str, str] | None = None,
) -> tuple[Any, str | None]:
    """GET a dashboard-adjacent service without the Freqtrade URL prefix."""
    try:
        r = await client.get(
            f"{url}/{path.lstrip('/')}", timeout=REQUEST_TIMEOUT, headers=headers
        )
        if r.status_code == 200:
            return r.json(), None
        return None, f"HTTP {r.status_code}"
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


async def _hyperliquid_user_fills(
    client: httpx.AsyncClient, bot: dict
) -> tuple[list[dict] | None, str | None]:
    """Read account fills through the observation-only gateway path."""
    env_name = bot.get("wallet_env")
    wallet = os.environ.get(env_name, "").strip() if env_name else ""
    if bot.get("venue") != "hyperliquid":
        return [], None
    if not wallet:
        return None, "Hyperliquid wallet address unavailable"
    cached = _HL_FILLS_CACHE.get(wallet)
    if cached and time.time() - cached[0] < HL_FILLS_CACHE_SECONDS:
        return cached[1], None
    try:
        response = await client.post(
            HL_INFO_URL,
            json={"type": "userFills", "user": wallet},
            timeout=max(REQUEST_TIMEOUT, 30.0),
        )
        if response.status_code != 200:
            return None, f"Hyperliquid fills HTTP {response.status_code}"
        payload = response.json()
        if isinstance(payload, list):
            _HL_FILLS_CACHE[wallet] = (time.time(), payload)
            return payload, None
        return None, "invalid Hyperliquid fills"
    except Exception as exc:
        return None, f"Hyperliquid fills {type(exc).__name__}: {exc}"


async def _fetch_epoch_trades(
    client: httpx.AsyncClient,
    bot: dict,
    epoch_start_ts_ms: int,
    page_size: int = 100,
    max_pages: int = 250,
) -> tuple[list[dict], bool, str | None]:
    """Fetch complete closed-trade history for an epoch using API pagination.

    Freqtrade returns newest trades first. We stop once a page crosses the
    epoch boundary, or when the API reports/returns the end of history.
    """
    collected: list[dict] = []
    seen: set[Any] = set()
    for page in range(max_pages):
        offset = page * page_size
        payload, err = await _get(
            client, bot["url"],
            f"trades?limit={page_size}&offset={offset}&order_by_id=false",
        )
        if err:
            return collected, False, err
        rows = (payload or {}).get("trades", [])
        if not isinstance(rows, list):
            return collected, False, "malformed trades payload"
        crossed_epoch = False
        for trade in rows:
            if trade.get("is_open"):
                continue
            close_ts = int(trade.get("close_timestamp") or 0)
            if epoch_start_ts_ms and close_ts < epoch_start_ts_ms:
                crossed_epoch = True
                continue
            identity = trade.get("trade_id") or (
                trade.get("pair"), trade.get("open_timestamp"), close_ts
            )
            if identity not in seen:
                seen.add(identity)
                collected.append(trade)

        # `trades_count` is the current page length in Freqtrade 2026.7.
        # Only `total_trades` describes the full result set.
        total = (payload or {}).get("total_trades")
        reached_total = total is not None and offset + len(rows) >= int(total)
        if crossed_epoch or len(rows) < page_size or reached_total:
            return collected, True, None
    return collected, False, f"trade history exceeded {max_pages * page_size} rows"


def _retain_complete_history(
    bot_key: str, fetched: list[dict], complete: bool
) -> tuple[list[dict], bool]:
    """Never let a partial network result overwrite a complete ledger."""
    if complete:
        _trade_cache[bot_key] = fetched
        return fetched, False
    cached = _trade_cache.get(bot_key)
    return (cached if cached is not None else []), cached is not None


# ── Computations ───────────────────────────────────────────────────────────
def _per_pair_pnl(trades: list[dict], epoch_start_ts_ms: int = 0) -> list[dict]:
    """Closed trades by pair. ``pnl``, ``trades`` and ``wins`` are whole-trade;
    ``realized`` counts only exits filled inside the epoch."""
    agg: dict[str, dict] = defaultdict(
        lambda: {"pair": "", "trades": 0, "pnl": 0.0, "wins": 0, "realized": 0.0})
    for t in trades:
        p = t.get("pair", "?")
        agg[p]["pair"] = p
        agg[p]["trades"] += 1
        agg[p]["pnl"] += t.get("profit_abs", 0.0) or 0.0
        agg[p]["realized"] += sum(pnl for _, pnl in _realized_events([t], [], epoch_start_ts_ms))
        if (t.get("profit_abs") or 0.0) > 0:
            agg[p]["wins"] += 1
    return sorted(agg.values(), key=lambda r: r["pnl"], reverse=True)


def _concentration(per_pair: list[dict], total_pnl: float) -> dict:
    """Surface single-pair P&L concentration risk.

    Use the *gross* positive contribution as the denominator for the share
    ratio so it can't exceed 100% when other pairs lose money. Without this,
    a winner-among-losers shows ratios > 1 (e.g. ZEC carries 127%) which
    reads as a math error.

    The ex-top P&L is reported in dollars regardless — that's the honest
    number for "what's left if the top pair vanishes".
    """
    if not per_pair:
        return {"top_pair": None, "top_share": 0.0, "ex_top_pnl": 0.0, "warn": "ok"}
    top = per_pair[0]
    if top["pnl"] <= 0:
        # No profitable pair — concentration metric is meaningless, but show
        # the leader so the card isn't blank when the bot is in drawdown.
        return {
            "top_pair": top["pair"], "top_pair_trades": top["trades"],
            "top_pair_pnl": round(top["pnl"], 2),
            "top_share": 0.0,
            "ex_top_pnl": round(total_pnl - top["pnl"], 2),
            "warn": "ok",
        }
    gross_positive = sum(p["pnl"] for p in per_pair if p["pnl"] > 0)
    top_share = top["pnl"] / gross_positive if gross_positive else 0
    warn = "danger" if top_share >= CONCENTRATION_DANGER else ("warn" if top_share >= CONCENTRATION_WARN else "ok")
    return {
        "top_pair": top["pair"], "top_pair_trades": top["trades"],
        "top_pair_pnl": round(top["pnl"], 2),
        "top_share": round(top_share, 3),
        "ex_top_pnl": round(total_pnl - top["pnl"], 2),
        "warn": warn,
    }


def _expectancy(trades: list[dict]) -> dict:
    closed = [t for t in trades if not t.get("is_open")]
    wins = [t["profit_abs"] for t in closed if (t.get("profit_abs") or 0) > 0]
    losses = [t["profit_abs"] for t in closed if (t.get("profit_abs") or 0) < 0]
    n = len(closed)
    if n == 0:
        return {"sample": 0, "avg_win": 0, "avg_loss": 0, "payoff": None, "expectancy": 0}
    avg_w = sum(wins) / len(wins) if wins else 0.0
    avg_l = sum(losses) / len(losses) if losses else 0.0
    payoff = (avg_w / abs(avg_l)) if avg_l else None
    win_rate = len(wins) / n if n else 0
    return {
        "sample": n,
        "avg_win": round(avg_w, 4),
        "avg_loss": round(avg_l, 4),
        "payoff": round(payoff, 2) if payoff else None,
        "expectancy": round((win_rate * avg_w) + ((1 - win_rate) * avg_l), 4),
    }


def _consec_losses(trades: list[dict]) -> int:
    streak = 0
    for t in sorted(trades, key=lambda x: x.get("close_timestamp") or 0, reverse=True):
        if t.get("is_open"):
            continue
        if (t.get("profit_abs") or 0) < 0:
            streak += 1
        else:
            break
    return streak


def _gate1(trades: list[dict], days_running: float) -> dict:
    """Gate 1: minimum sample checks.

    Adds `blocked_on` to each sub-key: a human-readable string when the gate
    is not yet met, null when it passes.
    """
    closed = [t for t in trades if not t.get("is_open")]
    pairs = {t.get("pair") for t in closed if t.get("pair")}
    trade_ok = len(closed) >= GATE1_TRADES
    days_ok = days_running >= GATE1_DAYS
    pairs_ok = len(pairs) >= GATE1_PAIRS
    return {
        "trades": {
            "actual": len(closed), "target": GATE1_TRADES, "ok": trade_ok,
            "pct": min(100, len(closed) / GATE1_TRADES * 100),
            "blocked_on": (f"{GATE1_TRADES - len(closed)} more trades" if not trade_ok else None),
        },
        "days": {
            "actual": round(days_running, 1), "target": GATE1_DAYS, "ok": days_ok,
            "pct": min(100, days_running / GATE1_DAYS * 100),
            "blocked_on": (f"{GATE1_DAYS - days_running:.1f} more days" if not days_ok else None),
        },
        "pairs": {
            "actual": len(pairs), "target": GATE1_PAIRS, "ok": pairs_ok,
            "pct": min(100, len(pairs) / GATE1_PAIRS * 100),
            "blocked_on": (f"{GATE1_PAIRS - len(pairs)} more pairs" if not pairs_ok else None),
        },
    }


def _gate2(epoch_pnl: dict, epoch_stats: dict, days_running: float, baseline: dict) -> dict:
    """Gate 2: calibration checks (profit, profit-factor, drawdown).

    Adds `blocked_on` to each sub-key: human string when failing, null when ok.
    """
    actual_pct = float(epoch_pnl.get("all_pct") or 0.0)
    expected_pct = baseline["annual_return_pct"] * (days_running / 365) if days_running > 0 else 0
    profit_lower = round(expected_pct * (1 - GATE2_PROFIT_BAND), 2)
    profit_upper = round(expected_pct * (1 + GATE2_PROFIT_BAND), 2)
    profit_status = ("n/a" if expected_pct == 0
                     else "cold" if actual_pct < profit_lower
                     else "hot" if actual_pct > profit_upper
                     else "ok")
    profit_ok = profit_status == "ok"
    delta_pp = round(actual_pct - expected_pct, 2)
    profit_b = {
        "actual_pct": round(actual_pct, 2), "expected_pct": round(expected_pct, 2),
        "lower": profit_lower, "upper": profit_upper, "status": profit_status,
        "blocked_on": (f"outside ±25% band · {delta_pp:+.1f}pp vs expected"
                       if not profit_ok and profit_status != "n/a" else None),
    }

    pf_actual = epoch_stats.get("profit_factor")
    pf_lower = round(baseline["profit_factor"] * (1 - GATE2_PF_BAND), 2)
    pf_upper = round(baseline["profit_factor"] * (1 + GATE2_PF_BAND), 2)
    pf_status = ("n/a" if pf_actual is None
                 else "cold" if pf_actual < pf_lower
                 else "hot" if pf_actual > pf_upper
                 else "ok")
    pf_ok = pf_status == "ok"
    pf_b = {
        "actual": round(pf_actual, 2) if pf_actual else None,
        "expected": baseline["profit_factor"],
        "lower": pf_lower, "upper": pf_upper, "status": pf_status,
        "blocked_on": (f"outside ±20% band · need {pf_lower:.2f} to {pf_upper:.2f}"
                       if not pf_ok and pf_status != "n/a" else None),
    }

    dd_actual = float(epoch_stats.get("max_drawdown") or 0.0) * 100
    dd_cap = baseline["max_dd_pct"] * GATE2_DD_MULT
    dd_status = "breach" if dd_actual > dd_cap else "hot" if dd_actual > baseline["max_dd_pct"] else "ok"
    dd_ok = dd_status == "ok"
    dd_b = {
        "actual_pct": round(dd_actual, 2), "expected_pct": baseline["max_dd_pct"],
        "cap_pct": round(dd_cap, 2), "status": dd_status,
        "blocked_on": (f"DD {dd_actual / baseline['max_dd_pct']:.1f}× backtest · cap 1.5×"
                       if not dd_ok else None),
    }
    return {"profit": profit_b, "pf": pf_b, "dd": dd_b}


def _gate3(trades: list[dict], baseline: dict) -> dict:
    """Gate 3: tail-risk checks (worst trade, consec losses, force exits).

    Adds `blocked_on` to each sub-key.
    """
    closed = [t for t in trades if not t.get("is_open")]
    worst = min((t.get("profit_pct", 0) or 0) for t in closed) if closed else 0
    worst_cap = baseline["worst_trade_pct"] * GATE3_LOSS_MULT
    force_exits = sum(1 for t in closed if "force" in (t.get("exit_reason") or "").lower())
    consec = _consec_losses(closed)
    worst_ok = worst >= worst_cap
    consec_ok = consec <= GATE3_CONSEC_LOSSES
    force_ok = force_exits == 0
    return {
        "worst_trade_pct": {
            "actual": round(worst, 2), "cap": round(worst_cap, 2), "ok": worst_ok,
            "blocked_on": (f"worst trade {worst:.1f}% · cap {worst_cap:.1f}%"
                           if not worst_ok else None),
        },
        "consec_losses": {
            "actual": consec, "cap": GATE3_CONSEC_LOSSES, "ok": consec_ok,
            "blocked_on": (f"{consec} consecutive losses · cap {GATE3_CONSEC_LOSSES}"
                           if not consec_ok else None),
        },
        "force_exits": {
            "actual": force_exits, "cap": 0, "ok": force_ok,
            "blocked_on": (f"{force_exits} force-exit(s) detected" if not force_ok else None),
        },
    }


_RESTING_ORDER_STATUSES = {"open", "new", "partially_filled"}
_UNFILLED_TIMEOUT_UNIT_MS = {"minutes": 60_000, "seconds": 1_000}


def _quantity(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _entry_state(trade: dict, cfg: dict | None) -> dict:
    """Entry fill state from Freqtrade's order records.

    ``pending``: an entry order rests and nothing has filled, so there is no
    position yet. ``partial``: an entry order rests and some quantity filled.
    ``filled``: no entry order rests, or the filled quantity already covers
    the request. ``unknown``: no entry order rests and nothing filled, or the
    response has no order records for an empty trade.

    The filled quantity is the larger of the trade amount and the summed
    order fills: Hyperliquid can report the trade amount before an order
    record's ``filled`` catches up, and a trade holding quantity is never
    pending. ``cancellable`` is true only for a pending entry whose trade
    amount is 0 and whose every entry order reports ``filled`` 0.
    The expiry is Freqtrade's ``unfilledtimeout.entry`` from order placement.
    """
    side = "sell" if trade.get("is_short") else "buy"
    amount = _quantity(trade.get("amount")) or 0.0
    orders = trade.get("orders")
    if not isinstance(orders, list):
        return {"state": "filled" if amount > 0 else "unknown", "side": side}
    entries = [o for o in orders if str(o.get("ft_order_side") or "").lower() == side]
    resting = [o for o in entries if o.get("is_open") is True
               or str(o.get("status") or "").lower() in _RESTING_ORDER_STATUSES]
    order_fills = [_quantity(o.get("filled")) for o in entries]
    filled = max(amount, sum(f or 0.0 for f in order_fills))
    if not resting:
        return {"state": "filled" if filled > 0 else "unknown", "side": side}
    order = resting[-1]
    requested = _quantity(trade.get("amount_requested")) or _quantity(order.get("amount"))
    if filled > 0 and requested and filled >= requested:
        return {"state": "filled", "side": side}
    placed = _quantity(order.get("order_timestamp"))
    timeout = (cfg or {}).get("unfilledtimeout") or {}
    unit_ms = _UNFILLED_TIMEOUT_UNIT_MS.get(str(timeout.get("unit") or "minutes"))
    limit = _quantity(timeout.get("entry"))
    return {
        "state": "partial" if filled > 0 else "pending",
        "side": side,
        "order_id": order.get("order_id"),
        "order_type": order.get("order_type"),
        "price": _quantity(order.get("price")) or _quantity(trade.get("open_rate")),
        "requested": requested,
        "filled": filled,
        "placed_ts": placed,
        "expires_ts": (placed + limit * unit_ms) if placed and limit and unit_ms else None,
        "cancellable": filled == 0 and all(f == 0 for f in order_fills),
    }


def _tagged_stop(enter_tag) -> float | None:
    """Stop the signal receiver posted at entry (``...|sl:<price>`` in enter_tag)."""
    if not isinstance(enter_tag, str):
        return None
    for part in enter_tag.split("|"):
        if part.startswith("sl:"):
            value = _quantity(part[3:])
            return value if value else None
    return None


def _capital_at_risk(open_trades: list[dict]) -> dict:
    # An unfilled entry order holds no position: no notional and no stop risk.
    open_trades = [t for t in open_trades if (_quantity(t.get("amount")) or 0.0) > 0]
    if not open_trades:
        return {"abs_loss": 0.0, "open_count": 0, "open_notional": 0.0}
    risk = 0.0
    notional = 0.0
    for t in open_trades:
        stake = t.get("stake_amount") or 0.0
        sl = t.get("stop_loss_ratio") or 0.0
        risk += stake * abs(sl)
        notional += abs(float(t.get("amount") or 0) * float(t.get("current_rate") or t.get("open_rate") or 0))
    return {"abs_loss": round(risk, 2), "open_count": len(open_trades), "open_notional": round(notional, 2)}


def _split_open_trade_records(
    open_trades: list[dict], is_dry_run: bool
) -> tuple[list[dict], list[dict]]:
    """Separate real exposure from dry-run records inherited by a live bot.

    Freqtrade stores simulated entry order ids with a ``dry_run_`` prefix. If
    the same database is later reopened with ``dry_run=false``, the API reports
    the simulated trade as open even though the exchange wallet owns no asset.
    Counting that record as live exposure corrupts P&L and makes the live bot
    repeatedly attempt impossible stop/exit orders.
    """
    if is_dry_run:
        return list(open_trades), []

    exposure: list[dict] = []
    issues: list[dict] = []
    for trade in open_trades:
        orders = trade.get("orders") or []
        simulated_orders = [
            order for order in orders
            if str(order.get("order_id") or "").lower().startswith("dry_run_")
        ]
        if simulated_orders:
            issues.append({
                "kind": "dry-run-record-in-live-db",
                "severity": "critical",
                "trade_id": trade.get("trade_id"),
                "pair": trade.get("pair"),
                "open_date": trade.get("open_date"),
                "open_timestamp": trade.get("open_timestamp"),
                "reported_profit_pct": trade.get("profit_pct"),
                "reported_profit_abs": trade.get("profit_abs"),
                "detail": (
                    "simulated entry record inherited by a live process; "
                    "excluded from exposure and marked P&L"
                ),
            })
            continue
        exposure.append(trade)
    return exposure, issues


def _equity_curve_live(
    closed_trades: list[dict],
    open_trades: list[dict],
    starting_capital: float,
    bot_start_ts_ms: int,
    now_ms: int | None = None,
) -> list[list]:
    """Return [[ts_ms, equity_usd], ...] from launch onward.

    Always seeds with [bot_start_ts_ms, starting_capital] so the curve renders
    even before the first trade closes. Trades from an earlier epoch are
    excluded and the result is kept chronological. Closed trades stack. A
    final synthetic point at 'now' includes unrealized P&L from open trades
    so the live tip reflects the wallet right now. ``now_ms`` freezes 'now'
    at a stopped epoch's end.
    """
    out: list[list] = []
    if bot_start_ts_ms:
        out.append([bot_start_ts_ms, round(starting_capital, 4)])
    pts = sorted(
        [(t.get("close_timestamp") or 0, float(t.get("profit_abs") or 0)) for t in closed_trades],
        key=lambda x: x[0],
    )
    cum = 0.0
    for ts, pnl in pts:
        if not ts or (bot_start_ts_ms and ts < bot_start_ts_ms):
            continue
        cum += pnl
        out.append([ts, round(starting_capital + cum, 4)])
    unrealized = sum(float(t.get("profit_abs") or 0) for t in open_trades)
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    if out and now_ms > out[-1][0]:
        # Carry realized P&L forward. The open mark belongs only at now;
        # connecting the last close straight to it fabricates a return path.
        out.append([now_ms, round(starting_capital + cum, 4)])
    if unrealized:
        out.append([now_ms, round(starting_capital + cum + unrealized, 4)])
    return sorted(out, key=lambda point: point[0])


def _drawdown_curve(equity: list[list]) -> list[list]:
    """Underwater chart: % below running peak."""
    if not equity:
        return []
    peak = equity[0][1]
    out = []
    for ts, v in equity:
        if v > peak:
            peak = v
        dd = ((v - peak) / peak * 100) if peak else 0
        out.append([ts, round(dd, 4)])
    return out


def _realized_events(
    closed_trades: list[dict], open_trades: list[dict], epoch_start_ts_ms: int = 0
) -> list[list]:
    """Realized P&L by fill time inside the epoch: [[ts_ms | None, usd], ...].

    Exits of closed trades plus the booked partial exits of open trades. An
    amount without a fill time stays None: it is booked by now, and no earlier
    date is claimed for it.
    """
    fills = [fill for t in closed_trades for fill in exit_fills(t, closed=True)]
    fills += [fill for t in open_trades for fill in exit_fills(t, closed=False)]
    return [fill for fill in fills if fill[0] is None or fill[0] >= epoch_start_ts_ms]


def _event_rows(events: list[list], now_ms: int | None = None) -> list[dict]:
    """Realized events as the trade-shaped rows the equity curve stacks."""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    return [{"close_timestamp": ts or now_ms, "profit_abs": pnl} for ts, pnl in events]


def _execution_days(trades: list[dict], now_ms: int) -> dict | None:
    """Sparse UTC dates for completed trades. Never turn incomplete rows into flat days."""
    days = {}
    today = now_ms // 86_400_000
    for trade in trades:
        stamp = trade.get("close_timestamp")
        if not isinstance(stamp, (float, int)) or not math.isfinite(stamp) or not 0 < stamp <= now_ms:
            return None
        day = int(stamp // 86_400_000)
        if day <= today - 90:
            continue
        pnl = trade.get("profit_abs")
        if not isinstance(pnl, (float, int)) or not math.isfinite(pnl):
            return None
        row = days.setdefault(str(day), {"count": 0, "wins": 0, "profit": 0., "loss": 0.})
        row["count"] += 1
        row["wins"] += int(pnl > 0)
        row["profit"] += max(0, pnl)
        row["loss"] += max(0, -pnl)
    return days


def _epoch_stats(
    closed_trades: list[dict],
    open_trades: list[dict],
    starting_capital: float,
    epoch_start_ts_ms: int = 0,
) -> tuple[dict, dict, float]:
    """Derive every displayed performance metric from the active epoch.

    ``closed`` is realized P&L by fill time inside the epoch: exits of closed
    trades plus the booked partial exits of open trades. ``unrealized`` marks
    only the size still open. Trade-level statistics count closed trades alone.
    """
    closed_pnl = sum(float(t.get("profit_abs") or 0) for t in closed_trades)
    realized = sum(pnl for _, pnl in _realized_events(closed_trades, open_trades, epoch_start_ts_ms))
    partial_pnl = sum(pnl for _, pnl in _realized_events([], open_trades, epoch_start_ts_ms))
    unrealized = sum(float(t.get("profit_abs") or 0) for t in open_trades)
    all_pnl = realized + unrealized
    wins = [t for t in closed_trades if float(t.get("profit_abs") or 0) > 0]
    losses = [t for t in closed_trades if float(t.get("profit_abs") or 0) < 0]
    gross_profit = sum(float(t.get("profit_abs") or 0) for t in wins)
    gross_loss = abs(sum(float(t.get("profit_abs") or 0) for t in losses))
    durations = [float(t.get("trade_duration")) for t in closed_trades
                 if t.get("trade_duration") is not None]
    per_pair = _per_pair_pnl(closed_trades)
    pnl = {
        "closed": round(realized, 2),
        "closed_trades": round(closed_pnl, 2),
        "partial_exits": round(partial_pnl, 2),
        "unrealized": round(unrealized, 2),
        "all_coin": round(all_pnl, 2),
        "closed_pct": round(realized / starting_capital * 100, 2) if starting_capital else 0.0,
        "unrealized_pct": round(unrealized / starting_capital * 100, 2) if starting_capital else 0.0,
        "all_pct": round(all_pnl / starting_capital * 100, 2) if starting_capital else 0.0,
    }
    stats = {
        "trade_count": len(closed_trades) + len(open_trades),
        "closed_trade_count": len(closed_trades),
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "winrate": len(wins) / len(closed_trades) if closed_trades else 0.0,
        "profit_factor": round(gross_profit / gross_loss, 4) if gross_loss else None,
        "gross_profit": round(gross_profit, 4),
        "gross_loss": round(gross_loss, 4),
        "sharpe": None,
        "sortino": None,
        "max_drawdown": 0.0,
        "best_pair": per_pair[0]["pair"] if per_pair else None,
        "best_pair_pct": None,
        "avg_duration": round(sum(durations) / len(durations), 1) if durations else None,
        "scope": "epoch",
    }
    return pnl, stats, closed_pnl


def _parse_ts_ms(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return int(value if value > 1e12 else value * 1000)
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() * 1000)
    except (ValueError, TypeError):
        return None


def _timeframe_seconds(timeframe: str | None) -> int:
    match = re.fullmatch(r"(\d+)([mhdw])", timeframe or "")
    if not match:
        return 300
    amount, unit = int(match.group(1)), match.group(2)
    return amount * {"m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]


def _candle_readiness(bot: dict, payload: dict | None, timeframe: str | None) -> dict:
    """Summarize the latest analyzed dataframe into an operator-facing gate."""
    if not payload:
        return {
            "status": "unavailable", "label": "feed unavailable",
            "detail": "pair telemetry endpoint returned no data",
            "gate": bot.get("entry_gate_label"), "healthy": False,
        }
    columns = payload.get("columns") or []
    rows = payload.get("data") or []
    mapped = [dict(zip(columns, row)) for row in rows if isinstance(row, list)]
    latest = mapped[-1] if mapped else {}
    analyzed_ts = _parse_ts_ms(payload.get("last_analyzed_ts") or payload.get("last_analyzed"))
    candle_ts = _parse_ts_ms(payload.get("data_stop_ts") or latest.get("date"))
    age_s = max(0, int(time.time() - analyzed_ts / 1000)) if analyzed_ts else None
    healthy = age_s is not None and age_s <= max(180, _timeframe_seconds(timeframe) * 2)

    signal_rows = [r for r in mapped if (r.get("enter_long") or r.get("enter_short"))]
    # Old executors omit the pre-BTC column. Do not turn a missing feed into zero vetoes.
    funnel = None
    if (mapped and ("enter_long" in columns or "enter_short" in columns)
            and all(r.get("entry_candidate") in (0, 1) for r in mapped)
            and all(r["entry_candidate"] for r in signal_rows)):
        funnel = {"bars": len(mapped), "candidates": sum(r["entry_candidate"] for r in mapped),
                  "signals": len(signal_rows)}
    last_signal_ts = _parse_ts_ms(signal_rows[-1].get("date")) if signal_rows else None
    status, label = ("ready", "feed fresh · scanning") if healthy else ("stale", "analysis stale")
    detail = bot.get("entry_gate_label") or "waiting for entry conditions"
    if bot["key"] == "oi-trend":
        growth = latest.get("oi_growth")
        btc_trend = latest.get("btc_trend")
        threshold = latest.get("oi_min_growth")
        if growth is None or (isinstance(growth, float) and math.isnan(growth)):
            status, label, detail = "warming", "building OI baseline", "fresh 45-minute OI baseline not ready"
        elif not isinstance(threshold, (int, float)) or not math.isfinite(threshold):
            status, label, detail = "unavailable", "OI threshold unavailable", "executor threshold telemetry not available"
        elif float(growth) < threshold:
            status, label = "blocked", "entry gate blocked"
            detail = f"OI growth {float(growth) * 100:.2f}% · needs {threshold * 100:.2f}%"
        elif float(btc_trend or 0) != 1:
            status, label = "blocked", "entry gate blocked"
            detail = "OI gate passed · BTC trend gate blocked"
        else:
            detail = "OI and BTC gates passed · waiting for EMA20 reclaim"
    signal_age_s = (time.time() - last_signal_ts / 1000) if last_signal_ts else None
    if signal_age_s is not None and signal_age_s <= _timeframe_seconds(timeframe) * 2:
        label = "signal observed"
    return {
        "status": status, "label": label, "detail": detail,
        "gate": bot.get("entry_gate_label"), "healthy": healthy,
        "pair": payload.get("pair"), "timeframe": timeframe,
        "last_analyzed_ts_ms": analyzed_ts, "last_candle_ts_ms": candle_ts,
        "analysis_age_s": age_s, "last_signal_ts_ms": last_signal_ts,
        "signals_in_window": len(signal_rows), "entry_window": funnel,
        "metrics": {
            key: latest.get(key) for key in ("oi_growth", "oi_min_growth", "btc_trend", "funding_rate")
            if key in latest
        },
    }


def _fleet_candle_readiness(
    bot: dict, payloads: list[dict | None], timeframe: str | None
) -> dict:
    """Aggregate pair-specific data gates without hiding a sick whitelist pair."""
    pair_states = [_candle_readiness(bot, payload, timeframe) for payload in payloads]
    if not pair_states:
        return _candle_readiness(bot, None, timeframe)
    healthy_count = sum(1 for state in pair_states if state.get("healthy"))
    blocked = [state for state in pair_states if state.get("status") in {"blocked", "warming"}]
    recent_signals = [state for state in pair_states if state.get("label") == "signal observed"]
    total = len(pair_states)

    if healthy_count < total:
        status, label = "stale", f"pair feeds degraded · {healthy_count}/{total} fresh"
        detail = "one or more watched pairs has stale or unavailable analysis"
    elif any(state.get("status") == "unavailable" for state in pair_states):
        status, label = "unavailable", "entry telemetry unavailable"
        detail = "one or more watched pairs lacks executor threshold telemetry"
    elif recent_signals:
        status, label = "ready", f"signal observed · {recent_signals[0].get('pair') or 'watched pair'}"
        detail = recent_signals[0].get("detail") or bot.get("entry_gate_label")
    elif bot.get("key") == "oi-trend" and blocked:
        status = "blocked" if len(blocked) == total else "ready"
        label = ("all entry gates blocked" if len(blocked) == total
                 else f"{total - len(blocked)}/{total} pairs clear OI/BTC gates")
        oi_below = sum(1 for state in blocked if " · needs " in str(state.get("detail")))
        detail = (f"OI growth below executor threshold on {oi_below}/{total} pairs"
                  if oi_below else blocked[0].get("detail"))
    else:
        status, label = "ready", f"all {total} pair feeds fresh · scanning"
        detail = bot.get("entry_gate_label") or "waiting for entry conditions"

    windows = [state.get("entry_window") for state in pair_states]
    funnel = None
    if healthy_count == total and all(windows):
        funnel = {k: sum(w[k] for w in windows) for k in ("bars", "candidates", "signals")}
        vetoes = funnel["candidates"] - funnel["signals"]
        detail = (f"{funnel['bars']} pair candles · {funnel['candidates']} candidates · "
                  f"{vetoes} blocked at BTC gate · {funnel['signals']} entry signals")
    analyzed = [state.get("last_analyzed_ts_ms") for state in pair_states
                if state.get("last_analyzed_ts_ms")]
    candles = [state.get("last_candle_ts_ms") for state in pair_states
               if state.get("last_candle_ts_ms")]
    signals = [state.get("last_signal_ts_ms") for state in pair_states
               if state.get("last_signal_ts_ms")]
    ages = [state.get("analysis_age_s") for state in pair_states
            if state.get("analysis_age_s") is not None]
    oi_values = [state.get("metrics", {}).get("oi_growth") for state in pair_states]
    oi_values = [float(value) for value in oi_values if value is not None and math.isfinite(float(value))]
    return {
        "status": status, "label": label, "detail": detail,
        "gate": bot.get("entry_gate_label"), "healthy": healthy_count == total,
        "entry_window": funnel,
        "pair": f"{total} pairs", "pair_count": total, "timeframe": timeframe,
        "last_analyzed_ts_ms": max(analyzed) if analyzed else None,
        "last_candle_ts_ms": max(candles) if candles else None,
        "analysis_age_s": max(ages) if ages else None,
        "last_signal_ts_ms": max(signals) if signals else None,
        "signals_in_window": sum(int(state.get("signals_in_window") or 0) for state in pair_states),
        "metrics": ({"oi_growth_min": min(oi_values), "oi_growth_max": max(oi_values)}
                    if oi_values else {}),
        "pairs": pair_states,
    }


def _receiver_readiness(bot: dict, health: dict | None, ingress: dict | None, err: str | None) -> dict:
    rows = (ingress or {}).get("ingress", []) if isinstance(ingress, dict) else []
    last_event = rows[0] if rows else None
    signal_kinds = {"open", "close_full", "close_partial", "signal_update"}
    signal_rows = [row for row in rows if row.get("kind") in signal_kinds]
    last_signal = signal_rows[0] if signal_rows else None
    last_event_ts = _parse_ts_ms((last_event or {}).get("received_at"))
    last_signal_ts = _parse_ts_ms((last_signal or {}).get("received_at"))
    cutoff_ms = int((time.time() - 86400) * 1000)
    signals_24h = sum(
        1 for row in signal_rows
        if (_parse_ts_ms(row.get("received_at")) or 0) >= cutoff_ms
    )
    healthy = bool((health or {}).get("ok")) and err is None
    return {
        "status": "ready" if healthy else "unavailable",
        "label": "receiver online · waiting for channel signal" if healthy else "receiver unavailable",
        "detail": ((f"last signal {last_signal.get('kind')} · {last_signal.get('final_action') or 'processing'}")
                   if last_signal else "no actionable channel signals recorded in the current window"),
        "gate": bot.get("entry_gate_label"), "healthy": healthy,
        "last_event_ts_ms": last_event_ts, "last_signal_ts_ms": last_signal_ts,
        "signals_24h": signals_24h,
        "last_action": (last_signal or {}).get("final_action"), "error": err,
    }


def _has_active_native_stop_order(trade: dict) -> bool:
    for order in trade.get("orders") or []:
        side = str(order.get("ft_order_side") or order.get("order_type") or "").lower()
        status = str(order.get("status") or "").lower()
        active = bool(order.get("is_open")) or status in {"open", "new", "active", "pending"}
        if "stop" in side and active and status not in {"canceled", "cancelled", "rejected", "expired", "closed"}:
            return True
    return False


def _native_stop_verification(bot: dict, open_trades: list[dict], closed_trades: list[dict]) -> dict:
    if bot.get("venue") != "hyperliquid":
        return {"status": "not-applicable", "label": "spot protection", "expected": False}
    bot_key = bot.get("key", "unknown")
    open_ids = {trade.get("trade_id") for trade in open_trades}
    for cache_key in list(_fill_seen_at):
        if cache_key[0] == bot_key and cache_key[1] not in open_ids:
            _fill_seen_at.pop(cache_key, None)
    if not open_trades:
        if closed_trades:
            return {
                "status": "no-open-position", "label": "no open position", "expected": True,
                "detail": "native-stop evidence is evaluated again on the next fill",
                "positions": [],
            }
        return {
            "status": "awaiting-first-fill", "label": "awaiting first fill", "expected": True,
            "detail": "verification starts when the first live entry fills", "positions": [],
        }

    now = time.time()
    positions: list[dict] = []
    for trade in open_trades:
        trade_id = trade.get("trade_id")
        entry_orders = [
            order for order in (trade.get("orders") or [])
            if "stop" not in str(order.get("ft_order_side") or "").lower()
        ]
        partially_filled = any(float(order.get("filled") or 0) > 0 for order in entry_orders)
        filled = bool(
            trade.get("open_fill_timestamp")
            or int(trade.get("nr_of_successful_entries") or 0) >= 1
            or partially_filled
        )
        active_stop = _has_active_native_stop_order(trade)
        if not filled:
            state = "awaiting-fill"
            age_s = None
        else:
            fill_ts_ms = _parse_ts_ms(trade.get("open_fill_timestamp"))
            if fill_ts_ms:
                age_s = max(0.0, now - fill_ts_ms / 1000)
            else:
                cache_key = (bot_key, trade_id)
                first_seen = _fill_seen_at.setdefault(cache_key, now)
                age_s = max(0.0, now - first_seen)
            state = "verified" if active_stop else ("awaiting-stop" if age_s <= 120 else "missing")
        positions.append({
            "trade_id": trade_id, "pair": trade.get("pair"), "filled": filled,
            "active_stop": active_stop, "status": state,
            "fill_age_s": round(age_s, 1) if age_s is not None else None,
        })

    counts = {state: sum(1 for p in positions if p["status"] == state)
              for state in ("verified", "awaiting-fill", "awaiting-stop", "missing")}
    if counts["missing"]:
        status, label = "missing", f"native stop missing · {counts['missing']} position(s)"
        detail = "at least one filled Hyperliquid position has no active stop order"
    elif counts["awaiting-stop"]:
        status, label = "awaiting-stop", "fill seen · checking active stop"
        detail = "allowing each filled position a 120-second venue placement window"
    elif counts["awaiting-fill"]:
        status, label = "awaiting-fill", "entry resting · awaiting fill"
        detail = "the 120-second stop clock has not started because no fill is recorded"
    else:
        status, label = "verified", f"native stops verified · {counts['verified']} position(s)"
        detail = "every filled open position has an active exchange stop order"
    return {
        "status": status, "label": label, "expected": True,
        "detail": detail, "positions": positions, "counts": counts,
    }


# ── New helpers: links, 24h delta, equity annotations ─────────────────────────

def _bot_links(bot: dict, open_trades: list[dict], per_pair: list[dict]) -> dict:
    """Build the `links` block for a bot.

    freqtrade_ui derives the public hostname from the bot's label (same
    subdomain pattern as the Cloudflare Access-protected dashboard).

    tradingview_top_pair picks the top open position by stake; if none, falls
    back to the top-profit closed pair.  Futures pairs get `.P` suffix.
    """
    label = bot.get("label", bot["key"])
    freqtrade_ui = bot.get(
        "freqtrade_ui", f"https://{label}.master-trader.grooveops.dev/"
    )

    # Pick candidate pair for TradingView link.
    tv_pair: str | None = None
    is_futures = False
    if open_trades:
        best_open = max(open_trades, key=lambda t: t.get("stake_amount") or 0)
        tv_pair = best_open.get("pair")
        # Detect futures by checking the pair string or bot name
        is_futures = bot.get("venue") == "hyperliquid" or "killers" in bot["key"].lower()
    elif per_pair:
        tv_pair = per_pair[0]["pair"]
        is_futures = bot.get("venue") == "hyperliquid" or "killers" in bot["key"].lower()

    tv_url: str | None = None
    if tv_pair:
        base = tv_pair.split("/", 1)[0]
        if bot.get("venue") == "hyperliquid" and is_futures:
            tv_url = f"https://www.tradingview.com/chart/?symbol=HYPERLIQUID:{base}USD"
        else:
            symbol = tv_pair.replace("/", "")
            suffix = ".P" if is_futures else ""
            tv_url = f"https://www.tradingview.com/chart/?symbol=BINANCE:{symbol}{suffix}"

    return {
        "freqtrade_ui": freqtrade_ui,
        "tradingview_top_pair": tv_url,
        "logs_hint": f"docker logs {bot.get('container', f'ft-{label}')} --tail 50",
    }


def _delta_24h(
    closed_trades: list[dict],
    current_dd_pct: float,
    baseline: dict | None,
    bot: dict,
    realized_events: list[list] | None = None,
) -> dict:
    """Compute 24-hour rolling window metrics.

    closed_trades — all closed trades for the bot (not just recent 30).
    current_dd_pct — current max drawdown as a percentage (0-100 scale).
    baseline — bot baseline dict or None for observational bots.
    realized_events — realized P&L by fill time (_realized_events); defaults
                      to the exits of closed_trades.

    Returns:
      new_trades        — closed trades in the last 24 h
      pnl_usd           — realized P&L of exits filled in the last 24 h,
                          including booked partial exits of open trades
      dd_breach         — True if current drawdown > 1.5× baseline drawdown cap
      signals_observed  — placeholder (killers-style bots would populate this
                          from SQLite; for Freqtrade bots always 0)
    """
    cutoff_ms = (time.time() - 86_400) * 1000
    recent = [t for t in closed_trades
              if not t.get("is_open") and (t.get("close_timestamp") or 0) >= cutoff_ms]
    if realized_events is None:
        realized_events = _realized_events(closed_trades, [])
    pnl_usd = sum(pnl for ts, pnl in realized_events if ts and ts >= cutoff_ms)

    dd_breach = False
    if baseline and baseline.get("max_dd_pct"):
        dd_cap = baseline["max_dd_pct"] * GATE2_DD_MULT
        dd_breach = current_dd_pct > dd_cap

    return {
        "new_trades": len(recent),
        "pnl_usd": round(pnl_usd, 4),
        "dd_breach": dd_breach,
        "signals_observed": 0,  # populated for killers bots via /api/killers/state
    }


def _equity_annotations(bot_key: str) -> list[dict]:
    """Return equity chart annotations for a bot from the events store.

    Shape: [{ts, label, kind}, ...] ordered oldest-first so the chart can
    render vertical markers chronologically.
    """
    return [
        {"ts": e["ts"], "label": e["label"], "kind": e["kind"]}
        for e in _bot_events(bot_key)
    ]


# ── Polling ────────────────────────────────────────────────────────────────
async def _poll_bot(client: httpx.AsyncClient, bot: dict, frozen: dict | None = None) -> dict:
    """One bot's snapshot. ``frozen`` builds a stopped epoch's record instead.

    A frozen build makes no bot API call: the endpoint payloads and the raw
    closed trades come from ``frozen``, there are no open trades, and 'now' is
    the epoch's end (``end_ms``). Hyperliquid reconciliation runs here once,
    at record creation; the dashboard never recomputes a record.
    """
    paths = ["profit", "status", "balance", "show_config", "whitelist"]
    if frozen is None:
        results = await asyncio.gather(*[_get(client, bot["url"], p) for p in paths])
    else:
        results = [(frozen.get(p), None) for p in paths]
    now_ms = int(frozen["end_ms"]) if frozen is not None else None
    profit, profit_err = results[0]
    status, status_err = results[1]
    balance, balance_err = results[2]
    cfg, cfg_err = results[3]
    whitelist, _ = results[4]

    err = profit_err or status_err or balance_err or cfg_err
    if err:
        return {"key": bot["key"], "error": err, "reachable": False}

    tracked_open_trades = status if isinstance(status, list) and frozen is None else []
    is_dry_run = bool((cfg or {}).get("dry_run"))
    open_trades, position_issues = _split_open_trade_records(
        tracked_open_trades, is_dry_run
    )
    epoch_start_ts_ms = int(
        bot.get("epoch_start_ts_ms")
        or (bot.get("lineage") or {}).get("transition_ts_ms")
        or 0
    )
    if frozen is None:
        fetched_trades, history_complete, history_error = await _fetch_epoch_trades(
            client, bot, epoch_start_ts_ms
        )
        closed_trades, history_using_cache = _retain_complete_history(
            bot["key"], fetched_trades, history_complete
        )
        # After the cache fallback, so it is filtered too: a trade an epoch
        # record owns is never counted again by a running bot (#277).
        owned = _records().owned
        identities = [trade_identity(t) for t in closed_trades]
        closed_trades = [t for t, i in zip(closed_trades, identities) if i not in owned]
        ledger = (frozenset(identities) - owned, frozenset(identities) & owned)
    else:
        fetched_trades, history_complete, history_error = list(frozen["trades"]), True, None
        closed_trades, history_using_cache = fetched_trades, False
    # A trade that closes between the /status and /trades reads is in both;
    # the closed record is the newer one.
    closed_ids = {t.get("trade_id") for t in closed_trades if t.get("trade_id") is not None}
    open_trades = [t for t in open_trades if t.get("trade_id") not in closed_ids]
    fill_reconciliation = {
        "status": "not_applicable", "mismatched_trades": 0,
        "overbooked_trades": 0,
    }
    # Paper orders never reach the exchange: against real userFills every
    # dry-run exit reads as unfilled and its P&L would be zeroed.
    if bot.get("venue") == "hyperliquid" and not is_dry_run:
        exchange_fills, fill_error = await _hyperliquid_user_fills(client, bot)
        if exchange_fills is None:
            fill_reconciliation = {
                "status": "unavailable",
                "detail": fill_error or "Hyperliquid fills unavailable",
                "mismatched_trades": 0,
                "overbooked_trades": 0,
            }
        else:
            closed_trades = reconcile_trades(closed_trades, exchange_fills)
            open_trades = reconcile_trades(open_trades, exchange_fills)
            reconciled_trades = closed_trades + open_trades
            fill_reconciliation = {
                "status": "ok",
                "mismatched_trades": sum(
                    bool(t.get("hyperliquid_fill_mismatch")) for t in reconciled_trades
                ),
                "overbooked_trades": sum(
                    bool(t.get("stop_fill_overbooked")) for t in reconciled_trades
                ),
            }
    all_trades = closed_trades + open_trades

    readiness: dict
    if frozen is not None:
        readiness = {"status": "not-applicable", "label": "epoch ended",
                     "detail": "no running bot · results frozen at the epoch's end",
                     "gate": bot.get("entry_gate_label"), "healthy": None}
    elif bot.get("receiver_url"):
        # /healthz stays unauthenticated on purpose (Docker healthcheck), so
        # reachability is still reported even if the token is misconfigured —
        # the ingress error then localises the fault to auth, not the network.
        receiver_headers = _receiver_headers(bot)
        receiver_health, receiver_health_err = await _get_plain(
            client, bot["receiver_url"], "healthz"
        )
        receiver_ingress, receiver_ingress_err = await _get_plain(
            client, bot["receiver_url"], "ingress?limit=100", receiver_headers
        )
        readiness = _receiver_readiness(
            bot, receiver_health, receiver_ingress,
            receiver_health_err or receiver_ingress_err,
        )
    else:
        pairs = (whitelist or {}).get("whitelist", []) if whitelist else []
        timeframe = (cfg or {}).get("timeframe") or "5m"
        candle_results = await asyncio.gather(*[
            _get(
                client, bot["url"],
                f"pair_candles?pair={quote(pair, safe='')}&timeframe={quote(timeframe, safe='')}&limit=50",
            )
            for pair in pairs
        ])
        readiness = _fleet_candle_readiness(
            bot,
            [payload if not candle_err else None for payload, candle_err in candle_results],
            timeframe,
        )

    starting_capital = float((balance or {}).get("starting_capital") or 0.0)
    if not is_dry_run and bot.get("performance_starting_capital") is not None:
        starting_capital = float(bot["performance_starting_capital"])
    bot_owned = float((balance or {}).get("total_bot") or 0.0)
    runtime_start_ts = (profit or {}).get("bot_start_timestamp", 0) / 1000.0
    bot_start_ts = (
        epoch_start_ts_ms / 1000.0 if epoch_start_ts_ms else runtime_start_ts
    )
    now_s = now_ms / 1000.0 if now_ms is not None else time.time()
    days_running = (now_s - bot_start_ts) / 86400.0 if bot_start_ts else 0

    per_pair = _per_pair_pnl(closed_trades, epoch_start_ts_ms)
    epoch_pnl, epoch_stats, closed_pnl = _epoch_stats(
        closed_trades, open_trades, starting_capital, epoch_start_ts_ms
    )
    bot_start_ts_ms = int(bot_start_ts * 1000) if bot_start_ts else 0
    realized_events = _realized_events(closed_trades, open_trades, epoch_start_ts_ms)
    event_rows = _event_rows(realized_events, now_ms)
    realized_equity = _equity_curve_live(event_rows, [], starting_capital, bot_start_ts_ms, now_ms)
    live_equity = _equity_curve_live(event_rows, open_trades, starting_capital, bot_start_ts_ms, now_ms)
    drawdown_curve = _drawdown_curve(live_equity)

    # ── New: compute current DD % for dd_breach check ──────────────────────
    current_dd_pct = abs(min((point[1] for point in drawdown_curve), default=0.0))
    epoch_stats["max_drawdown"] = current_dd_pct / 100

    # ── New: no-baseline bots (killers-scalp) ─────────────────────────────
    # A stopped epoch is never gated: gates follow the current epochs only.
    no_baseline = bot.get("no_baseline", False) or frozen is not None
    baseline = bot.get("baseline") if not no_baseline else None
    baseline_status = "none" if frozen is not None else bot.get(
        "baseline_status", "active" if baseline else "none")
    baseline_comparable = bool(
        baseline
        and baseline_status == "active"
        and not bot.get("observational", False)
    )

    tp_ladder = {}
    tp_ledger_error = None
    receiver_ledger = bot.get("key") == "killers-ft" and frozen is None
    if receiver_ledger:
        try:
            tp_ladder = killers_tp_ladder(KILLERS_RECEIVER_DB, strict=True)
        except Exception:
            tp_ledger_error = "receiver target ledger unavailable"
    execution_health = (
        _tp_execution_health(open_trades, tp_ladder, tp_ledger_error)
        if receiver_ledger else None
    )

    open_trades_out = []
    for t in open_trades:
        bp = booked_pct_from_fills(t)
        partials = _realized_events([], [t], epoch_start_ts_ms)
        row = {
            "trade_id": t.get("trade_id"),
            "pair": t.get("pair"),
            "open_rate": t.get("open_rate"),
            "current_rate": t.get("current_rate"),
            "profit_pct": t.get("profit_pct"),
            "profit_abs": t.get("profit_abs"),
            # Booked partial exits (TP rungs); profit_abs marks only the rest.
            "realized_abs": sum(pnl for _, pnl in partials),
            "partial_exits": partials,
            "stake_amount": t.get("stake_amount"),
            "open_date": t.get("open_date"),
            "open_timestamp": t.get("open_timestamp"),
            "stop_loss_abs": t.get("stop_loss_abs"),
            "stop_loss_pct": t.get("stop_loss_pct"),
            "amount": t.get("amount"),
            "amount_requested": t.get("amount_requested"),
            "booked_pct": bp,
            "riding_pct": (None if bp is None else round(100.0 - bp, 1)),
            "is_short": t.get("is_short"),
            "leverage": t.get("leverage"),
            "entry": _entry_state(t, cfg),
            "posted_stop": _tagged_stop(t.get("enter_tag")),
        }
        tp = tp_ladder.get(t.get("trade_id"))
        if tp:
            row["tps_total"] = tp["tps_total"]
            row["tps_hit"] = tp["tps_hit"]
            row["next_tp"] = tp["next_tp"]
            row["exit_levels"] = tp["levels"]
            row["tp_execution"] = {
                "status": tp["status"], "counts": tp["counts"],
                "planned_next_tp": tp["planned_next_tp"],
            }
        open_trades_out.append(row)

    snapshot = {
        "key": bot["key"], "name": bot["name"], "label": bot["label"],
        "reachable": True, "dry_run": is_dry_run, "observed_at": now_s,
        "bot_start_ts": bot_start_ts, "days_running": round(days_running, 1),
        "wallet": {
            "starting_capital": round(starting_capital, 2),
            "bot_owned": round(bot_owned, 2),
            "total": round(float((balance or {}).get("total") or 0.0), 2),
        },
        "pnl": epoch_pnl,
        "stats": epoch_stats,
        "execution_days": (_execution_days(closed_trades, int(now_s * 1000))
                           if history_complete and frozen is None else None),
        "open_trades": open_trades_out,
        "recent_trades": [
            {
                "pair": t.get("pair"),
                "is_open": t.get("is_open"),
                "open_date": t.get("open_date"),
                "close_date": t.get("close_date"),
                "open_timestamp": t.get("open_timestamp"),
                "close_timestamp": t.get("close_timestamp"),
                "open_rate": t.get("open_rate"),
                "close_rate": t.get("close_rate"),
                "profit_pct": t.get("profit_pct"),
                "profit_abs": t.get("profit_abs"),
                "freqtrade_profit_abs": t.get("freqtrade_profit_abs"),
                "hyperliquid_fill_mismatch": bool(t.get("hyperliquid_fill_mismatch")),
                "stop_fill_overbooked": bool(t.get("stop_fill_overbooked")),
                "hyperliquid_fill_reconciliation": t.get("hyperliquid_fill_reconciliation"),
                "hyperliquid_stop_reconciliation": t.get("hyperliquid_stop_reconciliation"),
                "exit_reason": t.get("exit_reason"),
                "trade_duration": t.get("trade_duration"),
            }
            for t in sorted(closed_trades, key=lambda x: x.get("close_timestamp") or 0, reverse=True)[:30]
        ],
        "per_pair": per_pair,
        "expectancy": _expectancy(closed_trades),
        "capital_at_risk": _capital_at_risk(open_trades),
        "concentration": _concentration(per_pair, closed_pnl),
        "observational": bot.get("observational", False),
        "no_baseline": no_baseline,
        "baseline_status": baseline_status,
        "baseline_label": bot.get("baseline_label"),
        "baseline_comparable": baseline_comparable,
        "account_group": bot.get("account_group", bot["key"]),
        "strategy_kind": bot.get("strategy_kind", "autonomous-quant"),
        "venue": bot.get("venue", "binance"),
        "fill_reconciliation": fill_reconciliation,
        "epoch_start_ts_ms": epoch_start_ts_ms,
        "epoch": {
            "start_ts_ms": epoch_start_ts_ms,
            "label": bot.get("epoch_label", "current live epoch"),
            "version": bot.get("strategy_version", bot["name"]),
            "days": round(days_running, 1),
        },
        "history": {
            "scope": "epoch", "complete": history_complete,
            "count": len(closed_trades), "error": history_error,
            "using_last_complete": history_using_cache,
            "partial_count_discarded": (len(fetched_trades) if not history_complete else 0),
        },
        "readiness": readiness,
        "execution_health": execution_health,
        "exit_policy": _exit_policy(cfg, bot["key"]),
        "native_stop": (_native_stop_verification(bot, open_trades, closed_trades) if frozen is None
                        else {"status": "not-applicable", "label": "epoch ended", "expected": False}),
        "position_integrity": {
            "status": "critical" if position_issues else "ok",
            "label": (
                f"{len(position_issues)} phantom dry-run record(s)"
                if position_issues else "position ledger consistent"
            ),
            "detail": (
                "live database contains simulated open trades; excluded from live exposure"
                if position_issues else "tracked open trades match the current execution mode"
            ),
            "issues": position_issues,
            "tracked_open_count": len(tracked_open_trades),
            "exposure_open_count": len(open_trades),
        },
        # Public transition metadata only. The DB path is deliberately kept
        # server-side; the equity endpoint exposes the sanitized curve data.
        "lineage": ({k: v for k, v in bot.get("lineage", {}).items()
                     if k != "legacy_db"} if bot.get("lineage") else None),
        # Gates: null for no-baseline bots, observational marker for copy-traders
        # with soft gating, full gate objects for quant-validated bots.
        "gate1": (_gate1(all_trades, days_running) if baseline_comparable else None),
        "gate2": (_gate2(epoch_pnl, epoch_stats, days_running, baseline)
                  if baseline_comparable else None),
        "gate3": (_gate3(all_trades, baseline) if baseline_comparable else None),
        "baseline": baseline,
        "equity_realized": realized_equity,
        "equity_live": live_equity,
        # Realized P&L by fill time ([[ts_ms | null, usd], ...]); null = booked
        # by now without a known fill time. The fleet curve stacks these.
        "realized_events": realized_events,
        "drawdown_realized": _drawdown_curve(realized_equity),
        "drawdown_curve": drawdown_curve,
        "whitelist_size": len((whitelist or {}).get("whitelist", [])) if whitelist else None,
        # ── NEW: additive fields (frontend feature-detects these) ──────────
        "links": _bot_links(bot, open_trades_out, per_pair) if frozen is None else None,
        "delta_24h": None if frozen is not None else {
            **_delta_24h(
                closed_trades,
                current_dd_pct,
                baseline if baseline_comparable else None,
                bot,
                realized_events,
            ),
            "signals_observed": readiness.get("signals_24h", 0),
        },
        "equity_annotations": _equity_annotations(bot["key"]),
    }
    if frozen is not None:
        # Keyed by record id, so a paper instance of the same bot never collides.
        snapshot.update(key=frozen["record_id"], bot_key=bot["key"], reachable=False,
                        stopped=True, epoch_trades=closed_trades)
        snapshot["epoch"].update(end_ts_ms=now_ms, reason=frozen["reason"], issue=frozen["issue"])
        # The account balance after the epoch is not this record's to report.
        snapshot["wallet"].update(bot_owned=None, total=None)
    else:
        snapshot["_ledger"] = ledger  # (counted, left to records); never served
    return snapshot


async def _refresh_epoch_coverage(closed_before_ms: int) -> None:
    """Warn about closed live trades that no record and no running epoch owns.

    The SQLite reads run in a worker thread. Without every running bot's
    ledger the answer is unknown, so coverage is reported unverified.
    """
    missing = [b["key"] for b in BOTS if b["key"] not in _trade_cache]
    if missing:
        result = {"uncovered": [], "unverified": [
            {"db": None, "error": f"running ledger unavailable: {', '.join(missing)}"}]}
    else:
        owned = set(_records().owned)
        owned.update(trade_identity(t) for trades in _trade_cache.values() for t in trades)
        result = await asyncio.to_thread(
            epoch_records.coverage, LINEAGE_DB_DIR, owned, closed_before_ms)
    _epoch_coverage.update(result, checked_at=time.time())


async def _poll_loop():
    while True:
        _cache["last_poll_started_at"] = time.time()
        try:
            async with httpx.AsyncClient() as client:
                results = await asyncio.gather(*[_poll_bot(client, b) for b in BOTS], return_exceptions=True)
                for bot, r in zip(BOTS, results):
                    if isinstance(r, Exception):
                        # Overwrite the cached snapshot so callers don't see
                        # last successful run as still 'reachable'. Preserve
                        # the last measurements and deployment metadata so the
                        # UI can keep the bot visible while clearly marking it
                        # offline instead of silently removing its tab/row.
                        msg = str(r)
                        previous = _cache["bots"].get(bot["key"], {})
                        _cache["errors"][bot["key"]] = msg
                        _cache["bots"][bot["key"]] = {
                            **previous,
                            "key": bot["key"], "name": bot["name"], "label": bot["label"],
                            "dry_run": previous.get("dry_run", False),
                            "account_group": bot.get("account_group", bot["key"]),
                            "strategy_kind": bot.get("strategy_kind", "autonomous-quant"),
                            "venue": bot.get("venue", "binance"),
                            "reachable": False, "error": msg,
                        }
                    else:
                        if r.get("reachable"):
                            _cache["bots"][bot["key"]] = r
                        else:
                            previous = _cache["bots"].get(bot["key"], {})
                            _cache["bots"][bot["key"]] = {
                                **previous,
                                "key": bot["key"], "name": bot["name"], "label": bot["label"],
                                "dry_run": previous.get("dry_run", False),
                                "account_group": bot.get("account_group", bot["key"]),
                                "strategy_kind": bot.get("strategy_kind", "autonomous-quant"),
                                "venue": bot.get("venue", "binance"),
                                "reachable": False, "error": r.get("error", "unreachable"),
                            }
                        if r.get("reachable"):
                            _cache["errors"].pop(bot["key"], None)
                            _cache["last_reachable_at"][bot["key"]] = time.time()
                        else:
                            _cache["errors"][bot["key"]] = r.get("error", "unreachable")
            if time.time() - (_epoch_coverage["checked_at"] or 0) >= COVERAGE_INTERVAL_S:
                await _refresh_epoch_coverage(int(_cache["last_poll_started_at"] * 1000))
        except Exception as exc:
            log.exception("poll cycle failed: %s", exc)
        _cache["last_poll_finished_at"] = time.time()
        await asyncio.sleep(POLL_INTERVAL)


# ── Status level ──────────────────────────────────────────────────────────────

def _account_health() -> dict | None:
    path = os.environ.get("ACCOUNT_HEALTH_FILE")
    if not path:
        return None
    try:
        state = json.loads(Path(path).read_text())
        if time.time() - state["observed_at"] > 180:
            raise ValueError("stale")
        state["warnings"] = list(state.get("errors", []))
        gateway = state.get("gateway")
        if not gateway or time.time() - gateway.get("observed_at", 0) > 180:
            state["warnings"].append("Hyperliquid request telemetry unavailable")
        elif gateway.get("status") != "ok":
            state["warnings"].append(f"Hyperliquid request degradation: {gateway.get('faults', 0)} failures in 5 minutes")
        if not state.get("complete") and not state["warnings"]:
            state["warnings"].append("Account valuation incomplete")
        return state
    except (OSError, ValueError, KeyError, TypeError):
        return {"complete": False, "accounts": {}, "warnings": ["Account and request telemetry unavailable or stale"]}


def _fleet_status() -> dict:
    """Compute top-level status level for the fleet.

    green  — reachable bots with no observed operational fault.
    yellow — stale dry-run bots or uncertain/degraded execution.
    red    — live reachability, position ledger, or blocked execution fault.

    live bot = dry_run is False in its snapshot.
    """
    now = time.time()
    stale_bots: list[str] = []
    any_live_unreachable = False
    position_faults: list[str] = []
    execution_faults: list[str] = []
    execution_warnings: list[str] = []
    reconciliation_warnings: list[str] = []

    for bot in BOTS:
        key = bot["key"]
        snap = _cache["bots"].get(key, {})
        last_ok = _cache["last_reachable_at"].get(key)
        is_stale = (last_ok is None) or ((now - last_ok) > STALE_THRESHOLD_S)
        is_live = not snap.get("dry_run", True)

        if is_live and (snap.get("position_integrity") or {}).get("status") == "critical":
            position_faults.append(key)
        execution_status = (snap.get("execution_health") or {}).get("status")
        if is_live and execution_status == "critical":
            execution_faults.append(key)
        elif execution_status in {"critical", "warning"}:
            execution_warnings.append(key)
        if is_live and (snap.get("fill_reconciliation") or {}).get("status") == "unavailable":
            reconciliation_warnings.append(key)

        if is_stale:
            stale_bots.append(key)
            if is_live:
                any_live_unreachable = True

    account_health = _account_health()
    account_warnings = (account_health or {}).get("warnings", [])
    if any_live_unreachable:
        level = "red"
        summary = (f"live bot unreachable: {', '.join(stale_bots)}"
                   if stale_bots else "live bot unreachable")
    elif position_faults:
        level = "red"
        summary = f"live position ledger fault: {', '.join(position_faults)}"
    elif execution_faults:
        level = "red"
        summary = f"live TP execution blocked: {', '.join(execution_faults)}"
    elif account_warnings:
        level = "yellow"
        summary = "; ".join(account_warnings)
    elif reconciliation_warnings:
        level = "yellow"
        summary = (
            "Hyperliquid fill reconciliation unavailable; P&L is Freqtrade raw: "
            + ", ".join(reconciliation_warnings)
        )
    elif stale_bots:
        level = "yellow"
        summary = f"{len(stale_bots)} bot(s) stale: {', '.join(stale_bots)}"
    elif execution_warnings:
        level = "yellow"
        summary = f"TP execution needs review: {', '.join(execution_warnings)}"
    else:
        level = "green"
        n = len([b for b in _cache["bots"].values() if b.get("reachable")])
        summary = f"all {n} bots reachable"

    return {
        "level": level,
        "summary": summary,
        "stale_bots": stale_bots,
        "position_faults": position_faults,
        "execution_faults": execution_faults,
        "execution_warnings": execution_warnings,
    }


# ── App ────────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Pre-warm events cache at startup
    _load_events()
    task = asyncio.create_task(_poll_loop())
    log.info("ft-dashboard up; poll interval %ds", POLL_INTERVAL)
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan, title="master-trader")
from trade_controls import install as install_trade_controls
install_trade_controls(app, BOTS, _api_auth)
from widgets import install as install_widgets
install_widgets(app, lambda: {"last_poll": _cache.get("last_poll_finished_at"),
                              "bots": _served_bots(_records()), "status": _fleet_status(),
                              "account_health": _account_health()})


@app.middleware("http")
async def no_cache_headers(request, call_next):
    """Tell Cloudflare + browsers not to cache anything we serve. The dashboard
    is behind Cloudflare Access; without this, CF sometimes caches the auth
    challenge HTML and serves it to authenticated users on subsequent loads."""
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


@app.get("/healthz")
async def healthz():
    return {"ok": True, "last_poll": _cache.get("last_poll_finished_at")}


def _krw_paper(path=Path("/var/lib/krw-paper/status.json")):
    """Separate from Freqtrade bots, wallet accounting and historical simulations."""
    try:
        raw = json.loads(path.read_bytes())
        if not isinstance(raw, dict) or raw.get("mode") != "paper":
            return None
        fields = ("at", "epoch", "market_at", "pending", "closed", "unavailable", "skipped")
        if any(type(raw[k]) is not int or raw[k] < 0 for k in fields):
            return None
        now = int(time.time() * 1000)
        if not (0 < raw["epoch"] <= raw["at"] <= now and 0 < raw["market_at"] <= raw["at"]):
            return None
        equity = raw["equity"]
        if type(equity) not in (float, int) or not math.isfinite(equity):
            return None
        return {**{k: raw[k] for k in fields},
                "return_pct": round((equity - 1) * 100, 3) if raw["closed"] else None,
                "status": ("engine stale" if now - raw["at"] > 120_000 else
                           "market feed stale" if now - raw["market_at"] > 600_000 else "monitoring")}
    except (OSError, ValueError, KeyError, OverflowError):
        return None


@app.get("/api/state")
async def api_state():
    """Full fleet snapshot.

    Additive extensions vs original schema:
      bots[key].links             — freqtrade_ui, tradingview_top_pair, logs_hint
      bots[key].delta_24h         — new_trades, pnl_usd, dd_breach, signals_observed
      bots[key].gate1/2/3.*.blocked_on — human string when gate fails, null when ok
      bots[key].equity_annotations — [{ts, label, kind}] for equity chart markers
      bots[key].baseline          — null for killers-scalp (no quant baseline)
      bots[key].gate1/2/3         — null for killers-scalp (no baseline to gate against)
      events_global               — fleet-wide event feed [{ts, label, kind, bot}]
      status                      — {level, summary, stale_bots}
      bots[record_id]             — a stopped epoch's frozen snapshot (stopped: true, #277)
      epoch_records               — {errors, coverage}: warnings only, never fleet status
    """
    records = _records()
    return JSONResponse({
        "last_poll": _cache.get("last_poll_finished_at"),
        "poll_age_s": (time.time() - _cache["last_poll_finished_at"]) if _cache.get("last_poll_finished_at") else None,
        "bots": _served_bots(records),
        "krw_paper": _krw_paper(),
        "errors": _cache.get("errors", {}),
        "epoch_records": {"errors": records.errors, "coverage": _epoch_coverage},
        # ── NEW ──────────────────────────────────────────────────────────────
        "events_global": _global_events(),
        "status": _fleet_status(),
        "account_health": _account_health(),
    })


def _bot_meta(key: str) -> dict | None:
    for b in BOTS:
        if b["key"] == key:
            return b
    return None


def _legacy_equity_curve(meta: dict) -> dict | None:
    """Load a closed-trade dry-run curve for a bot's historical lineage.

    Legacy databases are mounted read-only. Open trades are deliberately
    excluded: they belong to the retired execution epoch and must never leak
    unrealized P&L into the rebased live segment.
    """
    lineage = meta.get("lineage") or {}
    db_name = lineage.get("legacy_db")
    if not db_name:
        return None
    db_path = LINEAGE_DB_DIR / db_name
    if not db_path.exists() or db_path.stat().st_size == 0:
        return None

    try:
        # `immutable=1` prevents SQLite from trying to create WAL/SHM state in
        # the read-only Docker mount. These are frozen historical snapshots.
        conn = _sqlite.connect(
            f"file:{db_path}?mode=ro&immutable=1", uri=True, timeout=2.0
        )
        rows = conn.execute(
            "SELECT CAST(strftime('%s', close_date) AS INTEGER) * 1000, "
            "       close_profit_abs "
            "FROM trades "
            "WHERE is_open = 0 AND close_date IS NOT NULL "
            "ORDER BY close_date ASC"
        ).fetchall()
        first_open = conn.execute(
            "SELECT CAST(strftime('%s', MIN(open_date)) AS INTEGER) * 1000 FROM trades"
        ).fetchone()[0]
        conn.close()
    except _sqlite.Error as exc:
        log.warning("lineage db %s: %s", db_path.name, exc)
        return None

    # Freeze the retired epoch at the production cutover. Some validation
    # containers intentionally keep running; their later trades are a parallel
    # experiment, not part of the single dry-run → live lineage shown here.
    transition_ts = int(lineage.get("transition_ts_ms") or 0)
    if transition_ts:
        rows = [row for row in rows if row[0] and int(row[0]) < transition_ts]
    if not rows:
        return None
    starting = float(lineage.get("legacy_starting_capital") or 200.0)
    equity = starting
    curve: list[list] = [[int(first_open or rows[0][0] - 1000), round(equity, 4)]]
    for ts, pnl in rows:
        if not ts:
            continue
        equity += float(pnl or 0.0)
        curve.append([int(ts), round(equity, 4)])
    return {
        "curve": curve,
        "ending_equity": round(equity, 4),
        "closed_trades": len(rows),
    }


def _lineage_payload(meta: dict, snap: dict) -> dict | None:
    """Join legacy dry-run and live returns without mixing account dollars.

    The live segment is rebased onto the last dry-run equity point. Portfolio
    totals continue using the untouched real-money curve from `snap`.
    """
    legacy = _legacy_equity_curve(meta)
    config = meta.get("lineage") or {}
    if not legacy or not config:
        return None

    transition_ts = int(config["transition_ts_ms"])
    legacy_curve = [list(point) for point in legacy["curve"]]
    legacy_end = float(legacy["ending_equity"])
    if legacy_curve[-1][0] < transition_ts - 1:
        legacy_curve.append([transition_ts - 1, round(legacy_end, 4)])

    live_actual = snap.get("equity_live") or []
    realized_actual = snap.get("equity_realized") or live_actual
    live_start = float((snap.get("wallet") or {}).get("starting_capital") or 0.0)
    live_curve: list[list] = []
    realized_curve: list[list] = []
    scale = None
    # A transient API balance near zero used to amplify the chart by hundreds
    # of times. Refuse implausible normalization inputs and keep the lineage
    # flat at cutover until a trustworthy live capital basis arrives.
    if math.isfinite(live_start) and live_start >= 1.0:
        candidate = legacy_end / live_start
        if math.isfinite(candidate) and 0.01 <= candidate <= 100.0:
            scale = candidate
    if scale is not None:
        for ts, equity in live_actual:
            equity_value = float(equity)
            if math.isfinite(equity_value):
                live_curve.append([int(ts), round(equity_value * scale, 4)])
        for ts, equity in realized_actual:
            equity_value = float(equity)
            if math.isfinite(equity_value):
                realized_curve.append([int(ts), round(equity_value * scale, 4)])
    if not live_curve:
        live_curve = [[transition_ts, round(legacy_end, 4)]]
    elif live_curve[0][0] > transition_ts:
        live_curve.insert(0, [transition_ts, round(legacy_end, 4)])
    if not realized_curve:
        realized_curve = [[transition_ts, round(legacy_end, 4)]]
    elif realized_curve[0][0] > transition_ts:
        realized_curve.insert(0, [transition_ts, round(legacy_end, 4)])

    joined = legacy_curve + [point for point in live_curve if point[0] >= transition_ts]
    return {
        "legacy": legacy_curve,
        "live": live_curve,
        "realized": realized_curve,
        "drawdown": _drawdown_curve(joined),
        "transition": {
            "ts": transition_ts,
            "label": config.get("transition_label", "live transition"),
        },
        "legacy_label": config.get("legacy_label", "dry-run"),
        "live_label": config.get("live_label", "live · rebased"),
        "basis": float(config.get("legacy_starting_capital") or 200.0),
        "legacy_closed_trades": legacy["closed_trades"],
        "legacy_ending_equity": legacy["ending_equity"],
        "normalized": scale is not None,
        "normalization_status": (
            "rebased" if scale is not None else "invalid-live-capital-basis"
        ),
    }


@app.get("/api/equity/{bot_key}")
async def api_equity(bot_key: str):
    """Live cumulative equity + scaled backtest expected curve.

    Backtest CSV is `timestamp_ms,equity` starting at $200; we rescale to
    bot's actual starting capital so the curves are comparable.
    """
    records = _records()
    record = records.by_id.get(bot_key)
    snap = record["snapshot"] if record else _cached_bots(records.owned).get(bot_key)
    meta = {} if record else _bot_meta(bot_key)  # a record has no overlay or lineage
    if not snap or meta is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    if snap.get("measurements_withheld"):
        return JSONResponse({"error": "closed-trade results withheld until the next poll"}, status_code=503)
    if not snap.get("wallet"):
        return JSONResponse({"error": "awaiting first successful bot observation"}, status_code=503)

    starting = snap["wallet"]["starting_capital"]
    bot_start_ts_ms = int(snap.get("bot_start_ts", 0) * 1000)

    # Read the backtest CSV (timestamp_ms, equity starting at $200) and rebase
    # it onto the live timeline: equity scaled to live starting capital, AND
    # timestamps shifted so day 0 of the backtest = bot_start_ts. Without the
    # time shift the expected curve sits in 2023 and the chart filters it
    # away when the user is looking at the live window.
    csv_path = OVERLAYS_DIR / f"expected_{snap['name']}.csv"
    expected: list[list] = []
    baseline = meta.get("baseline") or {}
    if csv_path.exists() and starting > 0 and bot_start_ts_ms and baseline.get("starting_equity_in_csv"):
        scale = starting / baseline["starting_equity_in_csv"]
        try:
            raw: list[tuple[int, float]] = []
            with open(csv_path) as f:
                reader = csv.DictReader(f)
                for row in reader:
                    raw.append((int(row["timestamp_ms"]), float(row["equity"])))
            if raw:
                csv_origin_ms = raw[0][0]
                # End the projection at "now" so the dashed line stays in view.
                horizon_ms = int(time.time() * 1000) + 86_400_000
                for ts, eq in raw:
                    shifted = bot_start_ts_ms + (ts - csv_origin_ms)
                    if shifted > horizon_ms:
                        break
                    expected.append([shifted, round(eq * scale, 4)])
        except Exception as exc:
            log.warning("overlay parse %s: %s", csv_path.name, exc)

    lineage = _lineage_payload(meta, snap)
    return JSONResponse({
        "starting_capital": starting,
        "realized": snap.get("equity_realized", []),
        "live": snap.get("equity_live", []),
        "drawdown_realized": snap.get("drawdown_realized", []),
        "drawdown": snap.get("drawdown_curve", []),
        "pnl": snap.get("pnl", {}),
        "expected": expected,
        "bot_start_ts_ms": bot_start_ts_ms,
        "lineage": lineage,
    })


_ALLOWED_TIMEFRAMES = {"1m", "5m", "15m", "30m", "1h", "2h", "4h", "1d"}
_PAIR_RE = re.compile(r"^[A-Z0-9]{2,15}/(USDT|USDC|BTC|ETH|BUSD)(:[A-Z0-9]{2,8})?$")


# ── killers_bot observer state ────────────────────────────────────────────
# Observer-only bot listening to Binance Killers VIP channel. Not a
# Freqtrade instance — has its own SQLite. Mounted read-only at KILLERS_DB.

@app.get("/api/killers/state")
async def api_killers_state():
    """Compact summary of the killers_bot observer + paper positions."""
    db_path = Path(KILLERS_DB)
    if not db_path.exists():
        return JSONResponse({"error": "killers db not mounted",
                             "expected_at": str(db_path)}, status_code=404)

    try:
        conn = _sqlite.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = _sqlite.Row
    except _sqlite.Error as e:
        return JSONResponse({"error": f"sqlite open: {e}"}, status_code=500)

    try:
        msg_count = conn.execute("SELECT COUNT(*) FROM raw_messages").fetchone()[0]
        cls_count = conn.execute("SELECT COUNT(*) FROM classifications").fetchone()[0]
        last_msg = conn.execute(
            "SELECT msg_id, received_at, posted_at, text FROM raw_messages "
            "ORDER BY msg_id DESC LIMIT 1"
        ).fetchone()
        kinds = {row["kind"]: row["n"] for row in conn.execute(
            "SELECT kind, COUNT(*) AS n FROM classifications GROUP BY kind"
        )}
        positions_open = conn.execute(
            "SELECT COUNT(*) FROM paper_positions WHERE state IN ('open','pending')"
        ).fetchone()[0]
        positions_closed = conn.execute(
            "SELECT COUNT(*) FROM paper_positions WHERE state = 'closed'"
        ).fetchone()[0]
        realized_pnl_total = conn.execute(
            "SELECT COALESCE(SUM(realized_pnl), 0) FROM paper_positions WHERE state = 'closed'"
        ).fetchone()[0]
        recent_classifications = [dict(r) for r in conn.execute(
            "SELECT c.msg_id, c.classified_at, c.kind, c.signal_id, c.symbol, "
            "       c.direction, c.confidence, "
            "       substr(m.text, 1, 200) AS text "
            "FROM classifications c "
            "LEFT JOIN raw_messages m ON m.msg_id = c.msg_id "
            "ORDER BY c.msg_id DESC LIMIT 20"
        )]
        recent_positions = [dict(r) for r in conn.execute(
            "SELECT pos_id, signal_id, symbol, direction, state, "
            "       open_msg_id, open_date, entry_mid, sl, leverage, "
            "       position_notional, realized_pct, realized_pnl, "
            "       close_reason, last_event_at "
            "FROM paper_positions ORDER BY pos_id DESC LIMIT 20"
        )]
        # Equity timeline: each closed position contributes its realized_pnl
        # to a cumulative virtual-account equity series starting at $1000.
        equity_rows = [dict(r) for r in conn.execute(
            "SELECT close_date, realized_pnl FROM paper_positions "
            "WHERE state = 'closed' AND close_date IS NOT NULL "
            "ORDER BY close_date ASC"
        )]
        # Per-symbol P&L for the top-symbol bar chart.
        per_symbol = [dict(r) for r in conn.execute(
            "SELECT symbol, COUNT(*) AS n, "
            "       COALESCE(SUM(realized_pnl), 0) AS pnl "
            "FROM paper_positions "
            "WHERE symbol IS NOT NULL "
            "GROUP BY symbol "
            "ORDER BY ABS(pnl) DESC LIMIT 15"
        )]
        # Classification arrival rate — bucket by hour for an activity chart.
        rate_rows = [dict(r) for r in conn.execute(
            "SELECT substr(classified_at, 1, 13) AS hour, COUNT(*) AS n "
            "FROM classifications GROUP BY hour ORDER BY hour ASC"
        )]
        # Posted stop-loss per symbol: the SL the channel published on its
        # latest OPEN signal for each symbol. The dashboard draws this as the
        # stop line on open copy-trader positions — Freqtrade's own stop is
        # -99%/liquidation here because exits are channel-driven, so the posted
        # SL is the meaningful level. Iterate ascending so the latest wins.
        posted_sl: dict[str, float] = {}
        for r in conn.execute(
            "SELECT symbol, sl FROM classifications "
            "WHERE kind = 'open' AND sl IS NOT NULL AND symbol IS NOT NULL "
            "ORDER BY msg_id ASC"
        ):
            posted_sl[r["symbol"]] = r["sl"]
    finally:
        conn.close()

    return JSONResponse({
        "ok": True,
        "msg_count": msg_count,
        "classification_count": cls_count,
        "last_msg": dict(last_msg) if last_msg else None,
        "kind_distribution": kinds,
        "positions": {
            "open": positions_open,
            "closed": positions_closed,
            "realized_pnl_total_usd": round(realized_pnl_total or 0, 2),
        },
        "equity_timeline": equity_rows,
        "per_symbol": per_symbol,
        "rate_by_hour": rate_rows,
        "recent_classifications": recent_classifications,
        "recent_positions": recent_positions,
        "posted_sl": posted_sl,
    })


@app.get("/api/closed_trades")
async def api_closed_trades():
    """Aggregate closed trades across the fleet for the trades tab.

    Uses the server-side complete, paginated epoch ledger. Returns a flat list
    sorted newest-first with everything a chart card needs. A stopped epoch's
    trades come from its record, under the record key (#277); a running bot
    never repeats a trade a record owns.
    """
    records = _records()
    sources = [(bot["key"], bot["name"], _trade_cache.get(bot["key"]), bot.get("baseline") or {},
                (_cache["bots"].get(bot["key"]) or {}).get("dry_run"), False) for bot in BOTS]
    # A record reports no stop placeholder: None instead of a baseline.
    sources += [(rid, record["snapshot"].get("name"), record["trades"], None,
                 record["mode"] == "paper", True) for rid, record in records.by_id.items()]
    out: list[dict] = []
    for key, name, trades, baseline, dry_run, stopped in sources:
        if trades is None:
            continue
        for t in trades:
            if t.get("is_open") or not t.get("close_timestamp"):
                continue
            if not stopped and trade_identity(t) in records.owned:
                continue
            entry = t.get("open_rate")
            stoploss_pct = None if baseline is None else baseline.get("worst_trade_pct", -5.0) / 100.0
            stop_price = entry * (1 + stoploss_pct) if entry and stoploss_pct is not None else None
            out.append({
                "bot_key": key,
                "bot_name": name,
                "dry_run": dry_run,
                "stopped": stopped,
                "pair": t.get("pair"),
                "open_date": t.get("open_date"),
                "close_date": t.get("close_date"),
                "open_ts": t.get("open_timestamp"),
                "close_ts": t.get("close_timestamp"),
                "open_rate": entry,
                "close_rate": t.get("close_rate"),
                "stop_rate": stop_price,
                "stoploss_pct": None if stoploss_pct is None else stoploss_pct * 100,
                "profit_pct": t.get("profit_pct"),
                "profit_abs": t.get("profit_abs"),
                "exit_reason": t.get("exit_reason"),
                "duration_min": t.get("trade_duration"),
                "is_win": (t.get("profit_abs") or 0) > 0,
            })
    out.sort(key=lambda x: x.get("close_ts") or 0, reverse=True)
    return JSONResponse({"trades": out, "count": len(out)})


@app.get("/api/trade_candles/{bot_key}")
async def api_trade_candles(bot_key: str, pair: str, timeframe: str = "1h",
                            limit: int = 500, start_ms: int | None = None,
                            end_ms: int | None = None):
    """Fetch candles from the execution venue, with a bounded request window."""
    # Venue market data outlives a bot, so a stopped epoch's record is served too.
    bot = _bot_meta(bot_key) or (_records().by_id.get(bot_key) or {}).get("snapshot")
    if not bot:
        return JSONResponse({"error": "unknown bot"}, status_code=404)
    if bot.get("venue") != "hyperliquid":
        return await api_binance_candles(pair, timeframe, limit, start_ms, end_ms)
    pair = pair.strip().upper()
    if not _PAIR_RE.fullmatch(pair) or not pair.endswith("/USDC:USDC"):
        return JSONResponse({"error": "invalid Hyperliquid pair"}, status_code=400)
    if timeframe not in _ALLOWED_TIMEFRAMES:
        return JSONResponse({"error": "invalid timeframe"}, status_code=400)
    interval_ms = int(timeframe[:-1]) * {"m": 60_000, "h": 3_600_000, "d": 86_400_000}[timeframe[-1]]
    limit = max(10, min(limit, 500))
    end = min(int(end_ms or time.time() * 1000), int(time.time() * 1000))
    start = max(int(start_ms or 0), end - (limit - 1) * interval_ms)
    if start >= end or start < 0:
        return JSONResponse({"error": "invalid candle window"}, status_code=400)
    try:
        async with httpx.AsyncClient() as client:
            r = await client.post("http://hl-gateway:8080/accounting/info", json={
                "type": "candleSnapshot", "req": {"coin": pair.split("/")[0],
                "interval": timeframe, "startTime": start, "endTime": end}}, timeout=90)
            r.raise_for_status()
            rows = r.json()
            candles = sorted([[int(c["t"]), float(c["o"]), float(c["c"]),
                               float(c["l"]), float(c["h"]), float(c["v"])]
                              for c in rows if start <= int(c["t"]) <= end])[-limit:]
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        return JSONResponse({"error": "Hyperliquid candles unavailable; retry shortly"}, status_code=502)
    return JSONResponse({"pair": pair, "timeframe": timeframe, "source": "Hyperliquid",
                         "candles": candles, "start_ms": start, "end_ms": end})


@app.get("/api/binance_candles")
async def api_binance_candles(
    pair: str,
    timeframe: str = "1h",
    limit: int = 500,
    start_ms: int | None = None,
    end_ms: int | None = None,
):
    """Hit Binance public klines REST directly. No auth needed, supports
    any timeframe, no Freqtrade-bot dependency. Used by the trades-tab
    candle charts so closed-trade history can be visualized at any
    timeframe even after a bot is killed.

    start_ms / end_ms (optional) center the fetched window on a specific
    time range. Without them Binance returns the most-recent `limit`
    candles, which doesn't cover trades older than a few days at low TFs.

    Binance kline schema:
      [open_time_ms, open, high, low, close, volume, close_time_ms, ...]

    We normalize to the same shape as /api/candles/{bot_key}:
      [date_ms, open, close, low, high, volume]
    """
    pair = pair.strip().upper()
    if not _PAIR_RE.match(pair):
        return JSONResponse({"error": "invalid pair"}, status_code=400)
    if timeframe not in _ALLOWED_TIMEFRAMES:
        return JSONResponse({"error": "invalid timeframe"}, status_code=400)
    limit = max(10, min(limit, 1000))

    # Futures pairs are "BASE/QUOTE:SETTLE" (e.g. TAO/USDT:USDT). Strip the
    # settle suffix for the Binance symbol and route to the USDⓈ-M futures
    # klines endpoint, which carries every perp symbol (incl. 1000PEPE etc.).
    # Spot pairs keep the spot endpoint. Both return the same kline schema.
    is_futures = ":" in pair
    symbol = pair.split(":", 1)[0].replace("/", "")
    url = ("https://fapi.binance.com/fapi/v1/klines" if is_futures
           else "https://api.binance.com/api/v3/klines")
    params: dict[str, int | str] = {"symbol": symbol, "interval": timeframe, "limit": limit}
    if start_ms is not None:
        params["startTime"] = int(start_ms)
    if end_ms is not None:
        params["endTime"] = int(end_ms)
    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(
                url,
                params=params,
                timeout=REQUEST_TIMEOUT,
            )
            if r.status_code != 200:
                return JSONResponse({"error": f"HTTP {r.status_code}"}, status_code=502)
            rows = r.json()
    except Exception as exc:
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=502)

    ohlc = []
    for row in rows:
        try:
            ohlc.append([
                int(row[0]),       # open_time_ms
                float(row[1]),     # open
                float(row[4]),     # close
                float(row[3]),     # low
                float(row[2]),     # high
                float(row[5]),     # volume
            ])
        except Exception:
            continue
    return JSONResponse({"pair": pair, "timeframe": timeframe, "candles": ohlc})


@app.get("/api/candles/{bot_key}")
async def api_candles(bot_key: str, pair: str, timeframe: str = "1h", limit: int = 200):
    """Proxy bot's pair_candles endpoint, return normalized OHLC.

    Inputs are validated and forwarded as proper httpx params (no string
    concatenation into the URL), so a malicious `pair` can't smuggle extra
    query params or path traversal into the upstream Freqtrade REST.
    """
    bot = _bot_meta(bot_key)
    if not bot and bot_key in _records().by_id:
        return JSONResponse({"error": "Bot candles unavailable: this epoch has stopped and its bot "
                                      "no longer runs", "unavailable": True}, status_code=410)
    if not bot:
        return JSONResponse({"error": "bot not found"}, status_code=404)
    pair = pair.strip().upper()
    if not _PAIR_RE.match(pair):
        return JSONResponse({"error": "invalid pair"}, status_code=400)
    if timeframe not in _ALLOWED_TIMEFRAMES:
        return JSONResponse({"error": "invalid timeframe"}, status_code=400)
    limit = max(10, min(limit, 1000))

    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{bot['url']}/api/v1/pair_candles",
                auth=_api_auth(bot['url']),
                params={"pair": pair, "timeframe": timeframe, "limit": limit},
                timeout=REQUEST_TIMEOUT,
            )
            if r.status_code != 200:
                return JSONResponse({"error": f"HTTP {r.status_code}"}, status_code=502)
            data = r.json()
    except Exception as exc:
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=502)

    cols = data.get("columns", [])
    rows = data.get("data", [])
    idx = {c: i for i, c in enumerate(cols)}
    needed = ("date", "open", "high", "low", "close", "volume")
    if not all(k in idx for k in needed):
        return JSONResponse({"error": "unexpected schema"}, status_code=502)
    ohlc = []
    for row in rows:
        try:
            ohlc.append([
                row[idx["date"]],
                row[idx["open"]], row[idx["close"]],
                row[idx["low"]], row[idx["high"]],
                row[idx["volume"]],
            ])
        except Exception:
            continue
    return JSONResponse({"pair": pair, "timeframe": timeframe, "candles": ohlc})


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request, "index.html")
