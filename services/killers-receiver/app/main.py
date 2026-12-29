"""killers-receiver — Binance-Killers-VIP signal copy-trader executor.

Listens for classified-message events from the killers_bot observer,
translates them to Freqtrade Futures REST calls against the configured
Hyperliquid live/dry executor.

Pipeline:
  observer.py → POST /event → this receiver →
    open  → POST /forceenter  (BTC/USDC:USDC, risk-sized order, capped leverage)
    close → POST /forceexit   (look up trade by signal_id+symbol)
    move_sl / chat / increase → log only (Phase 2)

Position graph: SQLite table mapping (signal_id, symbol) → freqtrade
trade_id so close events can find the right position to exit.

Env vars:
  KILLERS_FT_BASE_URL       Freqtrade REST base (http://ft-killers-scalp:8080)
  KILLERS_FT_USERNAME       REST basic-auth (falls back to
                            FREQTRADE__API_SERVER__USERNAME)
  KILLERS_FT_PASSWORD       REST basic-auth (falls back to
                            FREQTRADE__API_SERVER__PASSWORD)
  KILLERS_INGRESS_TOKEN     REQUIRED. Bearer token every caller must present
                            on every route except /healthz. Startup fails
                            without it — this process can open leveraged
                            positions and shares a Docker network with
                            unrelated applications.
  KILLERS_DB                SQLite path for position graph
  KILLERS_RISK_USD          target loss at the signal's posted stop
  KILLERS_MIN_MARGIN_USD    venue minimum; signal is skipped if budget is smaller
  KILLERS_MAX_OPEN          serialized portfolio admission cap
  KILLERS_BUMP_TO_MIN_NOTIONAL  when "true", an entry whose risk-sized order
                            falls below the venue minimum is raised TO the
                            minimum instead of skipped, as long as the loss at
                            the stop stays within KILLERS_MAX_BUMP_RISK_USD
  KILLERS_MAX_BUMP_RISK_USD cap on the PLANNED stop loss of a bumped entry —
                            same semantics as KILLERS_RISK_USD: sized at the
                            mark, so market-fill slippage, fees and a stop-limit
                            that misses its edge can exceed it
  KILLERS_BOT_LABEL         instance identity. When set, drives BOTH the logger
                            name and the Telegram-alert prefix. When unset (or
                            empty) each keeps its legacy default: logger
                            "killers-receiver", alert "[killers-scalp]". The
                            insiders forward-measurement instance sets "insiders-scalp".
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import secrets

import aiohttp
from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel

from .tp_plan import executable_targets
from .tp_policy import parse_policy, snapshot_policy, preflight, executable_source_targets, snapshot_nearby, nearby_allocations

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s | %(message)s",
)
# Per-instance identity. The SAME image (killers-receiver:latest) runs as both
# the live Killers copy-trader AND the Insiders/Dennis forward-measurement
# instance. KILLERS_BOT_LABEL lets the insiders instance tag its logs and
# Telegram alerts as "insiders-scalp" instead of masquerading as the Killers
# bot. Unset → legacy defaults (logger "killers-receiver", alert "[killers-scalp]").
logger = logging.getLogger(os.environ.get("KILLERS_BOT_LABEL") or "killers-receiver")


# ── Config ─────────────────────────────────────────────────────────────────

# Long enough that guessing is hopeless, short enough that
# `openssl rand -hex 24` (48 chars) clears it without thought.
_MIN_INGRESS_TOKEN_LEN = 24


class Config:
    def __init__(self):
        self.ft_base = os.environ.get(
            "KILLERS_FT_BASE_URL", "http://ft-killers-scalp:8080"
        )
        # Per-bot credentials when provided, else the fleet-wide pair that
        # docker-compose already injects. Keeping the fallback here (rather
        # than in compose interpolation) means a deploy that has not yet
        # created the per-bot secrets behaves exactly as before.
        self.ft_user = (
            os.environ.get("KILLERS_FT_USERNAME")
            or os.environ.get("FREQTRADE__API_SERVER__USERNAME")
            or "freqtrader"
        )
        self.ft_pass = (
            os.environ.get("KILLERS_FT_PASSWORD")
            or os.environ.get("FREQTRADE__API_SERVER__PASSWORD")
            or "mastertrader"
        )
        # Ingress authentication. Both receivers sit on the shared external
        # dokploy-network next to ~25 unrelated containers, and POST /event
        # moves real money on a funded Hyperliquid account. Required, not
        # optional: an unset token raises here so the container dies loudly at
        # startup instead of quietly serving an open trading endpoint. Replay
        # is already bounded by the UNIQUE msg_id ingress dedup, so a static
        # bearer token — not an HMAC — is the proportionate control.
        self.ingress_token = os.environ.get("KILLERS_INGRESS_TOKEN", "").strip()
        if not self.ingress_token:
            raise RuntimeError(
                "KILLERS_INGRESS_TOKEN is required — refusing to start an "
                "unauthenticated trading ingress. Set it on this container and "
                "on every client: observer (KILLERS_RECEIVER_TOKEN / "
                "INSIDERS_RECEIVER_TOKEN), Freqtrade (SIGNAL_RECEIVER_TOKEN), "
                "dashboard (KILLERS_RECEIVER_TOKEN / INSIDERS_RECEIVER_TOKEN)."
            )
        if len(self.ingress_token) < _MIN_INGRESS_TOKEN_LEN:
            raise RuntimeError(
                f"KILLERS_INGRESS_TOKEN must be at least "
                f"{_MIN_INGRESS_TOKEN_LEN} characters "
                f"(got {len(self.ingress_token)}); generate one with "
                f"`openssl rand -hex 24`"
            )
        self.db_path = os.environ.get(
            "KILLERS_DB", "/var/lib/killers/receiver.sqlite"
        )
        # V2 sizes from the signal's posted stop. Legacy fixed values remain
        # readable for rollback and for a deliberately SL-optional deployment.
        self.stake_usd = float(os.environ.get("KILLERS_STAKE_USD", "10"))
        self.leverage = float(os.environ.get("KILLERS_LEVERAGE", "2"))
        self.risk_usd = float(os.environ.get("KILLERS_RISK_USD", "1"))
        self.min_margin_usd = float(os.environ.get("KILLERS_MIN_MARGIN_USD", "5"))
        self.max_margin_usd = float(os.environ.get("KILLERS_MAX_MARGIN_USD", "10"))
        self.max_leverage = float(os.environ.get("KILLERS_MAX_LEVERAGE", "3"))
        # Must match Freqtrade's stoploss_on_exchange_limit_ratio. Sizing to
        # the trigger alone understates loss when a stop-limit fills at the
        # adverse edge of its execution band.
        self.stop_limit_ratio = float(os.environ.get(
            "KILLERS_STOP_LIMIT_RATIO", "0.98",
        ))
        if not 0 < self.stop_limit_ratio <= 1:
            raise ValueError("KILLERS_STOP_LIMIT_RATIO must be in (0, 1]")
        # Smallest notional (stake × leverage) the venue will accept, matched
        # to Freqtrade's effective floor: Hyperliquid $10 minimum order ×
        # 1.05 amount reserve ÷ 0.93 stop buffer (class stoploss -0.07)
        # ≈ $11.29. Entries risk-sized below this cannot fill at the $1 risk
        # contract and are skipped instead of bumped.
        self.min_notional_usd = float(os.environ.get(
            "KILLERS_MIN_NOTIONAL_USD", "11.3",
        ))
        self.require_posted_sl = os.environ.get(
            "KILLERS_REQUIRE_POSTED_SL", "true"
        ).lower() in ("true", "1", "yes")
        self.max_open = int(os.environ.get("KILLERS_MAX_OPEN", "10"))
        # Opt-in: raise a too-small entry to the venue minimum rather than skip
        # it. Off by default so the "never raise risk for the venue minimum"
        # contract below still holds unless a deployment chooses otherwise.
        self.bump_to_min_notional = os.environ.get(
            "KILLERS_BUMP_TO_MIN_NOTIONAL", "false"
        ).lower() in ("true", "1", "yes")
        self.max_bump_risk_usd = float(os.environ.get("KILLERS_MAX_BUMP_RISK_USD", "5"))
        # Telegram-alert prefix identity (see logger note above). Default keeps
        # the Killers tag; the insiders instance sets KILLERS_BOT_LABEL=insiders-scalp.
        # `or` (not a default arg) so an empty string falls back too — matches
        # the logger's empty-string handling and avoids "[]" alert prefixes.
        self.bot_label = os.environ.get("KILLERS_BOT_LABEL") or "killers-scalp"
        # Where to ping for human-readable Telegram alerts. trade-webhook
        # already proxies to @elder_brain_bot; reusing its /test/notify keeps
        # one Telegram code path for the whole fleet. Empty string disables.
        self.notify_url = os.environ.get(
            "KILLERS_NOTIFY_URL", "http://trade-webhook:8088/test/notify"
        )
        # Shared secret trade-webhook requires on /test/notify once it sets
        # TRADE_WEBHOOK_NOTIFY_TOKEN (#59). Sent as X-Notify-Token only when
        # set here; unset keeps the legacy unauthenticated POST. Never logged.
        self.notify_token = os.environ.get("TRADE_WEBHOOK_NOTIFY_TOKEN", "").strip()
        # Max acceptable slippage from the signal's entry boundary, as
        # percent. LONG: skip if mark > entry_hi * (1 + pct/100).
        # SHORT: skip if mark < entry_lo * (1 - pct/100).
        # Set to 0 to disable. Default 3% — matches the HYPE #2144 case
        # study where we filled +6.78% above entry_hi and lost 7%.
        self.max_entry_slippage_pct = float(os.environ.get(
            "KILLERS_MAX_ENTRY_SLIPPAGE_PCT", "3.0",
        ))
        # Limit-in-zone entry (Insiders/Track-A "fill like the signaler"):
        # when the slippage gate WOULD skip an open because mark has run
        # past the posted entry zone, instead of discarding the signal,
        # rest a LIMIT order at the near edge of the zone (LONG → entry_hi,
        # SHORT → entry_lo). The limit price structurally bounds slippage
        # (you can never fill worse than the zone edge), so it replaces the
        # skip on a breach. Marks WITHIN the gate are untouched (market).
        # Requires the slippage gate on (max_entry_slippage_pct > 0) and
        # usable entry bounds; bounds-missing still fails closed. Resting
        # entries live for Freqtrade's `unfilledtimeout.entry` then cancel.
        self.entry_limit_in_zone = (os.environ.get(
            "KILLERS_ENTRY_LIMIT_IN_ZONE", "true",
        ).lower() in ("true", "1", "yes"))
        # Phase 2: place LIMIT exit orders at each TP at open-time instead
        # of waiting for the channel to announce target hits. Default ON
        # because the Killers signaler explicitly publishes the full TP
        # ladder at open and never closes at non-TP prices manually —
        # channel close_partial msgs are post-hoc announcements of fills
        # the exchange already captured.
        self.active_tp_limits = (os.environ.get(
            "KILLERS_ACTIVE_TP_LIMITS", "true",
        ).lower() in ("true", "1", "yes"))
        self.tp_allocations = parse_policy(os.environ.get("KILLERS_TP_ALLOCATIONS", ""))
        self.tp_mode = os.environ.get("KILLERS_TP_MODE", "legacy")
        if self.tp_mode not in ("legacy", "nearest_source"):
            raise ValueError("KILLERS_TP_MODE must be legacy or nearest_source")
        if self.tp_mode == "nearest_source" and self.tp_allocations:
            raise ValueError("nearest_source cannot be combined with explicit TP allocations")
        if (self.tp_allocations or self.tp_mode == "nearest_source") and (not self.active_tp_limits or execution_venue() != "hyperliquid"):
            raise ValueError("KILLERS_TP_ALLOCATIONS requires active Hyperliquid TP limits")
        # Reconciler tick interval for target_orders state transitions.
        self.target_reconcile_sec = int(os.environ.get(
            "KILLERS_TARGET_RECONCILE_SEC", "20",
        ))
        # Posted-SL hard stop — OFF by default. When on, force-exit an open
        # position once mark price breaches the signal's posted SL, instead of
        # riding to the channel's (delayed) close or to liquidation. This
        # CHANGES the measured object from "copy the channel" to "copy the
        # posted plan with a stop", so it is an explicit opt-in mode, not the
        # default. Evidence: research/killers_sl_replay/RESULTS.md — a posted-SL
        # stop halves the loss and removes liquidations across residual models
        # (both still lose; do-not-fund stands). Replicates the third posted
        # level (the bot already replicates entry + the TP ladder).
        self.posted_sl = (os.environ.get(
            "KILLERS_POSTED_SL", "false",
        ).lower() in ("true", "1", "yes"))


# ── Symbol mapping ─────────────────────────────────────────────────────────

# Channel uses bare symbols (BTC, ETH). The execution venue is selected with
# KILLERS_EXECUTION_VENUE: Binance uses BTC/USDT:USDT while Hyperliquid uses
# BTC/USDC:USDC.  Keep venue aliases separate: the same meme perp is named
# 1000PEPE on Binance and kPEPE (normalised by CCXT to KPEPE) on Hyperliquid.
SYMBOL_ALIASES = {
    "PEPE":   "1000PEPE",
    "SHIB":   "1000SHIB",
    "FLOKI":  "1000FLOKI",
    "BONK":   "1000BONK",
    "GOLD":   "XAUT",        # channel typo correction
}

HYPERLIQUID_SYMBOL_ALIASES = {
    "PEPE": "kPEPE",
    "1000PEPE": "kPEPE",
    "KPEPE": "kPEPE",
    "SHIB": "kSHIB",
    "1000SHIB": "kSHIB",
    "KSHIB": "kSHIB",
    "FLOKI": "kFLOKI",
    "1000FLOKI": "kFLOKI",
    "KFLOKI": "kFLOKI",
    "BONK": "kBONK",
    "1000BONK": "kBONK",
    "KBONK": "kBONK",
    "GOLD": "PAXG",
    "RNDR": "RENDER",
    "MATIC": "POL",
}


def execution_venue() -> str:
    """Return the configured derivative execution venue (safe default: Binance)."""
    venue = os.environ.get("KILLERS_EXECUTION_VENUE", "binance").strip().lower()
    return venue if venue in ("binance", "hyperliquid") else "binance"


def to_hyperliquid_coin(symbol: str) -> Optional[str]:
    """Map a channel symbol to Hyperliquid's public API coin name."""
    if not symbol:
        return None
    upper = symbol.upper()
    return HYPERLIQUID_SYMBOL_ALIASES.get(upper, upper)


def to_freqtrade_pair(symbol: str) -> Optional[str]:
    """Map a channel symbol to the configured venue's CCXT perp pair."""
    if not symbol:
        return None
    if execution_venue() == "hyperliquid":
        coin = to_hyperliquid_coin(symbol)
        return f"{coin.upper()}/USDC:USDC" if coin else None
    sym = SYMBOL_ALIASES.get(symbol.upper(), symbol.upper())
    return f"{sym}/USDT:USDT"


def to_binance_perp_symbol(symbol: str) -> Optional[str]:
    """`BTC` → `BTCUSDT` (Binance USDT-M perp futures symbol).

    Same aliasing as `to_freqtrade_pair` so 1000PEPE etc. map correctly.
    Returns None if symbol is missing or empty.
    """
    if not symbol:
        return None
    sym = SYMBOL_ALIASES.get(symbol.upper(), symbol.upper())
    return f"{sym}USDT"


# ── Target parser ──────────────────────────────────────────────────────────

# Killers signals carry an explicit target ladder in the raw text:
#   "TARGETS: 0.0945 - 0.0990 - 0.1050 - 0.1125 - 0.1200 - 0.1300"
# The classifier only captures a single `tp` field. For the upfront
# already-past-targets guard we parse the full ladder directly from the
# raw text. Robust to: extra whitespace, mixed dash styles (- / – / —),
# scientific notation, lone "Targets:" lines with no values (returns []).
import re as _re

_TARGETS_LINE_RE = _re.compile(
    r"^[^\S\r\n]*TARGETS?[^\S\r\n]*:[^\S\r\n]*(.+)$",
    _re.IGNORECASE | _re.MULTILINE,
)
_NUMBER_RE = _re.compile(r"\d+(?:[.,]\d+)?(?:[eE][-+]?\d+)?")
# Note: unsigned. The channel uses `-` as a separator and sometimes drops
# the space ("68.00 -72.00"). Matching a signed number there would steal
# the dash and parse `-72.00`, which is then dropped by the positivity
# filter, silently losing that target. Targets in real signals are
# always positive, so we match unsigned and skip the ambiguity.


def extract_targets_from_text(text: Optional[str]) -> list[float]:
    """Pull the ordered target ladder from a Killers signal body.

    Returns a list of positive floats in the order they appear, or [] if
    no targets line is present. Channel format examples:
      "TARGETS: 59.50 - 62.00 - 65.00 - 68.00 - 72.00 - 77.00 - 83.00 - 90.00"
      "Targets: 0.0945 - 0.0990 - 0.1050"
    The function ignores any non-positive matches (defensive against the
    SL line or noisy parser output) and silently skips unparseable tokens.
    """
    if not text or not isinstance(text, str):
        return []
    m = _TARGETS_LINE_RE.search(text)
    if not m:
        return []
    tail = m.group(1)
    raw_nums = _NUMBER_RE.findall(tail)
    out: list[float] = []
    for r in raw_nums:
        try:
            v = float(r.replace(",", "."))
        except ValueError:
            continue
        if v > 0:
            out.append(v)
    return out


def filter_remaining_targets(
    targets: list[float], current_price: float, direction: str,
) -> list[float]:
    """Return targets still 'ahead' of current price for the given direction.

    LONG  → keep targets > current_price (sorted ascending: nearest first).
    SHORT → keep targets < current_price (sorted descending: nearest first).

    Empty input or unknown direction → []. Caller MUST treat [] as 'all
    targets already crossed' (skip the open).
    """
    if not targets or not isinstance(current_price, (int, float)) or current_price <= 0:
        return []
    direction_lc = (direction or "").lower()
    if direction_lc == "long":
        remaining = sorted(t for t in targets if t > current_price)
    elif direction_lc == "short":
        remaining = sorted((t for t in targets if t < current_price), reverse=True)
    else:
        return []
    return remaining


async def get_binance_mark_price(symbol: str,
                                  session=None) -> Optional[float]:
    """Fetch Binance USDT-M futures mark price for a perp symbol.

    Returns None on any failure (HTTP error, non-2xx, parse error, network).
    Caller MUST treat None as 'cannot verify price' and fail closed (skip
    the open) to avoid entering after all targets are already crossed.

    If `session` is provided, reuses it (persistent connection pool, ~10-100ms
    saved on warm path). If None, creates a one-shot session.
    """
    binance_sym = to_binance_perp_symbol(symbol)
    if not binance_sym:
        return None
    url = "https://fapi.binance.com/fapi/v1/premiumIndex"
    timeout = aiohttp.ClientTimeout(total=3)
    try:
        if session is not None:
            ctx = session.get(url, params={"symbol": binance_sym}, timeout=timeout)
            async with ctx as r:
                return await _parse_binance_mark(r, binance_sym)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.get(url, params={"symbol": binance_sym}) as r:
                return await _parse_binance_mark(r, binance_sym)
    except Exception as e:
        logger.warning("binance mark price fetch error %s: %s", binance_sym, e)
        return None


async def _parse_binance_mark(r, binance_sym: str) -> Optional[float]:
    if r.status != 200:
        logger.warning("binance mark price HTTP %d for %s", r.status, binance_sym)
        return None
    data = await r.json()
    price = data.get("markPrice")
    if price is None:
        return None
    try:
        p = float(price)
    except (TypeError, ValueError):
        return None
    import math
    if not math.isfinite(p) or p <= 0:
        return None
    return p


async def get_hyperliquid_mark_price(symbol: str,
                                     session=None) -> Optional[float]:
    """Fetch Hyperliquid's current perp midpoint from the public info API.

    Hyperliquid's lightweight ``allMids`` endpoint is the best execution
    reference for the receiver's entry-slippage and wrong-side-stop guards.
    It requires no wallet and keeps all derivative price checks on the same
    venue that will execute the order.
    """
    coin = to_hyperliquid_coin(symbol)
    if not coin:
        return None
    url = os.environ.get("HYPERLIQUID_INFO_URL", "https://api.hyperliquid.xyz/info")
    timeout = aiohttp.ClientTimeout(total=3)
    try:
        if session is not None:
            ctx = session.post(url, json={"type": "allMids"}, timeout=timeout)
            async with ctx as r:
                return await _parse_hyperliquid_mid(r, coin)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.post(url, json={"type": "allMids"}) as r:
                return await _parse_hyperliquid_mid(r, coin)
    except Exception as e:
        logger.warning("hyperliquid midpoint fetch error %s: %s", coin, e)
        return None


async def _parse_hyperliquid_mid(r, coin: str) -> Optional[float]:
    if r.status != 200:
        logger.warning("hyperliquid midpoint HTTP %d for %s", r.status, coin)
        return None
    data = await r.json()
    if not isinstance(data, dict):
        return None
    raw = data.get(coin)
    if raw is None:
        return None
    try:
        price = float(raw)
    except (TypeError, ValueError):
        return None
    import math
    return price if math.isfinite(price) and price > 0 else None


async def get_execution_mark_price(symbol: str,
                                   session=None) -> Optional[float]:
    """Fetch price from the venue that will execute this receiver's orders."""
    if execution_venue() == "hyperliquid":
        return await get_hyperliquid_mark_price(symbol, session=session)
    return await get_binance_mark_price(symbol, session=session)


# ── Position graph (SQLite) ─────────────────────────────────────────────────

POSITION_SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
    pos_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id       INTEGER,
    symbol          TEXT NOT NULL,
    pair            TEXT NOT NULL,
    direction       TEXT NOT NULL,
    state           TEXT NOT NULL,           -- requested / open / closed / failed
    open_msg_id     INTEGER NOT NULL UNIQUE, -- idempotency: same channel msg = same trade attempt
    open_date       TEXT NOT NULL,
    stake_usd       REAL,
    leverage        REAL,
    sl_distance_pct REAL,
    ft_trade_id     INTEGER,
    close_msg_id    INTEGER,
    close_date      TEXT,
    close_reason    TEXT,
    last_event_at   TEXT,
    pct_open        REAL NOT NULL DEFAULT 100,  -- 100=full, 50=half closed, 0=fully closed
    targets_remaining TEXT                       -- JSON array of remaining TPs (ahead of entry price)
);
CREATE TABLE IF NOT EXISTS events (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    pos_id      INTEGER REFERENCES positions(pos_id),
    msg_id      INTEGER NOT NULL,
    event_at    TEXT NOT NULL,
    kind        TEXT NOT NULL,
    payload     TEXT,
    response    TEXT,
    UNIQUE(pos_id, msg_id, kind)  -- idempotency: same (position, msg, kind) cannot re-fire
);
CREATE INDEX IF NOT EXISTS idx_pos_signal_symbol ON positions(signal_id, symbol);
CREATE INDEX IF NOT EXISTS idx_pos_state ON positions(state);

CREATE TABLE IF NOT EXISTS ingress_events (
    -- Audit row inserted at the TOP of handle_event before ANY processing.
    -- Even if the handler crashes (500), there's a permanent trail of what
    -- arrived. Codex bug 2026-05-27 19:38 lost msg 3471 with no audit row.
    ingress_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_id       INTEGER NOT NULL UNIQUE,    -- channel msg id, idempotent
    received_at  TEXT NOT NULL,
    msg_date     TEXT,                       -- channel-side timestamp
    kind         TEXT,                       -- classification kind, if available
    symbol       TEXT,
    signal_id    INTEGER,
    raw_payload  TEXT NOT NULL,              -- full {msg, classification} json
    final_action TEXT,                       -- handler outcome (force_enter,
                                              -- entry_rejected, force_exit,
                                              -- exit_rejected, skipped,
                                              -- audit_only, ignored, error,
                                              -- or NULL if crashed)
    final_status INTEGER,                    -- HTTP status returned to observer
    completed_at TEXT,
    executor_status INTEGER,                 -- Freqtrade status of the call this
                                              -- delivery made (NULL: no call)
    executor_error TEXT                      -- Freqtrade error when not 2xx
);
CREATE INDEX IF NOT EXISTS idx_ingress_kind ON ingress_events(kind);
CREATE INDEX IF NOT EXISTS idx_ingress_action ON ingress_events(final_action);

CREATE TABLE IF NOT EXISTS ingress_revisions (
    -- Append-only: ONE row per /event delivery (#64). `ingress_events` keeps
    -- the FIRST payload per msg_id (INSERT OR IGNORE) but its final_* columns
    -- are overwritten by every later delivery, so after an edit (e.g. chat ->
    -- open) that row pairs the old input with the new outcome. Use THIS table
    -- to pair each delivery's input with its own outcome; `ingress_events` is
    -- left unchanged for existing readers (/ingress, reprocess_ingress).
    -- Identical redeliveries (observer retry/backfill) also get a row: each
    -- is a real delivery. Audit only: nothing here gates execution.
    rev_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_id        INTEGER NOT NULL,
    received_at   TEXT NOT NULL,
    msg_edit_date TEXT,                      -- payload.msg.edit_date, if any
    kind          TEXT,
    symbol        TEXT,
    signal_id     INTEGER,
    raw_payload   TEXT NOT NULL,             -- full {msg, classification} json
    final_action  TEXT,                      -- this delivery's own outcome
    final_status  INTEGER,                   -- NULL if the handler died
    completed_at  TEXT,
    executor_status INTEGER,                 -- as ingress_events (#125)
    executor_error  TEXT
);
CREATE INDEX IF NOT EXISTS idx_ingress_rev_msg ON ingress_revisions(msg_id, rev_id);

CREATE TABLE IF NOT EXISTS target_orders (
    -- Phase 2: active limit-order placement at each signal TP.
    -- Set-and-forget on open: parse TARGETS line → place LIMIT exit at
    -- each TP via /forceexit ordertype=limit → exchange fills the TPs
    -- as price walks. Channel "Target N hit" messages become dedupe
    -- audit only (the exchange already executed it).
    target_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    pos_id      INTEGER NOT NULL REFERENCES positions(pos_id),
    idx         INTEGER NOT NULL,           -- 0-based index in the signal's target ladder
    price       REAL NOT NULL,              -- TP price (limit price)
    amount      REAL NOT NULL,              -- base-currency slice assigned to this TP
    state       TEXT NOT NULL DEFAULT 'pending',
                                            -- pending: not yet posted to FT
                                            -- active: limit order open on FT
                                            -- filled: exchange filled the limit
                                            -- cancelled: explicitly cancelled
                                            -- rejected: FT rejected (precision, min-notional, etc)
                                            -- skipped: filtered out before placement
    ft_order_id TEXT,                       -- exchange order id (from FT trade.orders[])
    placed_at   TEXT,
    filled_at   TEXT,
    last_check_at TEXT,
    submitted_at TEXT,
    prior_order_ids TEXT,
    notes       TEXT
);
CREATE INDEX IF NOT EXISTS idx_target_orders_pos ON target_orders(pos_id, state);
CREATE INDEX IF NOT EXISTS idx_target_orders_state ON target_orders(state);

CREATE TABLE IF NOT EXISTS exit_requests (
    -- #126: every non-ladder exit the receiver submits to Freqtrade, with
    -- WHY. Freqtrade 2026.7's /forceexit accepts no exit tag, so all of them
    -- (and an operator's manual close) land as exit_reason=force_exit.
    -- attribute_exit_orders() maps Freqtrade's exit orders back to these
    -- rows and to target_orders (the TP ladder ledger).
    request_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    pos_id       INTEGER REFERENCES positions(pos_id),
    ft_trade_id  INTEGER NOT NULL,
    reason       TEXT NOT NULL,     -- channel_close | channel_partial_close |
                                    -- signal_update_close | signal_update_tp1 |
                                    -- posted_sl
    msg_id       INTEGER,           -- source channel message (NULL: posted_sl)
    ordertype    TEXT NOT NULL,     -- market | limit
    submitted_at TEXT NOT NULL,     -- written before the /forceexit await
    answered_at  TEXT,              -- NULL if the call raised
    ft_status    INTEGER,
    ft_order_id  TEXT               -- when the receiver identified the order
);
CREATE INDEX IF NOT EXISTS idx_exit_requests_pos ON exit_requests(pos_id);

CREATE TABLE IF NOT EXISTS receiver_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Default partial-close pct when the signal doesn't specify ("TP1 hit", "took
# profit on half", etc). 50% mirrors the most common Killers channel pattern
# (close half on first TP, runner stays). Tune via env if it doesn't match.
DEFAULT_PARTIAL_PCT = 50.0

# Residual threshold below which a partial close is treated as a full close.
# Avoids leaving 0.1% dust positions open after rounding.
FULL_CLOSE_RESIDUAL_PCT = 0.5


def init_db(path: str) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(POSITION_SCHEMA)
    # #126: exits submitted from here on are recorded in exit_requests, so a
    # force_exit order older than this cannot be told apart from a manual one.
    conn.execute(
        "INSERT OR IGNORE INTO receiver_meta (key, value) VALUES ('exit_ledger_since', ?)",
        (datetime.now(timezone.utc).isoformat(),),
    )
    from .tp_migration import SCHEMA as MIGRATION_SCHEMA
    conn.executescript(MIGRATION_SCHEMA)
    # #125: executor outcome columns on the ingress audit. NULL on rows
    # written before the migration; existing rows are never rewritten.
    for table in ("ingress_events", "ingress_revisions"):
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for column, ctype in (("executor_status", "INTEGER"),
                              ("executor_error", "TEXT")):
            if column not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ctype}")
    target_columns = {r[1] for r in conn.execute("PRAGMA table_info(target_orders)")}
    for column in ("submitted_at", "prior_order_ids"):
        if column not in target_columns:
            conn.execute(f"ALTER TABLE target_orders ADD COLUMN {column} TEXT")
    # Migration: ALTER TABLE adds `pct_open` column to legacy databases that
    # predate the partial-close tracking. DEFAULT 100 means existing rows are
    # treated as fully open, which matches their pre-migration semantics.
    try:
        conn.execute("ALTER TABLE positions ADD COLUMN pct_open REAL NOT NULL DEFAULT 100")
    except sqlite3.OperationalError:
        pass  # column already exists — schema already up to date
    # Migration: add targets_remaining column. NULL on legacy rows is fine —
    # the target-guard only consults it on new opens.
    try:
        conn.execute("ALTER TABLE positions ADD COLUMN targets_remaining TEXT")
    except sqlite3.OperationalError:
        pass
    position_columns = {r[1] for r in conn.execute("PRAGMA table_info(positions)")}
    if "tp_policy" not in position_columns:
        conn.execute("ALTER TABLE positions ADD COLUMN tp_policy TEXT")
    # Migration: absolute posted SL price per position, for the KILLERS_POSTED_SL
    # hard-stop mode. NULL on legacy rows → those positions are never SL-exited
    # (mode only acts on positions opened with a parsed posted SL).
    try:
        conn.execute("ALTER TABLE positions ADD COLUMN sl_abs REAL")
    except sqlite3.OperationalError:
        pass
    # Migration: add UNIQUE(pos_id, msg_id, kind) on events for partial-close
    # idempotency. SQLite can't ALTER TABLE ADD CONSTRAINT, so the index is
    # created instead — same effect for our INSERT OR IGNORE pattern.
    #
    # If legacy data already contains (pos_id, msg_id, kind) duplicates from
    # the pre-fix era (when close_partial collapsed to close_full and re-fired
    # on redelivery), CREATE UNIQUE INDEX raises IntegrityError. Auto-dedupe:
    # keep the oldest event_id per group, delete the rest. Log loudly so any
    # historical loss of audit rows is operator-visible.
    try:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_events_pos_msg_kind "
            "ON events(pos_id, msg_id, kind)"
        )
    except sqlite3.IntegrityError:
        dupe_count = conn.execute(
            "SELECT COUNT(*) FROM events e WHERE EXISTS ("
            "  SELECT 1 FROM events e2 "
            "  WHERE e2.pos_id = e.pos_id AND e2.msg_id = e.msg_id "
            "  AND e2.kind = e.kind AND e2.event_id < e.event_id)"
        ).fetchone()[0]
        logger.error(
            "[MIGRATION] %d duplicate event rows detected before applying "
            "UNIQUE(pos_id, msg_id, kind) index. Auto-deduping (keeping oldest "
            "event_id per group). Audit rows lost — symptom of pre-fix "
            "redelivery double-firing.", dupe_count,
        )
        conn.execute(
            "DELETE FROM events WHERE event_id NOT IN ("
            "  SELECT MIN(event_id) FROM events GROUP BY pos_id, msg_id, kind"
            ")"
        )
        conn.execute(
            "CREATE UNIQUE INDEX idx_events_pos_msg_kind "
            "ON events(pos_id, msg_id, kind)"
        )
    except sqlite3.OperationalError:
        pass  # index already exists
    return conn


def find_active_position(
    conn: sqlite3.Connection, signal_id: Optional[int], symbol: str
) -> tuple[Optional[dict], str]:
    """Look up the active position for this (signal_id, symbol).

    Returns (position_dict_or_None, reason). `reason` is one of:
      'matched_by_signal_id' — exact signal_id + symbol match
      'matched_by_symbol_unique' — the message names no signal and only one
                                   active position for this symbol exists
      'other_signal_only' — the message names a signal that holds no active
                            position on this symbol, while another signal
                            does. Never acted on (#96).
      'no_match' — no active position for this symbol at all
      'ambiguous' — the message names no signal and several active
                    positions hold this symbol; refuse to close blindly
                    (closing the wrong trade is worse than missing the close).
    """
    if signal_id is not None:
        row = conn.execute(
            "SELECT * FROM positions "
            "WHERE signal_id = ? AND symbol = ? AND state IN ('open', 'requested') "
            "ORDER BY open_date DESC LIMIT 1",
            (signal_id, symbol),
        ).fetchone()
        if row:
            return dict(row), "matched_by_signal_id"

    rows = conn.execute(
        "SELECT * FROM positions "
        "WHERE symbol = ? AND state IN ('open', 'requested') "
        "ORDER BY open_date DESC",
        (symbol,),
    ).fetchall()
    if signal_id is not None:
        # #96: a message that names a signal acts on THAT signal's position
        # or on nothing. Falling back by symbol here cannot tell "no signal
        # named" from "the named signal's position is already gone and a
        # newer signal now holds the coin", and closed the newer trade.
        return None, ("other_signal_only" if rows else "no_match")

    # Fallback by symbol for messages without a signal id — ONLY if exactly
    # one active position exists (codex review finding #3).
    if len(rows) == 1:
        return dict(rows[0]), "matched_by_symbol_unique"
    if len(rows) > 1:
        return None, "ambiguous"
    return None, "no_match"


def _prior_action_for_msg(conn: sqlite3.Connection, pos: dict,
                          msg_id, kind: str) -> Optional[tuple[int, str]]:
    """#64/#96: at most ONE executing action per source message, message-wide.

    An edited Telegram message is re-forwarded with a fresh classification,
    and the observer re-forwards on every edit, so UNIQUE(pos_id, msg_id,
    kind) alone lets one message act twice: on the same position if its kind
    changes between edits (#64), or on a second position once the first has
    closed (#96). Every action path acts on exactly one position per message,
    so a second action anywhere is never part of a legitimate instruction.
    Returns (pos_id, kind) of the action the message already took (so the
    caller must NOT execute), or None.

    Every `events` row is an executed or claimed action (only the open,
    close_*, signal_update and move_sl paths insert; chat/skipped/logged
    write none), so any row counts. A message that opened a position also
    counts even before its 'open' row lands (that row is written after the
    FT await).

    A same-kind redelivery on the same position returns None so the caller's
    INSERT OR IGNORE dedupe path handles it unchanged. Synchronous — callers
    must run this and their claim INSERT with no await in between.
    """
    rows = conn.execute(
        "SELECT pos_id, kind FROM events WHERE msg_id = ? ORDER BY event_id",
        (msg_id,),
    ).fetchall()
    if any(r["pos_id"] == pos["pos_id"] and r["kind"] == kind for r in rows):
        return None
    if rows:
        return rows[0]["pos_id"], rows[0]["kind"]
    opener = conn.execute(
        "SELECT pos_id FROM positions WHERE open_msg_id = ? LIMIT 1", (msg_id,),
    ).fetchone()
    if opener is not None:
        return opener["pos_id"], "open"
    return None


def _open_edit_refusal(conn: sqlite3.Connection, msg_id, kind: str) -> Optional[dict]:
    """#64 for the open path: a message that already acted as a close or
    update on some position and is edited into `open` must not open a new
    position. chat writes no events rows, so a chat -> open edit still opens
    once; an `open` row for this msg is left to the open_msg_id dedupe."""
    prior = conn.execute(
        "SELECT pos_id, kind FROM events WHERE msg_id = ? AND kind != 'open' "
        "ORDER BY event_id LIMIT 1",
        (msg_id,),
    ).fetchone()
    if prior is None:
        return None
    return _kind_change_deduped({"pos_id": prior["pos_id"]}, msg_id, kind,
                                prior["kind"])


def _kind_change_deduped(pos: dict, msg_id, kind: str, prior_kind: str,
                         prior_pos_id: Optional[int] = None) -> dict:
    if prior_pos_id is None:
        prior_pos_id = pos["pos_id"]
    if prior_pos_id == pos["pos_id"]:
        logger.warning(
            "[EDIT KIND-CHANGE IGNORED] msg_id=%s pos_id=%d already acted as %s; "
            "edited delivery as %s NOT executed", msg_id, pos["pos_id"],
            prior_kind, kind)
        reason = (f"msg already acted as {prior_kind} on this position "
                  f"(edited message, kind changed to {kind})")
    else:
        logger.warning(
            "[SECOND ACTION REFUSED] msg_id=%s already acted as %s on pos_id=%d; "
            "delivery as %s on pos_id=%d NOT executed", msg_id, prior_kind,
            prior_pos_id, kind, pos["pos_id"])
        reason = (f"msg already acted as {prior_kind} on pos {prior_pos_id}; "
                  f"refusing {kind} on pos {pos['pos_id']}")
    return {"action": "deduped", "reason": reason,
            "pos_id": pos["pos_id"], "kind": kind, "prior_kind": prior_kind,
            "prior_pos_id": prior_pos_id}


def _refuse_if_msg_already_acted(conn: sqlite3.Connection, pos: dict,
                                 msg_id, kind: str) -> Optional[dict]:
    """Synchronous #64/#96 gate: the deduped result to return, or None."""
    prior = _prior_action_for_msg(conn, pos, msg_id, kind)
    if prior is None:
        return None
    return _kind_change_deduped(pos, msg_id, kind, prior[1], prior[0])


# ── Sizing ─────────────────────────────────────────────────────────────────


def _bump_to_min_notional(cfg, sl_dist: float) -> Optional[tuple[float, float, float]]:
    """Size an entry at exactly the venue minimum notional.

    Used only when the risk-sized order is below the venue minimum and the
    deployment opted in (KILLERS_BUMP_TO_MIN_NOTIONAL). Planned loss at the stop
    becomes ``min_notional × sl_dist`` (sl_dist already at the adverse
    stop-limit edge), which must stay within KILLERS_MAX_BUMP_RISK_USD. Like
    KILLERS_RISK_USD this is a sizing target, not a hard guarantee.
    Returns None when that ceiling, or the margin/leverage caps, cannot be met,
    in which case the caller skips as before.
    """
    notional = float(cfg.min_notional_usd)
    if notional * sl_dist > float(getattr(cfg, "max_bump_risk_usd", 0.0)) + 1e-9:
        return None
    max_margin = max(cfg.min_margin_usd, cfg.max_margin_usd)
    # Smallest integer leverage that fits the margin cap, then back off while
    # the margin would fall under the configured minimum.
    leverage = max(1, math.ceil(notional / max_margin))
    while leverage > 1 and notional / leverage < cfg.min_margin_usd:
        leverage -= 1
    if leverage > cfg.max_leverage:
        return None
    # Round margin UP to the cent: flooring could land a cent under the venue
    # minimum and turn the bump into a skip.
    stake = math.ceil(notional / leverage * 100.0) / 100.0
    if not (cfg.min_margin_usd <= stake <= max_margin):
        return None
    return stake, float(leverage), sl_dist


def compute_stake(
    classification: dict,
    cfg: Config,
    *,
    effective_entry: Optional[float] = None,
    stop_limit_ratio: Optional[float] = None,
) -> tuple[float, float, Optional[float]]:
    """Return (stake_usd, leverage, sl_distance_pct).

    V2 sizing model:
      loss_at_stop ~= margin * leverage * sl_distance_pct
      target loss is KILLERS_RISK_USD, with margin and leverage capped.

    ``effective_entry`` is the price the order can actually fill at: current
    mark for a market order or the submitted limit price. The stop distance
    also uses the adverse stop-limit fill edge, not just the posted trigger.
    The signal midpoint remains a compatibility fallback for pure unit tests
    and deliberately SL-optional deployments.
    """
    sl = classification.get("sl")
    entry_range = classification.get("entry_range") or []
    entry = classification.get("entry")

    # Compute entry midpoint
    if entry_range and isinstance(entry_range, list) and len(entry_range) == 2:
        try:
            lo, hi = float(entry_range[0]), float(entry_range[1])
            entry_mid = (lo + hi) / 2
        except (TypeError, ValueError):
            entry_mid = None
    elif isinstance(entry, (int, float)):
        entry_mid = float(entry)
    else:
        entry_mid = None

    entry_ref = (
        float(effective_entry)
        if isinstance(effective_entry, (int, float)) and effective_entry > 0
        else entry_mid
    )
    ratio = stop_limit_ratio
    if ratio is None:
        ratio = float(getattr(cfg, "stop_limit_ratio", 1.0))
    if not 0 < ratio <= 1:
        raise ValueError("stop_limit_ratio must be in (0, 1]")

    sl_dist = None
    if entry_ref and isinstance(sl, (int, float)):
        sl_price = float(sl)
        direction = str(classification.get("direction") or "").lower()
        if direction not in ("long", "short"):
            direction = "long" if sl_price < entry_ref else "short"
        # Freqtrade places a SELL limit below a long stop trigger and a BUY
        # limit above a short trigger (exchange._get_stop_limit_rate).
        stop_fill = sl_price * (ratio if direction == "long" else (2 - ratio))
        sl_dist = abs(entry_ref - stop_fill) / entry_ref

    if not sl_dist or sl_dist <= 0:
        return cfg.stake_usd, cfg.leverage, None

    max_margin = max(cfg.min_margin_usd, cfg.max_margin_usd)
    raw_leverage = cfg.risk_usd / (max_margin * sl_dist)
    if raw_leverage < 1.0:
        leverage = 1.0
        stake = cfg.risk_usd / sl_dist
    else:
        leverage = min(raw_leverage, cfg.max_leverage)
        stake = cfg.risk_usd / (sl_dist * leverage)
    if execution_venue() == "hyperliquid":
        # The venue only accepts integer leverage. Round up within the
        # existing cap and recompute margin for the SAME desired notional.
        notional = stake * leverage
        leverage = max(1, min(math.ceil(leverage), math.floor(cfg.max_leverage)))
        stake = notional / leverage
    stake = min(max_margin, stake)
    too_small = (stake < cfg.min_margin_usd
                 or stake * leverage < getattr(cfg, "min_notional_usd", 0.0))
    if too_small and getattr(cfg, "bump_to_min_notional", False):
        bumped = _bump_to_min_notional(cfg, sl_dist)
        if bumped is not None:
            return bumped
    # Without the opt-in, never increase risk merely to satisfy the venue's
    # minimum order size: the caller skips an entry whose risk budget cannot
    # fund the minimum.
    if stake < cfg.min_margin_usd:
        return 0.0, round(leverage, 2), sl_dist
    # Floor to cents so presentation rounding cannot overshoot the risk cap.
    stake = math.floor(stake * 100.0) / 100.0
    return stake, round(leverage, 2), sl_dist


# ── Freqtrade REST calls ───────────────────────────────────────────────────


async def ft_force_enter(
    cfg: Config, pair: str, direction: str, stake: float, leverage: float,
    session=None, ordertype: str = "market", price: Optional[float] = None,
    entry_tag: Optional[str] = None,
) -> dict:
    """POST /forceenter to the killers Freqtrade bot. Returns response dict.

    Per Freqtrade docs: side is 'long' or 'short'; stakeamount in quote currency;
    leverage as float.

    `ordertype` defaults to 'market' (immediate fill). Pass 'limit' + `price`
    to rest a LIMIT entry at a specific price — used by the limit-in-zone
    path so a signal whose mark has already run past the posted entry zone
    is captured at the signaler's price on a pullback (or expires unfilled
    per Freqtrade's `unfilledtimeout.entry`) instead of being market-chased.

    If `session` is provided (a pre-authed aiohttp.ClientSession), reuses it.
    Falls back to a one-shot session if None — keeps the function usable
    outside the FastAPI lifespan (tests, ad-hoc scripts).
    """
    url = f"{cfg.ft_base}/api/v1/forceenter"
    body = {
        "pair": pair,
        "side": direction,
        "stakeamount": round(stake, 2),
        "leverage": leverage,
        "ordertype": ordertype,
    }
    if ordertype == "limit" and price is not None:
        body["price"] = float(price)
    if entry_tag:
        body["entry_tag"] = entry_tag
    timeout = aiohttp.ClientTimeout(total=10)
    if session is not None:
        async with session.post(url, json=body, timeout=timeout) as r:
            txt = await r.text()
            return {"status": r.status, "body": txt}
    auth = aiohttp.BasicAuth(cfg.ft_user, cfg.ft_pass)
    async with aiohttp.ClientSession() as s:
        async with s.post(url, json=body, auth=auth, timeout=timeout) as r:
            txt = await r.text()
            return {"status": r.status, "body": txt}


async def ft_force_exit(cfg: Config, trade_id: int,
                        pct: Optional[float] = None,
                        session=None) -> dict:
    """POST /forceexit. `pct` (0–100) is the fraction of the CURRENT remaining
    position to close — NOT the fraction of original size. The receiver
    converts original-percentage-point signals into remaining-fraction before
    calling this (see _process_event close branch).

    Freqtrade's `amount` field is base-currency size, NOT a percentage. For a
    real partial close we must look up the trade's current amount and send
    `current_amount * pct/100`. Without the lookup, Freqtrade treats any
    `amount` we pass as base coins and either over-closes or rejects.

    Passing `pct=None` or `pct>=100` omits `amount` so Freqtrade closes the
    whole trade. If the trade lookup fails for a partial we fail closed —
    don't fall through to a full close, that would amplify the signaler's
    intent. Returns a synthetic `{status: 0, body: "<error>"}` so the
    caller's status gate treats it as not-accepted.
    """
    url = f"{cfg.ft_base}/api/v1/forceexit"
    body: dict[str, Any] = {"tradeid": str(trade_id), "ordertype": "market"}
    if pct is not None and pct < 100:
        trade = await ft_get_trade(cfg, trade_id, session=session)
        if trade is None:
            logger.error("ft_force_exit partial: cannot fetch trade %d", trade_id)
            return {"status": 0, "body": f"cannot fetch trade {trade_id} for partial exit"}
        raw_amount = trade.get("amount")
        # Freqtrade may return amount as int, float, or string (Decimal-typed
        # JSON). Coerce defensively. Reject NaN/inf/negative/zero.
        try:
            current_amount = float(raw_amount) if raw_amount is not None else None
        except (TypeError, ValueError):
            logger.error("ft_force_exit partial: trade %d amount unparseable: %r",
                         trade_id, raw_amount)
            return {"status": 0,
                    "body": f"trade {trade_id} amount unparseable: {raw_amount!r}"}
        import math
        if (current_amount is None
                or not math.isfinite(current_amount)
                or current_amount <= 0):
            logger.error("ft_force_exit partial: trade %d has bad amount %r",
                         trade_id, raw_amount)
            return {"status": 0,
                    "body": f"trade {trade_id} amount unusable: {raw_amount!r}"}
        body["amount"] = round(current_amount * pct / 100.0, 8)
    timeout = aiohttp.ClientTimeout(total=10)
    if session is not None:
        async with session.post(url, json=body, timeout=timeout) as r:
            txt = await r.text()
            return {"status": r.status, "body": txt}
    auth = aiohttp.BasicAuth(cfg.ft_user, cfg.ft_pass)
    async with aiohttp.ClientSession() as s:
        async with s.post(url, json=body, auth=auth, timeout=timeout) as r:
            txt = await r.text()
            return {"status": r.status, "body": txt}


async def ft_get_trade(cfg: Config, trade_id: int,
                       session=None) -> Optional[dict]:
    url = f"{cfg.ft_base}/api/v1/trade/{trade_id}"
    timeout = aiohttp.ClientTimeout(total=5)
    try:
        if session is not None:
            async with session.get(url, timeout=timeout) as r:
                if r.status == 200:
                    return await r.json()
                return None
        auth = aiohttp.BasicAuth(cfg.ft_user, cfg.ft_pass)
        async with aiohttp.ClientSession() as s:
            async with s.get(url, auth=auth, timeout=timeout) as r:
                if r.status == 200:
                    return await r.json()
    except Exception as e:
        logger.warning("ft_get_trade failed: %s", e)
    return None


async def ft_force_exit_limit(cfg: Config, trade_id: int, amount: float,
                              price: float, session=None) -> dict:
    """POST /forceexit with ordertype=limit at a specific price + amount.

    Used by Phase 2 active-TP placement. Each TP gets its own resting
    LIMIT exit order at the exchange — fills automatically when price
    crosses the TP, no need for the receiver to react to channel
    "Target N hit" announcements.

    Caller MUST have already computed `amount` in base currency (slice
    of the position) and verified `price` is on the favorable side
    relative to current mark. Returns `{status, body}` like the market
    helpers.
    """
    url = f"{cfg.ft_base}/api/v1/forceexit"
    body: dict[str, Any] = {
        "tradeid": str(trade_id),
        "ordertype": "limit",
        "amount": round(float(amount), 8),
        "price": float(price),
    }
    timeout = aiohttp.ClientTimeout(total=10)
    if session is not None:
        async with session.post(url, json=body, timeout=timeout) as r:
            txt = await r.text()
            return {"status": r.status, "body": txt}
    auth = aiohttp.BasicAuth(cfg.ft_user, cfg.ft_pass)
    async with aiohttp.ClientSession() as s:
        async with s.post(url, json=body, auth=auth, timeout=timeout) as r:
            txt = await r.text()
            return {"status": r.status, "body": txt}


async def ft_cancel_open_order(cfg: Config, trade_id: int,
                               session=None) -> dict:
    """DELETE /api/v1/trades/{tradeid}/open-order — cancel the trade's current
    open order (Freqtrade allows exactly one open exit order per trade, so this
    clears whatever resting TP-ladder limit is live before we post a new
    consolidated exit).

    No prior cancel path existed in this codebase — the phase-2 cascade relied
    on FT implicitly cancelling the previous exit when a new /forceexit arrives.
    The signal_update `close_at_target_1` path wants an EXPLICIT cancel first so
    the ladder limit is provably gone before the consolidated TP1 limit is
    posted. Uses Freqtrade's documented cancel endpoint.

    Returns `{status, body}` like the other REST helpers. A 404/no-open-order is
    NOT fatal for the caller (nothing to cancel is fine) — the caller decides.
    """
    url = f"{cfg.ft_base}/api/v1/trades/{trade_id}/open-order"
    timeout = aiohttp.ClientTimeout(total=10)
    if session is not None:
        async with session.delete(url, timeout=timeout) as r:
            txt = await r.text()
            return {"status": r.status, "body": txt}
    auth = aiohttp.BasicAuth(cfg.ft_user, cfg.ft_pass)
    async with aiohttp.ClientSession() as s:
        async with s.delete(url, auth=auth, timeout=timeout) as r:
            txt = await r.text()
            return {"status": r.status, "body": txt}


async def ft_open_trades(cfg: Config, session=None) -> Optional[list[dict]]:
    """Return the list of open trades from FT, or None on transport
    failure. Returning `None` (not `[]`) is important so the position
    reconciler can distinguish "FT says zero open trades" (a valid
    closed-detection signal) from "FT was unreachable" (must skip the
    reconcile to avoid false-closing every open position — incident
    2026-05-28 19:58 UTC on WLD #8 after ft-killers-scalp restart).
    """
    url = f"{cfg.ft_base}/api/v1/status"
    timeout = aiohttp.ClientTimeout(total=5)
    try:
        if session is not None:
            async with session.get(url, timeout=timeout) as r:
                if r.status == 200:
                    return await r.json()
                logger.warning("ft_open_trades non-200 status=%d", r.status)
                return None
        auth = aiohttp.BasicAuth(cfg.ft_user, cfg.ft_pass)
        async with aiohttp.ClientSession() as s:
            async with s.get(url, auth=auth, timeout=timeout) as r:
                if r.status == 200:
                    return await r.json()
                logger.warning("ft_open_trades non-200 status=%d", r.status)
                return None
    except Exception as e:
        logger.warning("ft_open_trades failed: %s", e)
    return None


# ── HTTP API ───────────────────────────────────────────────────────────────


class EventPayload(BaseModel):
    msg: dict
    classification: dict


# ── Phase 2: active TP-limit-order placement ─────────────────────────────


def _phase2_lock() -> Optional["asyncio.Lock"]:
    """Return the cascade lock if the app has finished startup. Tests
    that hand-wire `app.state` may omit it — return None so the call
    paths degrade to no-locking (single-threaded test invocation is
    safe without it).
    """
    return getattr(app.state, "phase2_lock", None)


async def _place_target_limits(
    cfg: Config, conn: sqlite3.Connection,
    pos_id: int, ft_trade_id: int,
    targets: list[float], slice_amount: float,
    session=None,
) -> list[dict]:
    """Serialize creation, including the read/plan/insert steps."""
    lock = _phase2_lock()
    if lock is not None:
        async with lock:
            return await _place_target_limits_inner(
                cfg, conn, pos_id, ft_trade_id, targets, slice_amount, session)
    return await _place_target_limits_inner(
        cfg, conn, pos_id, ft_trade_id, targets, slice_amount, session)


async def _place_target_limits_inner(
    cfg: Config, conn: sqlite3.Connection,
    pos_id: int, ft_trade_id: int,
    targets: list[float], slice_amount: float,
    session=None,
) -> list[dict]:
    """Persist the TP ladder and place ONLY the first target as a limit exit.

    Freqtrade allows exactly one open exit order per trade — posting N
    `/forceexit` calls in a row causes FT to cancel each prior order as the
    next arrives (incident 2026-05-28 19:21 UTC on WLD #8: 7 cancels +
    1 timeout). This function now persists all targets in 'pending' state
    and delegates the actual placement to `_adopt_or_post_next_tp()`, which
    handles both the open-time case and the post-fill cascade case.

    Returns a list shaped like the caller's audit/log expects:
      [{target_id, idx, price, amount, state, ft_order_id?}, ...]
    At most one entry is active. Hyperliquid allocations are grouped using
    actual fills and venue precision; unplannable rows are blocked. Read
    outages and confirmed throttling are retryable, while ambiguous POST
    outcomes require order reconciliation before any further submission.
    """
    if session is None:
        session = getattr(app.state, "ft_session", None)
    existing = conn.execute(
        "SELECT target_id,idx,price,amount,state,ft_order_id FROM target_orders "
        "WHERE pos_id=? ORDER BY idx", (pos_id,),
    ).fetchall()
    if existing:
        return [dict(row) for row in existing]
    placed: list[dict] = []
    trade_snapshot = None
    plan = [(idx, float(price), round(float(slice_amount), 8))
            for idx, price in enumerate(targets)]
    planning_error = None
    frozen_policy = None
    if execution_venue() == "hyperliquid":
        trade_snapshot = await ft_get_trade(cfg, ft_trade_id, session=session)
        if trade_snapshot is None:
            return []  # delayed-fill reconciliation will retry the read
        try:
            position = conn.execute("SELECT tp_policy, sl_abs FROM positions WHERE pos_id=?", (pos_id,)).fetchone()
            frozen_policy = json.loads(position["tp_policy"]) if position and position["tp_policy"] else None
            if frozen_policy:
                plan = (nearby_allocations(trade_snapshot, frozen_policy)
                        if frozen_policy.get("mode") == "nearest_source"
                        else executable_source_targets(trade_snapshot, frozen_policy))
            else:
                plan = executable_targets(trade_snapshot, targets, min_notional=10,
                                          planned_stop=position["sl_abs"] if position else None)
        except (ValueError, ArithmeticError, TypeError) as exc:
            planning_error = str(exc)
            if frozen_policy:
                plan = [(row["idx"], float(row["price"]), 0.0) for row in frozen_policy["targets"]]
            else:
                plan = [(idx, float(price), 0.0) for idx, price in enumerate(targets)]
        if not plan:
            return []  # entry is not filled yet; never allocate requested size
    # Step 1: persist every target as 'pending'. UNIQUE not enforced at
    # the schema level; (pos_id, idx) is unique by construction here.
    for idx, tp_price, planned_amount in plan:
        state = "blocked" if planning_error else "pending"
        cur = conn.execute(
            "INSERT INTO target_orders (pos_id, idx, price, amount, state, notes) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (pos_id, idx, float(tp_price), planned_amount, state,
             planning_error or ("frozen source allocation v1" if frozen_policy else "legacy late-target consolidation")),
        )
        placed.append({
            "target_id": cur.lastrowid, "idx": idx, "price": float(tp_price),
            "amount": planned_amount, "state": state,
            "ft_order_id": None,
        })

    # Adopt an existing exit or submit the first pending allocation. The
    # outer lock covers the entire creation path, including its snapshot.
    activated = await _adopt_or_post_next_tp(
        cfg, conn, pos_id, ft_trade_id, session=session,
        trade_snapshot=trade_snapshot,
    )
    if activated is not None:
        # Patch our return list to reflect the activated/rejected row.
        for entry in placed:
            if entry["target_id"] == activated["target_id"]:
                entry.update(activated)
                break
    return placed


async def _adopt_or_post_next_tp(
    cfg: Config, conn: sqlite3.Connection,
    pos_id: int, ft_trade_id: int,
    session=None, trade_snapshot=None,
) -> Optional[dict]:
    """Make exactly one target row 'active' on the trade.

    Strategy:
      1. Find the lowest-idx 'pending' target_orders row for this pos.
      2. GET /trade/{ft_trade_id} — if any open limit exit already exists
         that matches a pending row's price (operator manual placement,
         or carry-over from receiver restart), adopt it: mark the row
         'active' with that order_id + actual amount from FT. Skip POST.
      3. Otherwise POST `/forceexit ordertype=limit` at the next pending
         price. FT's response body is just `{"result": "Created ..."}` —
         not a trade snapshot — so re-GET `/trade/{id}` immediately after
         to discover the freshly-created order_id by matching limit price.

    Returns the affected target state, or None when another active order
    or a terminal ladder state prevents submission.
    """
    if session is None:
        session = getattr(app.state, "ft_session", None)

    if conn.execute(
        "SELECT 1 FROM target_orders WHERE pos_id=? "
        "AND state IN ('active','rejected','blocked','cancelled') LIMIT 1", (pos_id,),
    ).fetchone():
        return None  # invalid plans and operator cancellations need explicit review
    pending_rows = conn.execute(
        "SELECT target_id, idx, price, amount, state, submitted_at, prior_order_ids FROM target_orders "
        "WHERE pos_id=? AND state IN ('pending','retry','unknown','placing') ORDER BY idx ASC",
        (pos_id,),
    ).fetchall()
    if not pending_rows:
        return None
    next_row = pending_rows[0]
    target_id = next_row["target_id"]
    idx = next_row["idx"]
    tp_price = float(next_row["price"])
    slice_amount = float(next_row["amount"])

    def mark(state, reason):
        conn.execute(
            "UPDATE target_orders SET state=?, notes=?, last_check_at=? WHERE target_id=?",
            (state, reason, datetime.now(timezone.utc).isoformat(), target_id),
        )
        return {"target_id": target_id, "idx": idx, "price": tp_price,
                "amount": slice_amount, "state": state, "reason": reason}

    # ── Step A: try to adopt an existing open limit exit ──────────────
    trade = trade_snapshot if trade_snapshot is not None else await ft_get_trade(
        cfg, ft_trade_id, session=session)
    if trade is None:
        return mark("unknown" if next_row["state"] in ("unknown", "placing") else "retry",
                    "trade lookup unavailable; no order submitted")
    if trade is not None:
        # Side filter: long-close=sell, short-close=buy. Prevents adopting
        # an unrelated same-price limit on the wrong side (codex
        # 019e7030 review). Killers config blocks position adjustment so
        # cross-side limits shouldn't appear, but cost-free belt + suspenders.
        is_short = bool(trade.get("is_short"))
        existing = _find_open_limit_exit_at_price(
            trade.get("orders") or [], tp_price, is_short=is_short,
        )
        if existing is None and next_row["state"] in ("unknown", "placing"):
            existing = _find_submitted_exit(trade, next_row)
        if existing is not None:
            actual_amount = float(existing.get("amount") or slice_amount)
            order_id = existing.get("order_id")
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                "UPDATE target_orders SET state='active', ft_order_id=?, "
                "amount=?, placed_at=?, last_check_at=?, "
                "notes=COALESCE(notes,'') || ' | adopted existing open exit' "
                "WHERE target_id=?",
                (order_id, actual_amount, now, now, target_id),
            )
            logger.info(
                "[PHASE2] pos=%d idx=%d ADOPTED existing limit at price=%g "
                "order_id=%s amount=%.6f",
                pos_id, idx, tp_price, order_id, actual_amount,
            )
            return {
                "target_id": target_id, "idx": idx, "price": tp_price,
                "amount": actual_amount, "state": "active",
                "ft_order_id": order_id,
            }

    if trade.get("is_open") is False:
        return mark("cancelled", "trade already closed without identifiable target fill")
    if next_row["state"] in ("unknown", "placing"):
        if _exit_orders_since_submission(trade, next_row):
            return mark("unknown", "previous submission outcome unknown; unidentified exit order present")
        return mark("unknown", "executor has no matching order; exchange outcome remains unproven; manual reconciliation required")
    if _has_open_limit_exit(trade.get("orders") or [], bool(trade.get("is_short"))):
        return mark("retry", "another open exit exists; refusing to replace it")
    if execution_venue() == "hyperliquid":
        try:
            if slice_amount <= 0 or slice_amount > float(trade.get("amount") or 0):
                return mark("blocked", "allocation exceeds remaining filled position")
            if slice_amount * tp_price < 10:
                return mark("blocked", "allocation below Hyperliquid minimum notional")
        except (ValueError, TypeError):
            return mark("blocked", "invalid remaining position amount")

    # A migrated first exit may have waited across a crash/restart. Never
    # turn its approved resting limit into an already-crossed immediate exit.
    position = conn.execute("SELECT tp_policy FROM positions WHERE pos_id=?", (pos_id,)).fetchone()
    policy = json.loads(position["tp_policy"]) if position and position["tp_policy"] else None
    if policy and policy.get("migration_id") and idx == policy["targets"][0]["idx"]:
        from decimal import Decimal
        try:
            mark_price = Decimal(str(trade["current_rate"]))
            if not mark_price.is_finite() or mark_price <= 0:
                raise ValueError()
            crossed = tp_price >= float(mark_price) if trade.get("is_short") else tp_price <= float(mark_price)
            if crossed:
                return mark("blocked", "migrated first target crossed before submission; operator review required")
        except (KeyError, ValueError, ArithmeticError):
            return mark("blocked", "fresh mark missing for migrated first target")

    # ── Step B: POST a new limit exit ────────────────────────────────
    # Commit intent BEFORE awaiting. A crash/timeout must never become a
    # blind duplicate submission after restart.
    conn.execute(
        "UPDATE target_orders SET submitted_at=?,prior_order_ids=? WHERE target_id=?",
        (datetime.now(timezone.utc).isoformat(),
         json.dumps([str(o["order_id"]) for o in trade.get("orders", []) if o.get("order_id")]),
         target_id),
    )
    mark("placing", "submitting limit exit")
    try:
        resp = await ft_force_exit_limit(
            cfg, ft_trade_id, slice_amount, tp_price, session=session,
        )
    except Exception as e:
        logger.exception("[PHASE2] /forceexit limit raised for pos=%d idx=%d",
                         pos_id, idx)
        return mark("unknown", f"submission exception: {e}")

    ok = 200 <= resp["status"] < 300
    if not ok:
        logger.error(
            "[PHASE2] target idx=%d price=%g SUBMISSION FAILED pos=%d ft_trade=%d "
            "status=%d body=%s",
            idx, tp_price, pos_id, ft_trade_id, resp["status"],
            (resp.get("body") or "")[:200],
        )
        if resp["status"] == 429:
            state = "retry"
        elif _ft_rpc_rejection(resp):
            state = "rejected"
        elif resp["status"] == 0 or resp["status"] >= 500:
            state = "unknown"
        else:
            state = "rejected"
        return mark(state, f"ft_status={resp['status']} body={resp.get('body','')[:300]}")

    # FT accepted. Body is `{"result": "..."}` not a trade snapshot, so
    # re-fetch /trade and locate the new open limit exit by price. The
    # newly-placed order is the most recently-timestamped open limit
    # matching our price; `_find_open_limit_exit_at_price` already prefers
    # newest by order_timestamp.
    new_order_id = None
    actual_amount = slice_amount
    trade2 = await ft_get_trade(cfg, ft_trade_id, session=session)
    if trade2 is not None:
        is_short2 = bool(trade2.get("is_short"))
        found = _find_open_limit_exit_at_price(
            trade2.get("orders") or [], tp_price, is_short=is_short2,
        )
        if found is None:
            submitted = conn.execute("SELECT * FROM target_orders WHERE target_id=?",
                                     (target_id,)).fetchone()
            found = _find_submitted_exit(trade2, submitted)
        if found is not None:
            new_order_id = found.get("order_id")
            actual_amount = float(found.get("amount") or slice_amount)

    now = datetime.now(timezone.utc).isoformat()
    if not new_order_id:
        return mark("unknown", "executor accepted request but order not yet observed")
    conn.execute(
        "UPDATE target_orders SET state='active', ft_order_id=?, amount=?, "
        "placed_at=?, last_check_at=? WHERE target_id=?",
        (new_order_id, actual_amount, now, now, target_id),
    )
    logger.info(
        "[PHASE2] pos=%d idx=%d POSTED limit at price=%g amount=%.6f "
        "ft_order_id=%s",
        pos_id, idx, tp_price, actual_amount, new_order_id,
    )
    return {
        "target_id": target_id, "idx": idx, "price": tp_price,
        "amount": actual_amount, "state": "active",
        "ft_order_id": new_order_id,
    }


def _ft_rpc_rejection(resp: dict) -> bool:
    """Only a recognized pre-order validation error proves rejection.

    Generic JSON 502 responses remain unknown, just like proxy failures.
    """
    if resp.get("status") != 502:
        return False
    try:
        body = json.loads(resp.get("body") or "")
    except (ValueError, TypeError):
        return False
    message = body.get("error") if isinstance(body, dict) else None
    # Only a positively identified pre-order validation error proves that
    # no order was created. A generic JSON error may still follow a write.
    return isinstance(message, str) and bool(re.search(
        r"Remaining amount of [0-9.]+ would be too small\.?$", message))


# Exchange order timestamps and the receiver's submitted_at come from
# different clocks; allow modest skew before treating an order as older
# than the submission it might belong to.
_SUBMISSION_CLOCK_TOLERANCE_MS = 5000


def _exit_orders_since_submission(trade: dict, row) -> bool:
    """True while a submission's outcome cannot be ruled out from the snapshot.

    Missing intent metadata means the outcome is unknowable here. Otherwise
    any exit-side order absent before the submission keeps the row
    unresolved; absence from the executor is not proof of absence at the venue.
    Never use this helper to authorize resubmission.
    """
    if not row["submitted_at"] or row["prior_order_ids"] is None:
        return True
    try:
        prior = set(json.loads(row["prior_order_ids"]))
        submitted_ms = datetime.fromisoformat(row["submitted_at"]).timestamp() * 1000
    except (ValueError, TypeError):
        return True
    expected_side = "buy" if trade.get("is_short") else "sell"
    for order in trade.get("orders") or []:
        if not isinstance(order, dict):
            continue
        oid = order.get("order_id")
        if oid and str(oid) in prior:
            continue
        if order.get("ft_order_side") != expected_side:
            continue
        ts = order.get("order_timestamp")
        try:
            if ts is not None and float(ts) < submitted_ms - _SUBMISSION_CLOCK_TOLERANCE_MS:
                continue
        except (ValueError, TypeError):
            pass
        return True
    return False


def _find_submitted_exit(trade: dict, row) -> Optional[dict]:
    """Identify an immediate fill without mistaking an older TP for it.

    Ambiguous/missing identity remains unknown. A discovered closed order
    enters the normal active-order reconciler, which records its fill and
    cascades on the next tick without another submission.
    """
    if not row["submitted_at"] or row["prior_order_ids"] is None:
        return None
    try:
        prior = set(json.loads(row["prior_order_ids"]))
        submitted_ms = datetime.fromisoformat(row["submitted_at"]).timestamp() * 1000
        expected_side = "buy" if trade.get("is_short") else "sell"
        matches = []
        for order in trade.get("orders") or []:
            oid = order.get("order_id")
            if not oid or str(oid) in prior:
                continue
            if order.get("order_type") != "limit" or order.get("ft_order_side") != expected_side:
                continue
            if str(order.get("status", "")).lower() != "closed" or float(order.get("filled") or 0) <= 0:
                continue
            if float(order.get("order_timestamp") or 0) < submitted_ms - _SUBMISSION_CLOCK_TOLERANCE_MS:
                continue
            price = float(order.get("price") or order.get("safe_price") or 0)
            amount = float(order.get("amount") or 0)
            if (math.isclose(price, float(row["price"]), rel_tol=.001)
                    and math.isclose(amount, float(row["amount"]), rel_tol=.01)):
                matches.append(order)
        return matches[0] if len(matches) == 1 else None
    except (ValueError, TypeError, ArithmeticError):
        return None


def _find_open_limit_exit_at_price(
    orders: list[dict], target_price: float,
    is_short: bool = False, tol: float = 0.001,
) -> Optional[dict]:
    """Return the open limit exit order whose price matches `target_price`
    within relative tolerance `tol` (default 0.1%) AND whose side matches
    the exit side for this trade (long-close=sell, short-close=buy).
    Prefers the newest by `order_timestamp`. Skips market/closed orders.
    """
    expected_side = "buy" if is_short else "sell"
    candidates: list[tuple[int, dict]] = []
    for o in orders:
        if not isinstance(o, dict):
            continue
        if not o.get("is_open"):
            continue
        if o.get("order_type") != "limit":
            continue
        # Side filter — long trades close via sell limits, short trades
        # close via buy limits. Prevents adopting an unrelated same-price
        # entry limit if one ever exists on the trade.
        if o.get("ft_order_side") != expected_side:
            continue
        price = o.get("safe_price") or o.get("price")
        if price is None:
            continue
        try:
            if abs(float(price) - float(target_price)) / float(target_price) >= tol:
                continue
        except (TypeError, ValueError, ZeroDivisionError):
            continue
        ts = o.get("order_timestamp") or 0
        try:
            ts_int = int(ts)
        except (TypeError, ValueError):
            ts_int = 0
        candidates.append((ts_int, o))
    if not candidates:
        return None
    candidates.sort(key=lambda t: t[0], reverse=True)
    return candidates[0][1]


def _has_open_limit_exit(orders: list[dict], is_short: bool = False) -> bool:
    """True if Freqtrade currently has at least one OPEN limit exit order on
    the trade (long-close=sell, short-close=buy). This is the real-world
    "the position has live TP coverage" check — used to decide whether a
    channel close_partial is genuinely post-hoc (a resting limit will capture
    it → audit-only) or whether the ladder has stalled (no live limit → the
    channel close must be honored via a market exit).
    """
    expected_side = "buy" if is_short else "sell"
    for o in orders:
        if not isinstance(o, dict):
            continue
        if not o.get("is_open"):
            continue
        if o.get("order_type") != "limit":
            continue
        if o.get("ft_order_side") != expected_side:
            continue
        return True
    return False


async def _reconcile_target_orders(
    cfg: Config, conn: sqlite3.Connection, session=None,
) -> dict:
    """Scan active target_orders and transition states based on FT's view.

    For each row state='active': query /trade/{ft_trade_id}, find the
    matching order by ft_order_id (or by price+amount as fallback), and
    transition:
      order.status=='closed' + filled > 0 → state='filled'
      order.status in ('canceled','cancelled','expired') → state='cancelled'
      no matching order found → leave active (might be partial-fill that
                                FT consolidated; safer than guessing)

    Serialized via app.state.phase2_lock so concurrent ticks (background
    loop + manual /target_orders/reconcile endpoint) cannot both pick
    the same pending row and double-POST /forceexit.
    """
    lock = _phase2_lock()
    if lock is not None:
        async with lock:
            return await _reconcile_target_orders_inner(cfg, conn, session)
    return await _reconcile_target_orders_inner(cfg, conn, session)


async def _reconcile_target_orders_inner(
    cfg: Config, conn: sqlite3.Connection, session=None,
) -> dict:
    summary = {"checked": 0, "filled": 0, "cancelled": 0,
               "still_active": 0, "cascaded": 0}
    rows = conn.execute(
        "SELECT t.target_id, t.pos_id, t.idx, t.price, t.amount, t.ft_order_id, "
        "       p.ft_trade_id, p.state AS pos_state "
        "FROM target_orders t JOIN positions p ON p.pos_id = t.pos_id "
        "WHERE t.state = 'active' AND p.state = 'open'"
    ).fetchall()

    # pos_ids whose active target transitioned to filled this tick — we
    # cascade a new TP after the per-row loop completes, so we hold one
    # FT round-trip per fill instead of inlining inside the loop.
    cascade_pos_ids: set[int] = set()
    # Group by ft_trade_id so we query FT once per trade.
    trades_by_id: dict[int, dict] = {}
    for r in rows:
        ft_tid = r["ft_trade_id"]
        if ft_tid is None:
            continue
        if ft_tid not in trades_by_id:
            trade = await ft_get_trade(cfg, ft_tid, session=session)
            if trade is None:
                continue
            trades_by_id[ft_tid] = trade
        trade = trades_by_id.get(ft_tid)
        if trade is None:
            continue
        summary["checked"] += 1
        order = _find_matching_order(trade.get("orders") or [],
                                     r["ft_order_id"], r["price"], r["amount"])
        if order is None:
            conn.execute(
                "UPDATE target_orders SET state='unknown',notes=?,last_check_at=? WHERE target_id=?",
                ("recorded exchange order absent from executor snapshot; reconcile before replacing",
                 datetime.now(timezone.utc).isoformat(), r["target_id"]))
            continue
        status = (order.get("status") or "").lower()
        filled = float(order.get("filled") or 0)
        if status == "closed" and filled > 0:
            conn.execute(
                "UPDATE target_orders SET state='filled', filled_at=?, "
                "last_check_at=? WHERE target_id=?",
                (datetime.now(timezone.utc).isoformat(),
                 datetime.now(timezone.utc).isoformat(), r["target_id"]),
            )
            summary["filled"] += 1
            cascade_pos_ids.add(r["pos_id"])
            logger.info(
                "[PHASE2 RECONCILE] FILLED pos=%d idx=%d price=%g order_id=%s",
                r["pos_id"], r["idx"], r["price"], r["ft_order_id"],
            )
        elif status in ("canceled", "cancelled", "expired", "rejected"):
            conn.execute(
                "UPDATE target_orders SET state='cancelled', notes=?, "
                "last_check_at=? WHERE target_id=?",
                (f"ft_order_status={status}",
                 datetime.now(timezone.utc).isoformat(), r["target_id"]),
            )
            summary["cancelled"] += 1
            # Do NOT cascade after cancellation. A cancel often means FT
            # cancelled our limit due to position close (close_full /
            # liquidation) or operator intervention. Auto-replacing would
            # fight the operator. The OPEN path or a manual /reconcile
            # call re-arms the ladder if needed.
            logger.warning(
                "[PHASE2 RECONCILE] CANCELLED pos=%d idx=%d order_id=%s status=%s",
                r["pos_id"], r["idx"], r["ft_order_id"], status,
            )
        else:
            summary["still_active"] += 1
            conn.execute(
                "UPDATE target_orders SET last_check_at=? WHERE target_id=?",
                (datetime.now(timezone.utc).isoformat(), r["target_id"]),
            )

    # Cascade: for every pos whose active TP just filled, place the next
    # pending TP. This is the core of the cascade design — FT only allows
    # one open exit at a time, so we can't pre-place the whole ladder.
    for pos_id in cascade_pos_ids:
        row = conn.execute(
            "SELECT ft_trade_id, state FROM positions WHERE pos_id=?", (pos_id,)
        ).fetchone()
        if not row or row["state"] != "open" or row["ft_trade_id"] is None:
            continue
        try:
            activated = await _adopt_or_post_next_tp(
                cfg, conn, pos_id, int(row["ft_trade_id"]), session=session,
            )
        except Exception:
            logger.exception("[PHASE2 CASCADE] failed for pos=%d", pos_id)
            continue
        if activated is not None and activated.get("state") == "active":
            summary["cascaded"] += 1
    # Recover confirmed rejections (429) and read outages even if there is
    # no active row. Unknown outcomes are observation-only; invalid plans
    # and explicit cancellations are never automatically rearmed.
    retry_before = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    recover = conn.execute(
        "SELECT DISTINCT t.pos_id, p.ft_trade_id FROM target_orders t "
        "JOIN positions p ON p.pos_id=t.pos_id WHERE p.state='open' "
        "AND p.ft_trade_id IS NOT NULL AND t.state IN ('pending','retry','unknown','placing') "
        "AND (t.last_check_at IS NULL OR t.last_check_at < ?) "
        "AND NOT EXISTS (SELECT 1 FROM target_orders a WHERE a.pos_id=t.pos_id "
        "AND a.state IN ('active','cancelled','rejected','blocked')) "
        "AND NOT EXISTS (SELECT 1 FROM target_orders w WHERE w.pos_id=t.pos_id "
        "AND w.state IN ('retry','unknown','placing') AND w.last_check_at >= ?)",
        (retry_before, retry_before),
    ).fetchall()
    for row in recover:
        activated = await _adopt_or_post_next_tp(
            cfg, conn, row["pos_id"], row["ft_trade_id"], session=session)
        if activated and activated.get("state") == "active":
            summary["cascaded"] += 1
    return summary


def _find_matching_order(orders: list[dict], ft_order_id: Optional[str],
                         target_price: float, expected_amount: float) -> Optional[dict]:
    """Locate a target's matching order in FT's trade.orders[] array.

    Prefers exact ft_order_id match. Falls back to price+amount match for
    limit-type orders only — never matches market orders (those are entries
    or full force-exits, not TPs). When multiple limits match in fallback
    mode, pick the newest by order_timestamp.
    """
    if ft_order_id:
        for o in orders:
            if isinstance(o, dict) and o.get("order_id") == ft_order_id:
                return o
    # Fallback: match by limit + price + amount.
    candidates: list[tuple[int, dict]] = []
    for o in orders:
        if not isinstance(o, dict):
            continue
        if o.get("order_type") != "limit":
            continue
        try:
            price = float(o.get("safe_price") or o.get("price") or 0)
            amount = float(o.get("amount") or 0)
            if (price > 0 and abs(price - float(target_price)) / float(target_price) < 0.001
                    and amount > 0 and abs(amount - float(expected_amount)) / float(expected_amount) < 0.01):
                ts = o.get("order_timestamp") or 0
                try:
                    ts_int = int(ts)
                except (TypeError, ValueError):
                    ts_int = 0
                candidates.append((ts_int, o))
        except (TypeError, ValueError, ZeroDivisionError):
            continue
    if not candidates:
        return None
    candidates.sort(key=lambda t: t[0], reverse=True)
    return candidates[0][1]


# ── Exit attribution (#126) ───────────────────────────────────────────────

# Freqtrade creates a /forceexit order inside the REST call (under its exit
# lock), so the order's timestamp falls between our submit and its answer.
# The slack covers exchange vs host clock skew.
_EXIT_MATCH_SLACK_SEC = 5.0
# A call that raised has no answer time; the client timeout is 10s.
_EXIT_UNANSWERED_WINDOW_SEC = 30.0


def _record_exit_request(conn: sqlite3.Connection, pos: dict, reason: str,
                         msg_id, ordertype: str) -> Optional[int]:
    """Write the intent BEFORE the /forceexit await. Never breaks the exit."""
    try:
        cur = conn.execute(
            "INSERT INTO exit_requests (pos_id, ft_trade_id, reason, msg_id, "
            "ordertype, submitted_at) VALUES (?, ?, ?, ?, ?, ?)",
            (pos.get("pos_id"), pos["ft_trade_id"], reason, msg_id, ordertype,
             datetime.now(timezone.utc).isoformat()),
        )
        return cur.lastrowid
    except Exception:
        logger.exception("exit_requests insert failed pos_id=%s reason=%s",
                         pos.get("pos_id"), reason)
        return None


def _finish_exit_request(conn: sqlite3.Connection, request_id: Optional[int],
                         resp: Optional[dict], ft_order_id=None) -> None:
    """Stamp Freqtrade's answer, or (resp=None) only the identified order."""
    if request_id is None:
        return
    try:
        if resp is None:
            if ft_order_id:
                conn.execute("UPDATE exit_requests SET ft_order_id=? WHERE request_id=?",
                             (str(ft_order_id), request_id))
            return
        status = resp.get("status")
        conn.execute(
            "UPDATE exit_requests SET answered_at=?, ft_status=? WHERE request_id=?",
            (datetime.now(timezone.utc).isoformat(),
             status if isinstance(status, int) else None, request_id),
        )
    except Exception:
        logger.exception("exit_requests update failed request_id=%s", request_id)


def _iso_to_ms(value) -> Optional[float]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp() * 1000


def _tp_label(row: dict, signal_targets: list) -> str:
    """`tp<n>`: n is the target's 1-based place on the signal's posted
    ladder. target_orders.idx is not that number in the legacy planner (it
    indexes the targets still ahead at entry), and order prices are rounded
    to the venue tick, so match the nearest posted target within 1%."""
    try:
        price = float(row["price"])
    except (KeyError, TypeError, ValueError):
        return "tp"
    best = None
    for n, target in enumerate(signal_targets or [], 1):
        try:
            rel = abs(float(target) - price) / float(target)
        except (TypeError, ValueError, ZeroDivisionError):
            continue
        if rel <= 0.01 and (best is None or rel < best[1]):
            best = (n, rel)
    return f"tp{best[0]}" if best else f"tp@{price:g}"


def _exit_request_refused(status) -> bool:
    """An explicit Freqtrade refusal: 4xx, or 502, which its API returns for
    an RPCException raised before any exit order is created. NULL (the call
    raised), 0 (transport/synthetic) and other 5xx (an unhandled error that
    may follow the order write) stay unknown and may still own an order."""
    return isinstance(status, int) and (400 <= status < 500 or status == 502)


def attribute_exit_orders(trade: dict, target_rows: list, requests: list,
                          signal_targets: list,
                          ledger_since: Optional[str]) -> list[dict]:
    """Label every exit-side order on a Freqtrade trade with why it exists.

    Order of evidence, all positive records rather than guesses:
      1. order id recorded on an exit_requests row (signal_update TP1 limit)
      2. order id recorded on a target_orders row → `tp<n>` (the TP ladder)
      3. Freqtrade's own stop order or its own non-force_exit tag
         (`stoploss_on_exchange`, `liquidation`, ...)
      4. a receiver submission (exit_requests row, or a TP row whose order id
         was never observed) whose submit→answer window contains the order.
         Freqtrade does not echo a market exit's order id, and Hyperliquid
         market orders are recorded as `limit`, so the window is the match.
         Submissions Freqtrade explicitly refused are not candidates; an
         accepted one outranks one whose outcome is unknown.
      5. otherwise a force_exit order is `manual`: every receiver-submitted
         exit is in 1, 2 or 4, so it was placed outside the receiver. Orders
         older than the ledger (`exit_ledger_since`) are `unattributed`.
    """
    short = bool(trade.get("is_short"))
    exit_side = "buy" if short else "sell"
    tp_by_order = {str(r["ft_order_id"]): r for r in target_rows
                   if r.get("ft_order_id")}
    req_by_order = {str(r["ft_order_id"]): r for r in requests
                    if r.get("ft_order_id")}
    slack = _EXIT_MATCH_SLACK_SEC * 1000
    # Submissions whose order the receiver never identified. One that did
    # record an id owns that order only (rules 1-2), never a neighbour.
    windows = []
    for req in requests:
        if req.get("ft_order_id"):
            continue
        start = _iso_to_ms(req.get("submitted_at"))
        if start is None:
            continue
        end = _iso_to_ms(req.get("answered_at"))
        status = req.get("ft_status")
        if _exit_request_refused(status):
            continue  # Freqtrade said no: it owns no order, never a neighbour's
        windows.append({
            "key": ("request", req["request_id"]), "reason": req["reason"],
            "request_id": req["request_id"],
            "start": start - slack,
            "end": (end if end is not None
                    else start + _EXIT_UNANSWERED_WINDOW_SEC * 1000) + slack,
            "accepted": isinstance(status, int) and 200 <= status < 300,
        })
    for row in target_rows:
        if row.get("ft_order_id"):
            continue
        start = _iso_to_ms(row.get("submitted_at"))
        if start is None:
            continue
        windows.append({
            "key": ("target", row.get("target_id")),
            "reason": _tp_label(row, signal_targets), "request_id": None,
            "start": start - slack,
            "end": start + (_EXIT_UNANSWERED_WINDOW_SEC * 1000) + slack,
            "accepted": True,
        })
    claimed: set = set()
    since_ms = _iso_to_ms(ledger_since)
    orders = [o for o in (trade.get("orders") or [])
              if isinstance(o, dict)
              and o.get("ft_order_side") in (exit_side, "stoploss")]
    orders.sort(key=lambda o: float(o.get("order_timestamp") or 0))
    out = []
    for o in orders:
        oid = str(o.get("order_id") or "")
        tag = o.get("ft_order_tag")
        ts = o.get("order_timestamp")
        reason, source, request_id = None, None, None
        if oid and oid in req_by_order:
            req = req_by_order[oid]
            reason, source, request_id = req["reason"], "receiver_request", req["request_id"]
        elif oid and oid in tp_by_order:
            reason, source = _tp_label(tp_by_order[oid], signal_targets), "receiver_tp_ladder"
        elif o.get("ft_order_side") == "stoploss":
            reason, source = "stoploss_on_exchange", "freqtrade"
        elif tag and tag != "force_exit":
            reason, source = str(tag), "freqtrade"
        else:
            candidates = [] if ts is None else [
                w for w in windows
                if w["key"] not in claimed and w["start"] <= float(ts) <= w["end"]
            ]
            accepted = [w for w in candidates if w["accepted"]]
            pick = accepted if accepted else candidates
            if len(pick) == 1:
                claimed.add(pick[0]["key"])
                reason, request_id = pick[0]["reason"], pick[0]["request_id"]
                source = ("receiver_request" if pick[0]["key"][0] == "request"
                          else "receiver_tp_ladder")
            elif len(pick) > 1:
                reason, source = "ambiguous", "receiver"
            elif since_ms is not None and ts is not None and float(ts) >= since_ms:
                reason, source = "manual", "outside_receiver"
            else:
                reason, source = "unattributed", "before_exit_ledger"
        out.append({
            "order_id": o.get("order_id"),
            "ft_order_side": o.get("ft_order_side"),
            "order_type": o.get("order_type"),
            "status": o.get("status"),
            "filled": o.get("filled"),
            "price": o.get("safe_price") or o.get("price"),
            "order_date": o.get("order_date"),
            "ft_order_tag": tag,
            "reason": reason,
            "source": source,
            "request_id": request_id,
        })
    return out


def _posted_sl_breached(direction: str, mark: float, sl_abs: float) -> bool:
    """True once mark price has reached/passed the signal's posted SL.
    LONG stops when mark <= SL; SHORT stops when mark >= SL."""
    if direction == "long":
        return mark <= sl_abs
    return mark >= sl_abs


async def _check_posted_sl(cfg: Config, conn: sqlite3.Connection, ft_session=None) -> None:
    """KILLERS_POSTED_SL mode (off by default): force-exit any open position
    whose mark price has breached the signal's posted SL, mirroring the
    channel-close path (full force_exit + cancel the resting TP ladder + mark
    closed with reason 'posted_sl').

    Fail-OPEN: a missing mark or a failed force_exit leaves the position open —
    we never realise an exit we can't price or execute. Idempotent: only acts on
    state='open' rows, and the force_exit + state='closed' update removes the row
    from the next tick's selection.
    """
    if not cfg.posted_sl:
        return
    rows = conn.execute(
        "SELECT pos_id, symbol, direction, ft_trade_id, sl_abs FROM positions "
        "WHERE state = 'open' AND ft_trade_id IS NOT NULL AND sl_abs IS NOT NULL"
    ).fetchall()
    for pos in rows:
        sl = pos["sl_abs"]
        if not isinstance(sl, (int, float)) or sl <= 0:
            continue
        mark = await get_execution_mark_price(pos["symbol"])  # own public session
        if mark is None:
            continue  # fail-open: never force a false exit on missing data
        if not _posted_sl_breached(pos["direction"], mark, sl):
            continue
        # Compare-and-swap: a channel close / reconcile may have closed this
        # trade during the awaited mark fetch. Re-read state immediately before
        # exiting so we don't double-exit or clobber the channel's close_reason.
        still = conn.execute(
            "SELECT state FROM positions WHERE pos_id=?", (pos["pos_id"],)
        ).fetchone()
        if not still or still["state"] != "open":
            continue
        request_id = _record_exit_request(conn, dict(pos), "posted_sl", None, "market")
        resp = await ft_force_exit(cfg, pos["ft_trade_id"], pct=100, session=ft_session)
        _finish_exit_request(conn, request_id, resp)
        if not (200 <= resp.get("status", 0) < 300):
            logger.error("[POSTED-SL] force_exit FAILED pos_id=%d ft_trade_id=%s status=%s — left open",
                         pos["pos_id"], pos["ft_trade_id"], resp.get("status"))
            continue
        now = datetime.now(timezone.utc).isoformat()
        # Atomic local state transition (autocommit conn → explicit txn). If it
        # throws after the FT exit, position reconcile recovers the row.
        try:
            conn.execute("BEGIN")
            conn.execute(
                "UPDATE positions SET state='closed', pct_open=0, close_date=?, "
                "close_reason='posted_sl', last_event_at=? WHERE pos_id=? AND state='open'",
                (now, now, pos["pos_id"]),
            )
            conn.execute(
                "UPDATE target_orders SET state='cancelled', "
                "notes=COALESCE(notes,'') || ' | posted-sl-exit', last_check_at=? "
                "WHERE pos_id=? AND state IN ('pending','active','retry','unknown','placing','blocked','rejected')",
                (now, pos["pos_id"]),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            logger.exception("[POSTED-SL] local update failed pos_id=%d after FT exit — "
                             "reconcile will recover", pos["pos_id"])
            continue
        logger.warning("[POSTED-SL] pos_id=%d %s %s mark=%.6g breached SL=%.6g — force-exited",
                       pos["pos_id"], pos["symbol"], pos["direction"].upper(), mark, sl)
        try:
            await _notify_telegram(
                cfg, f"⛔ KillersScalp posted-SL hit: {pos['symbol']} "
                     f"{pos['direction']} mark {mark:g} vs SL {sl:g} → exited")
        except Exception:
            pass


async def target_orders_reconcile_loop(cfg: Config, conn: sqlite3.Connection,
                                       ft_session=None) -> None:
    """Background loop that ticks _reconcile_target_orders every
    cfg.target_reconcile_sec. Separate from the position-level reconcile
    so cadences can differ."""
    import asyncio
    while True:
        try:
            await _reconcile_target_orders(cfg, conn, session=ft_session)
            await _check_posted_sl(cfg, conn, ft_session=ft_session)
        except Exception as e:
            logger.warning("target_orders reconcile error: %s", e)
        await asyncio.sleep(cfg.target_reconcile_sec)


# A 'requested' position with no Freqtrade trade on its (pair, side) after
# this long is an orphan from a /forceenter transport failure (#82) and is
# expired to 'failed' by the reconcile loop. Far above the 10s forceenter
# timeout so an in-flight request is never expired.
REQUESTED_ORPHAN_TTL_SEC = 600  # 10 min


async def _reconcile_loop_once(cfg: Config, conn: sqlite3.Connection,
                               session=None) -> str:
    """One position-level reconcile tick. Returns 'skipped' when FT was
    unreachable (a partial view must never drive missed-close detection),
    else 'ok'. Extracted from `reconcile_loop` so the guard is testable
    against real code rather than a reimplemented stub (incident
    2026-05-28 19:58 UTC: a None response false-closed every position).
    """
    ft_open = await ft_open_trades(cfg, session=session)
    if ft_open is None:
        # Transport failure — skip the WHOLE reconcile tick. False
        # "missing trade" detection would mark every open position closed.
        logger.warning("[RECONCILE] FT unreachable; skipping tick")
        return "skipped"

    ft_by_pair: dict[tuple, dict] = {}
    for t in ft_open:
        key = (t.get("pair"), bool(t.get("is_short")))
        ft_by_pair[key] = t

    # (1) link orphans
    orphans = conn.execute(
        "SELECT * FROM positions WHERE state = 'requested' AND ft_trade_id IS NULL "
        "ORDER BY open_date DESC LIMIT 50"
    ).fetchall()
    for pos in orphans:
        key = (pos["pair"], pos["direction"] == "short")
        ft = ft_by_pair.get(key)
        if ft and ft.get("trade_id"):
            conn.execute(
                "UPDATE positions SET state = 'open', ft_trade_id = ?, last_event_at = ? "
                "WHERE pos_id = ?",
                (ft["trade_id"], datetime.now(timezone.utc).isoformat(), pos["pos_id"]),
            )
            logger.info("[RECONCILE] orphan pos_id=%d linked to ft_trade_id=%d",
                        pos["pos_id"], ft["trade_id"])

    # (1b) expire orphans that never reached Freqtrade (#82). A transport
    # exception on /forceenter leaves the row 'requested' forever, where it
    # counts in the active-position gate. Only reached with a genuine FT
    # response (the `is None` guard above), and only for rows still
    # unlinked after step (1) with no FT trade on their (pair, side). FT
    # lists a trade in /status as soon as the entry order is placed (even
    # unfilled), so an accepted-but-unacknowledged forceenter is linked,
    # not expired. Age is measured from the receiver's insert time
    # (last_event_at), not the channel msg date.
    now_dt = datetime.now(timezone.utc)
    for pos in conn.execute(
        "SELECT pos_id, pair, direction, open_date, last_event_at FROM positions "
        "WHERE state = 'requested' AND ft_trade_id IS NULL"
    ).fetchall():
        if (pos["pair"], pos["direction"] == "short") in ft_by_pair:
            continue
        try:
            born = datetime.fromisoformat(pos["last_event_at"] or pos["open_date"])
        except (TypeError, ValueError):
            continue  # unknown age: never expire
        if born.tzinfo is None:
            born = born.replace(tzinfo=timezone.utc)
        age = (now_dt - born).total_seconds()
        if age < REQUESTED_ORPHAN_TTL_SEC:
            continue
        now_iso = now_dt.isoformat()
        conn.execute(
            "UPDATE positions SET state = 'failed', "
            "close_reason = 'requested_expired_no_ft_trade', close_date = ?, "
            "last_event_at = ? WHERE pos_id = ? AND state = 'requested' "
            "AND ft_trade_id IS NULL",
            (now_iso, now_iso, pos["pos_id"]),
        )
        logger.warning("[RECONCILE] orphan pos_id=%d %s %s requested %.0fs ago with "
                       "no FT trade; marked failed (requested_expired_no_ft_trade)",
                       pos["pos_id"], pos["pair"], pos["direction"], age)

    # (2) detect closes we missed. Only safe when ft_open is a genuine
    # response (handled above by the `is None` guard).
    our_open_ids = {row["ft_trade_id"] for row in conn.execute(
        "SELECT ft_trade_id FROM positions WHERE state = 'open' AND ft_trade_id IS NOT NULL"
    )}
    ft_open_ids = {t["trade_id"] for t in ft_open}
    missed = our_open_ids - ft_open_ids
    for tid in missed:
        conn.execute(
            "UPDATE positions SET state = 'closed', close_reason = 'reconciled_missing', "
            "close_date = ?, last_event_at = ? WHERE ft_trade_id = ? AND state = 'open'",
            (datetime.now(timezone.utc).isoformat(),
             datetime.now(timezone.utc).isoformat(), tid),
        )
        logger.info("[RECONCILE] ft_trade_id=%d no longer open in freqtrade; marked closed",
                    tid)

    # (3) arm the TP ladder for limit-in-zone entries that filled AFTER open.
    # A resting limit returns trade_id immediately with amount=0, so the
    # open-path Phase-2 arming (which needs the filled base amount) is
    # skipped. Once the entry fills we arm here — the posted-TP half of
    # "fill like the signaler" for breach-fills. Gate exactly like the open
    # path: active_tp_limits on, targets persisted, and NO target_orders
    # rows yet. Never re-arm a cancelled/filled ladder (rows exist) — that
    # is left to the OPEN path / manual reconcile by design (see the cascade
    # cancel note in _reconcile_target_orders_inner).
    if cfg.active_tp_limits:
        ft_by_id = {t.get("trade_id"): t for t in ft_open}
        unarmed = conn.execute(
            "SELECT pos_id, ft_trade_id, targets_remaining FROM positions "
            "WHERE state = 'open' AND ft_trade_id IS NOT NULL "
            "AND targets_remaining IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM target_orders t "
            "                WHERE t.pos_id = positions.pos_id)"
        ).fetchall()
        for pos in unarmed:
            trade = ft_by_id.get(pos["ft_trade_id"])
            if trade is None:
                continue
            try:
                filled = float(trade.get("amount") or 0)
            except (TypeError, ValueError):
                filled = 0.0
            if filled <= 0:
                continue  # entry order still resting / unfilled
            try:
                targets = json.loads(pos["targets_remaining"]) or []
            except (TypeError, ValueError):
                targets = []
            if not targets:
                continue
            slice_amt = filled / len(targets)
            try:
                await _place_target_limits(
                    cfg, conn, pos["pos_id"], int(pos["ft_trade_id"]),
                    targets, slice_amt, session=session,
                )
                logger.info(
                    "[RECONCILE] armed delayed-fill TP ladder pos_id=%d "
                    "ft_trade_id=%s targets=%d filled=%.8g",
                    pos["pos_id"], pos["ft_trade_id"], len(targets), filled,
                )
            except Exception:
                logger.exception(
                    "[RECONCILE] delayed-fill TP arm failed pos_id=%d",
                    pos["pos_id"],
                )
    return "ok"


async def reconcile_loop(cfg: Config, conn: sqlite3.Connection,
                         ft_session=None) -> None:
    """Repair orphans: positions stuck in 'requested' with no ft_trade_id,
    and positions whose Freqtrade trade has closed without our seeing it.

    Two failure modes addressed:
      1. Receiver crashed between /forceenter and writing trade_id back.
         → Look up open trades on Freqtrade by pair+direction+open_date
         and back-fill ft_trade_id.
      2. Freqtrade closed a trade (e.g. liquidation, manual close) without
         our /forceexit. → Mark position closed locally.
    """
    import asyncio
    while True:
        try:
            await _reconcile_loop_once(cfg, conn, session=ft_session)
        except Exception as e:
            logger.warning("reconcile loop error: %s", e)
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    import asyncio
    cfg = Config()
    conn = init_db(cfg.db_path)
    app.state.cfg = cfg
    app.state.conn = conn
    # Persistent aiohttp sessions: reusing the underlying TCP connections
    # saves ~10-100ms per call on the hot path (FT + Binance + Telegram).
    # `ft_session` carries BasicAuth so every call to FT REST reuses it
    # without rebuilding the credential. `public_session` is for unauthed
    # endpoints (Binance public API, trade-webhook notify).
    ft_auth = aiohttp.BasicAuth(cfg.ft_user, cfg.ft_pass)
    app.state.ft_session = aiohttp.ClientSession(auth=ft_auth)
    app.state.public_session = aiohttp.ClientSession()
    # Track background notify tasks so we can drain on shutdown.
    app.state.notify_tasks = set()
    # Phase 2 cascade serialization: the background reconcile loop
    # AND the manual `POST /target_orders/reconcile` endpoint both call
    # _reconcile_target_orders / _adopt_or_post_next_tp. Without a lock,
    # two concurrent ticks can both select the same 'pending' row, both
    # POST /forceexit, and FT will cancel the first → re-creating the
    # 2026-05-28 19:21 incident pattern (per codex 019e7030 review).
    app.state.phase2_lock = asyncio.Lock()
    # Serialize OPEN admission through max-open, tentative insert, and the
    # force-enter response. Without this lock, concurrent Telegram events can
    # both observe capacity and exceed the configured portfolio cap.
    app.state.entry_lock = asyncio.Lock()
    logger.info(
        "receiver up ft=%s db=%s risk=$%.2f margin=$%.0f..$%.0f lev<=%.1fx max_open=%d "
        "max_slippage=%.1f%% limit_in_zone=%s active_tp=%s posted_sl=%s reconcile_sec=%d",
        cfg.ft_base, cfg.db_path, cfg.risk_usd, cfg.min_margin_usd,
        cfg.max_margin_usd, cfg.max_leverage, cfg.max_open,
        cfg.max_entry_slippage_pct, cfg.entry_limit_in_zone, cfg.active_tp_limits,
        cfg.posted_sl, cfg.target_reconcile_sec,
    )
    recon = asyncio.create_task(
        reconcile_loop(cfg, conn, ft_session=app.state.ft_session)
    )
    target_recon = None
    if cfg.active_tp_limits or cfg.posted_sl:
        # The loop drives both the TP-ladder reconcile AND the posted-SL check,
        # so start it if EITHER is enabled (posted-SL must work even with active
        # TP limits off).
        target_recon = asyncio.create_task(
            target_orders_reconcile_loop(cfg, conn,
                                          ft_session=app.state.ft_session)
        )
    try:
        yield
    finally:
        recon.cancel()
        if target_recon is not None:
            target_recon.cancel()
        # Drain in-flight notify tasks with a short timeout so we don't
        # leak Telegram POSTs on container restart.
        if app.state.notify_tasks:
            try:
                await asyncio.wait(app.state.notify_tasks, timeout=3)
            except Exception:
                pass
        await app.state.ft_session.close()
        await app.state.public_session.close()


# Only the liveness probe is reachable without a token. It returns no state,
# and Docker's healthcheck plus the dashboard's reachability probe both need
# it. Everything else — including read-only routes — leaks position and P&L
# data to whatever else shares dokploy-network, so it is authenticated too.
_PUBLIC_PATHS = frozenset({"/healthz"})


async def _require_ingress_token(request: Request) -> None:
    """Authenticate every request except the liveness probe.

    Registered as an app-level dependency rather than per-route on purpose:
    the failure mode being defended against is a future endpoint that nobody
    remembers to annotate. Default-deny means a new route is protected the
    moment it exists.
    """
    if request.url.path in _PUBLIC_PATHS:
        return
    cfg: Optional[Config] = getattr(request.app.state, "cfg", None)
    expected = getattr(cfg, "ingress_token", "") if cfg is not None else ""
    if not expected:
        # Lifespan has not run, or something replaced cfg without a token.
        # Refuse rather than fall open.
        raise HTTPException(status_code=503, detail="receiver not ready")
    scheme, _, presented = request.headers.get("authorization", "").partition(" ")
    # compare_digest on bytes: str inputs raise TypeError on non-ASCII, which
    # a hostile caller controls. Encoding first keeps the comparison total.
    if scheme.lower() != "bearer" or not secrets.compare_digest(
        presented.strip().encode("utf-8", "ignore"), expected.encode("utf-8")
    ):
        logger.warning(
            "Rejected unauthenticated %s %s from %s",
            request.method, request.url.path,
            request.client.host if request.client else "?",
        )
        raise HTTPException(
            status_code=401, detail="invalid or missing ingress token"
        )


# docs_url/redoc_url/openapi_url are OFF because app-level dependencies do not
# apply to FastAPI's auto-generated documentation routes — they answered 200
# without a token and published the whole route list and payload schemas to
# anything sharing dokploy-network. Nothing human consumes them here.
app = FastAPI(
    lifespan=lifespan,
    dependencies=[Depends(_require_ingress_token)],
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


from .tp_migration import install_routes as install_tp_migration_routes
install_tp_migration_routes(app, ft_get_trade, ft_cancel_open_order, _adopt_or_post_next_tp)


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/positions")
async def list_positions():
    conn: sqlite3.Connection = app.state.conn
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM positions ORDER BY pos_id DESC LIMIT 100"
    )]
    return {"count": len(rows), "positions": rows}


@app.get("/position/by_ft_id/{ft_trade_id}")
async def position_by_ft_id(ft_trade_id: int):
    """Expose the receiver's authoritative SL to Freqtrade custom_stoploss."""
    conn: sqlite3.Connection = app.state.conn
    row = conn.execute(
        "SELECT pos_id, symbol, direction, state, sl_abs, ft_trade_id "
        "FROM positions WHERE ft_trade_id=? AND state IN ('open','requested') "
        "ORDER BY pos_id DESC LIMIT 1",
        (ft_trade_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="position not found")
    return {
        "position_id": row["pos_id"],
        "symbol": row["symbol"],
        "direction": row["direction"],
        "state": row["state"],
        "current_sl": row["sl_abs"],
        "ft_trade_id": row["ft_trade_id"],
    }


@app.get("/exits/{ft_trade_id}")
async def exit_attribution(ft_trade_id: int):
    """#126: why each exit order on a Freqtrade trade exists.

    Freqtrade records every REST exit as exit_reason=force_exit. This joins
    its order list with the receiver's ledgers (target_orders, exit_requests)
    — see attribute_exit_orders for the evidence order. Read-only.
    """
    cfg: Config = app.state.cfg
    conn: sqlite3.Connection = app.state.conn
    trade = await ft_get_trade(cfg, ft_trade_id,
                               session=getattr(app.state, "ft_session", None))
    if trade is None:
        raise HTTPException(status_code=502, detail="executor trade unavailable")
    # ft_trade_id alone repeats across Freqtrade DB epochs; the pair does not
    # for the same id within one receiver DB.
    pos = conn.execute(
        "SELECT pos_id FROM positions WHERE ft_trade_id=? AND pair=? "
        "ORDER BY pos_id DESC LIMIT 1", (ft_trade_id, trade.get("pair")),
    ).fetchone()
    pos_id = pos["pos_id"] if pos else None
    target_rows, requests, signal_targets = [], [], []
    if pos_id is not None:
        target_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM target_orders WHERE pos_id=? ORDER BY target_id", (pos_id,))]
        requests = [dict(r) for r in conn.execute(
            "SELECT * FROM exit_requests WHERE pos_id=? ORDER BY request_id", (pos_id,))]
        opened = conn.execute(
            "SELECT payload FROM events WHERE pos_id=? AND kind='open' "
            "ORDER BY event_id LIMIT 1", (pos_id,)).fetchone()
        try:
            payload = json.loads(opened["payload"]) if opened else {}
            signal_targets = (payload or {}).get("signal_targets") or []
        except (TypeError, ValueError):
            signal_targets = []
    since = conn.execute(
        "SELECT value FROM receiver_meta WHERE key='exit_ledger_since'").fetchone()
    ledger_since = since["value"] if since else None
    return {
        "ft_trade_id": ft_trade_id,
        "pair": trade.get("pair"),
        "pos_id": pos_id,
        "is_open": trade.get("is_open"),
        "ft_exit_reason": trade.get("exit_reason"),
        "exit_ledger_since": ledger_since,
        "exits": attribute_exit_orders(trade, target_rows, requests,
                                       signal_targets, ledger_since),
    }


@app.get("/target_orders")
async def list_target_orders(pos_id: Optional[int] = None,
                              state: Optional[str] = None,
                              limit: int = 100):
    """Inspect phase-2 target_orders state. Useful for verifying limit
    placements + reconciler progression. Filter by pos_id and/or state."""
    conn: sqlite3.Connection = app.state.conn
    sql = "SELECT * FROM target_orders WHERE 1=1"
    params: list = []
    if pos_id is not None:
        sql += " AND pos_id = ?"
        params.append(pos_id)
    if state is not None:
        sql += " AND state = ?"
        params.append(state)
    sql += " ORDER BY target_id DESC LIMIT ?"
    params.append(limit)
    rows = [dict(r) for r in conn.execute(sql, params)]
    return {"count": len(rows), "target_orders": rows}


@app.get("/ingress")
async def list_ingress(limit: int = 50, kind: Optional[str] = None,
                        action: Optional[str] = None):
    """Audit trail of recent /event arrivals. Shows whatever the handler
    decided + the raw classification. Use this when investigating a
    "where did that signal go?" — even crashes leave a row."""
    conn: sqlite3.Connection = app.state.conn
    sql = ("SELECT ingress_id, msg_id, received_at, msg_date, kind, symbol, signal_id, "
           "final_action, final_status, completed_at, executor_status, executor_error "
           "FROM ingress_events WHERE 1=1")
    params: list = []
    if kind is not None:
        sql += " AND kind=?"; params.append(kind)
    if action is not None:
        sql += " AND final_action=?"; params.append(action)
    sql += " ORDER BY ingress_id DESC LIMIT ?"
    params.append(limit)
    rows = [dict(r) for r in conn.execute(sql, params)]
    return {"count": len(rows), "ingress": rows}


@app.post("/target_orders/reconcile")
async def force_reconcile_target_orders():
    """Manually tick the target_orders reconciler. Returns the summary."""
    cfg: Config = app.state.cfg
    conn: sqlite3.Connection = app.state.conn
    session = getattr(app.state, "ft_session", None)
    summary = await _reconcile_target_orders(cfg, conn, session=session)
    return summary


# Pending events older than this are surfaced as "stuck" — the receiver
# successfully claimed the (pos_id, msg_id, kind) but never patched the
# response, almost certainly because it crashed between the claim insert
# and the UPDATE that records the FT result. Operator action required:
# inspect, decide whether FT actually applied the partial, then manually
# patch via /events/pending/{event_id}/resolve.
PENDING_STUCK_AFTER_SEC = 300  # 5 min


def _pending_events_count(conn: sqlite3.Connection,
                          older_than_sec: int = PENDING_STUCK_AFTER_SEC) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=older_than_sec)).isoformat()
    row = conn.execute(
        "SELECT COUNT(*) FROM events "
        "WHERE json_extract("
        "  CASE WHEN json_valid(response) THEN response ELSE '{}' END, "
        "  '$.status') = 'pending' "
        "AND event_at < ?",
        (cutoff,),
    ).fetchone()
    return row[0] if row else 0


@app.get("/system")
async def system_state():
    """Operator dashboard summary. `pending_events_count` non-zero means
    one or more partial-closes crashed mid-flight; check /events/pending."""
    conn: sqlite3.Connection = app.state.conn
    cfg: Config = app.state.cfg
    open_count = conn.execute(
        "SELECT COUNT(*) FROM positions WHERE state IN ('open', 'requested')"
    ).fetchone()[0]
    pending = _pending_events_count(conn)
    # Oldest pending age, if any
    cutoff = (datetime.now(timezone.utc)
              - timedelta(seconds=PENDING_STUCK_AFTER_SEC)).isoformat()
    oldest_row = conn.execute(
        "SELECT MIN(event_at) FROM events "
        "WHERE json_extract("
        "  CASE WHEN json_valid(response) THEN response ELSE '{}' END, "
        "  '$.status') = 'pending' "
        "AND event_at < ?",
        (cutoff,),
    ).fetchone()
    oldest_age_sec = None
    if oldest_row and oldest_row[0]:
        try:
            opened = datetime.fromisoformat(oldest_row[0].replace("Z", "+00:00"))
            oldest_age_sec = (datetime.now(timezone.utc) - opened).total_seconds()
        except Exception:
            pass
    return {
        "instance": cfg.bot_label,
        "active_positions_count": open_count,
        "pending_events_count": pending,
        "oldest_pending_age_sec": oldest_age_sec,
        "ts": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/events/pending")
async def list_pending_events(older_than_sec: int = PENDING_STUCK_AFTER_SEC):
    """Events that claimed a (pos_id, msg_id, kind) slot but never recorded
    a real FT response. Crash-mid-partial signature."""
    conn: sqlite3.Connection = app.state.conn
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=older_than_sec)).isoformat()
    rows = conn.execute(
        "SELECT event_id, pos_id, msg_id, kind, event_at, payload "
        "FROM events "
        "WHERE json_extract("
        "  CASE WHEN json_valid(response) THEN response ELSE '{}' END, "
        "  '$.status') = 'pending' "
        "AND event_at < ? "
        "ORDER BY event_at ASC LIMIT 100",
        (cutoff,),
    ).fetchall()
    out = []
    now = datetime.now(timezone.utc)
    for r in rows:
        try:
            evt = datetime.fromisoformat(r["event_at"].replace("Z", "+00:00"))
            age_sec = (now - evt).total_seconds()
        except Exception:
            age_sec = None
        out.append({
            "event_id": r["event_id"],
            "pos_id": r["pos_id"],
            "msg_id": r["msg_id"],
            "kind": r["kind"],
            "event_at": r["event_at"],
            "age_sec": age_sec,
            "payload": json.loads(r["payload"]) if r["payload"] else {},
        })
    return out


@app.post("/events/pending/{event_id}/resolve")
async def resolve_pending_event(event_id: int,
                                action: str = "drop",
                                ft_status: int = 200):
    """Operator action on a stuck-pending event.

    action='drop'   — declare the partial as having been applied successfully
                      (or accept the divergence). Updates the event row's
                      response to reflect operator intent; if action='drop'
                      and ft_status is 2xx, also reduces pct_open per the
                      original close intent (close_pp_of_original).
    action='cancel' — declare the partial as NOT applied. Event row marked
                      cancelled, pct_open untouched, position state untouched.

    Operator MUST inspect Freqtrade state before calling. This is a manual
    audit trail patch, not an auto-heal. Wrapped in BEGIN IMMEDIATE so the
    pending-check, position mutation, and event UPDATE are atomic — no
    chance of partial application on crash or concurrent retry.
    """
    if action not in ("drop", "cancel"):
        raise HTTPException(status_code=400, detail="action must be 'drop' or 'cancel'")
    conn: sqlite3.Connection = app.state.conn
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM events WHERE event_id = ?", (event_id,),
        ).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            raise HTTPException(status_code=404, detail="event not found")
        try:
            payload = json.loads(row["payload"])
            response = json.loads(row["response"])
        except Exception as e:
            conn.execute("ROLLBACK")
            raise HTTPException(status_code=500, detail=f"event row malformed: {e}")
        if response.get("status") != "pending":
            conn.execute("ROLLBACK")
            raise HTTPException(
                status_code=409,
                detail=f"event response is {response!r}, not pending — refusing to resolve",
            )

        if action == "cancel":
            conn.execute(
                "UPDATE events SET response = ? WHERE event_id = ?",
                (json.dumps({"status": "cancelled", "by": "operator"}), event_id),
            )
            conn.execute("COMMIT")
            logger.warning("[OPERATOR] event_id=%d cancelled (not applied)", event_id)
            return {"status": "cancelled", "event_id": event_id}

        # drop path
        ok = 200 <= ft_status < 300
        if ok:
            pos = conn.execute(
                "SELECT pct_open, state FROM positions WHERE pos_id = ?",
                (row["pos_id"],),
            ).fetchone()
            if not pos:
                conn.execute("ROLLBACK")
                raise HTTPException(status_code=404, detail="position vanished")
            close_pp_raw = payload.get("close_pp_of_original")
            try:
                close_pp = float(close_pp_raw)
            except (TypeError, ValueError):
                close_pp = -1.0
            pct_open_before = float(pos["pct_open"])
            if not (0 < close_pp <= pct_open_before):
                conn.execute("ROLLBACK")
                raise HTTPException(
                    status_code=422,
                    detail=(f"invalid close_pp_of_original={close_pp_raw!r} "
                            f"vs pct_open={pct_open_before}; expected 0 < close_pp <= pct_open"),
                )
            new_pct_open = max(0.0, round(pct_open_before - close_pp, 4))
            new_state = "closed" if new_pct_open <= FULL_CLOSE_RESIDUAL_PCT else pos["state"]
            if new_state == "closed":
                conn.execute(
                    "UPDATE positions SET state = 'closed', pct_open = 0, "
                    "close_msg_id = ?, close_date = ?, close_reason = ?, "
                    "last_event_at = ? WHERE pos_id = ?",
                    (row["msg_id"], row["event_at"], row["kind"],
                     datetime.now(timezone.utc).isoformat(), row["pos_id"]),
                )
            else:
                conn.execute(
                    "UPDATE positions SET pct_open = ?, last_event_at = ? "
                    "WHERE pos_id = ?",
                    (new_pct_open, datetime.now(timezone.utc).isoformat(),
                     row["pos_id"]),
                )
            conn.execute(
                "UPDATE events SET response = ? WHERE event_id = ?",
                (json.dumps({"status": ft_status, "by": "operator-drop",
                             "synthetic": True}), event_id),
            )
            conn.execute("COMMIT")
            logger.warning(
                "[OPERATOR] event_id=%d dropped as applied: pos_id=%d "
                "pct_open %.1f → %.1f state=%s",
                event_id, row["pos_id"], pct_open_before, new_pct_open, new_state,
            )
            return {"status": "applied", "event_id": event_id,
                    "pos_id": row["pos_id"], "new_pct_open": new_pct_open,
                    "new_state": new_state}

        # drop with non-2xx ft_status: audit-only, no state change
        conn.execute(
            "UPDATE events SET response = ? WHERE event_id = ?",
            (json.dumps({"status": ft_status, "by": "operator-drop",
                         "synthetic": True}), event_id),
        )
        conn.execute("COMMIT")
        logger.warning(
            "[OPERATOR] event_id=%d marked as non-2xx (status=%d), pct_open unchanged",
            event_id, ft_status,
        )
        return {"status": "marked_failed", "event_id": event_id}
    except HTTPException:
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


# In-memory dedup of msg_ids already alerted on, so observer redeliveries of the
# same message do not re-spam Telegram. Guard-skips never create a position row, so
# the DB open-dedup misses them; this covers them. Bounded; cleared on restart.
_notified_msg_ids: dict = {}
_NOTIFIED_CAP = 5000


def _notify_headers(cfg: Config) -> Optional[dict]:
    """X-Notify-Token for trade-webhook's /test/notify, only when configured."""
    token = getattr(cfg, "notify_token", "")
    return {"X-Notify-Token": token} if token else None


def _warn_notify_rejected(status: int) -> None:
    # A 401 means trade-webhook enforces a token this receiver lacks or has
    # wrong; surface it instead of silently losing every alert. No token logged.
    if status == 401:
        logger.warning(
            "telegram notify rejected (401): TRADE_WEBHOOK_NOTIFY_TOKEN missing "
            "or different from trade-webhook's"
        )


async def _notify_telegram(cfg: Config, text: str, session=None) -> None:
    """Best-effort POST to trade-webhook /test/notify → @elder_brain_bot.
    Silent on failure; observability shouldn't block the signal pipeline.

    Uses `async with` even for the persistent-session path so the response
    is released back to the connection pool. Without this, the connector
    slot stays held until GC and accumulates across alerts — would
    eventually starve the shared `public_session` of free connections.
    """
    if not cfg.notify_url:
        return
    timeout = aiohttp.ClientTimeout(total=5)
    payload = {"text": text}
    headers = _notify_headers(cfg)
    try:
        if session is not None:
            async with session.post(cfg.notify_url, json=payload,
                                    headers=headers, timeout=timeout) as r:
                # Read body to release connection cleanly. Don't care about content.
                await r.read()
                _warn_notify_rejected(r.status)
            return
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.post(cfg.notify_url, json=payload, headers=headers) as r:
                await r.read()
                _warn_notify_rejected(r.status)
    except Exception as e:
        logger.warning("telegram notify failed: %s", e)


def _format_event_summary(cfg: Config, payload: EventPayload, result: dict) -> Optional[str]:
    """Compose a single-line Telegram-friendly summary, or None to skip.

    Keep it tight — feed reader will see this in @elder_brain_bot.
    """
    cls    = payload.classification
    kind   = cls.get("kind", "?")
    sym    = cls.get("symbol") or "?"
    direc  = (cls.get("direction") or "").upper()
    sig    = cls.get("signal_id") or "?"
    action = result.get("action", "?")
    reason = result.get("reason", "")

    # Chat is 60% of the corpus — filter to keep Telegram readable.
    if kind == "chat" or action == "ignored":
        return None
    head = f"[{cfg.bot_label}]"
    # #64: an edit that changed the kind of a message that already acted is
    # NOT executed — surface it, the operator may need to act by hand.
    if action == "deduped" and result.get("prior_kind"):
        prior_pos = result.get("prior_pos_id")
        if prior_pos is not None and prior_pos != result.get("pos_id"):
            # #96: the message already acted on a DIFFERENT position.
            return (f"⚠ {head} SECOND ACTION REFUSED · #{sig} {kind} {sym}  · "
                    f"pos={result.get('pos_id', '?')} untouched · msg already "
                    f"acted as {result['prior_kind']} on pos={prior_pos}")
        return (f"⚠ {head} EDIT IGNORED · #{sig} {kind} {sym}  · "
                f"pos={result.get('pos_id', '?')} · msg already acted as "
                f"{result['prior_kind']}")
    # Duplicate observer redelivery: already alerted on the first pass.
    if action == "deduped":
        return None

    if action in ("force_enter", "entry_rejected"):
        pos = result.get("pos_id", "?")
        ft  = (result.get("ft") or {}).get("status", "?")
        # A non-2xx Freqtrade response means NO position was opened (e.g. the
        # strategy's custom_stake_amount risk backstop rejected the stake).
        # Announcing "OPEN" here misreads as a filled position — 2026-08-25
        # UNI #2213 alert incident.
        ft_ok = isinstance(ft, int) and 200 <= ft < 300
        if not ft_ok:
            return (f"❌ {head} ENTRY FAILED · #{sig} {sym} {direc}  · "
                    f"pos={pos} ft_status={ft} — no position opened")
        remaining = result.get("remaining_targets") or []
        sig_targets = result.get("signal_targets") or []
        tgt_tail = ""
        if sig_targets:
            crossed = len(sig_targets) - len(remaining)
            if crossed > 0 and remaining:
                tgt_tail = f" · {crossed}/{len(sig_targets)} TPs crossed, next={remaining[0]:g}"
            elif remaining:
                tgt_tail = f" · {len(remaining)} TPs ahead, next={remaining[0]:g}"
        return f"📈 {head} OPEN  · #{sig} {sym} {direc}  · pos={pos} ft_status={ft}{tgt_tail}"
    if action == "skipped" and reason == "all_targets_crossed":
        mark = result.get("mark", "?")
        return f"🚫 {head} SKIPPED · #{sig} {sym} {direc}  · all TPs already crossed (mark={mark})"
    if action == "skipped" and reason == "entry_slippage_exceeded":
        slip = result.get("slippage_pct", "?")
        cap = result.get("max_slippage_pct", "?")
        mark = result.get("mark", "?")
        entry_lo = result.get("entry_lo", "?")
        entry_hi = result.get("entry_hi", "?")
        return (f"🚫 {head} SKIPPED · #{sig} {sym} {direc}  · "
                f"slippage {slip}% > {cap}% (entry {entry_lo}-{entry_hi}, mark {mark})")
    if action == "skipped" and reason == "below_venue_min_notional":
        return (f"🚫 {head} SKIPPED · #{sig} {sym} {direc}  · "
                f"risk-sized notional ${result.get('notional_usd', '?')} < venue min "
                f"${result.get('min_notional_usd', '?')} — $1-risk cap preserved")
    if action == "skipped" and reason == "entry_bounds_missing":
        cap = result.get("max_slippage_pct", "?")
        return (f"🚫 {head} SKIPPED · #{sig} {sym} {direc}  · "
                f"entry bounds missing, slippage cap {cap}% enabled — fail-closed")
    if action == "exit_rejected":
        pos = result.get("pos_id", "?")
        verb = "CLOSE_PARTIAL" if kind == "close_partial" else "CLOSE_FULL"
        ft_status, ft_error = _executor_outcome(result)
        tail = f" · {ft_error[:160]}" if ft_error else ""
        return (f"❌ {head} {verb} REJECTED · #{sig} {sym}  · pos={pos} "
                f"ft_status={ft_status}{tail} — position unchanged")
    if action == "force_exit":
        pos = result.get("pos_id", "?")
        ft  = (result.get("ft") or {}).get("status", "?")
        verb = "CLOSE_PARTIAL" if kind == "close_partial" else "CLOSE_FULL"
        # Surface partial-close arithmetic in ORIGINAL percentage points:
        # how much of original we closed, what's still open after.
        pct_closed = result.get("pct_closed_of_original")
        pct_after = result.get("pct_open_after")
        tail = ""
        if pct_closed is not None and pct_after is not None:
            tail = f" · closed {pct_closed:.0f}pp of original → {pct_after:.0f}% still open"
        # Anything outside 2xx (including synthetic status=0 from FT lookup
        # failure inside ft_force_exit) is a failure.
        ft_ok = isinstance(ft, int) and 200 <= ft < 300
        emoji = "📉" if ft_ok else "❌"
        return f"{emoji} {head} {verb} · #{sig} {sym}  · pos={pos} ft_status={ft}{tail}"
    if action == "skipped":
        return f"⏭ {head} OBSERVED · #{sig} {kind} {sym} {direc}  · skipped: {reason}"
    if action == "logged":
        return f"📝 {head} OBSERVED · #{sig} {kind} {sym} {direc}  · {reason}"
    return f"🔔 {head} {kind} {sym} · action={action} reason={reason}"


@app.post("/event")
async def handle_event(payload: EventPayload):
    cfg: Config = app.state.cfg
    conn: sqlite3.Connection = app.state.conn

    # INGRESS AUDIT: insert row FIRST, before any processing. Even if the
    # handler crashes (500), we have a permanent trail of what arrived.
    # UNIQUE constraint on msg_id makes redeliveries idempotent. Codex
    # 2026-05-27 bug: msg 3471 hit a NameError and left zero audit because
    # the only event-recording code path ran AFTER processing decisions.
    ingress_id = _ingress_log_start(conn, payload)
    # Per-delivery audit (#64): pairs THIS delivery's input with its outcome.
    revision_id = _ingress_revision_start(conn, payload)

    try:
        if payload.classification.get("kind") == "open":
            async with app.state.entry_lock:
                result = await _process_event(payload)
        else:
            result = await _process_event(payload)
    except Exception as e:
        # Catch-all: log + persist + return structured 500. Without this,
        # FastAPI bubbles the exception to its generic handler which says
        # "Internal Server Error" with zero msg_id context — exactly how
        # msg 3471 got lost silently.
        msg_id = payload.msg.get("id") if isinstance(payload.msg, dict) else None
        kind = payload.classification.get("kind") if isinstance(payload.classification, dict) else None
        logger.exception("[HANDLER CRASH] msg_id=%s kind=%s err=%s",
                         msg_id, kind, e)
        _ingress_log_finish(conn, ingress_id,
                             {"action": "error", "reason": str(e)}, 500)
        _ingress_revision_finish(conn, revision_id,
                                 {"action": "error", "reason": str(e)}, 500)
        raise HTTPException(status_code=500,
                            detail={"error": str(e), "msg_id": msg_id,
                                    "kind": kind})

    _ingress_log_finish(conn, ingress_id, result, 200)
    _ingress_revision_finish(conn, revision_id, result, 200)

    text = _format_event_summary(cfg, payload, result)
    _dedup_msg_id = payload.msg.get("id") if isinstance(payload.msg, dict) else None
    if _dedup_msg_id is not None and isinstance(result, dict) and result.get("prior_kind"):
        # An ignored edit (#64) is a new fact about an already-alerted msg:
        # key it separately so the first alert does not suppress it, while a
        # redelivery of the same edit still stays quiet.
        _dedup_msg_id = (_dedup_msg_id, "edit_ignored", result.get("kind"))
    if text and _dedup_msg_id is not None and _dedup_msg_id in _notified_msg_ids:
        # Observer redelivery of the same message — already alerted; suppress repeat.
        text = None
    if text:
        if _dedup_msg_id is not None:
            _notified_msg_ids[_dedup_msg_id] = None
            if len(_notified_msg_ids) > _NOTIFIED_CAP:
                _notified_msg_ids.pop(next(iter(_notified_msg_ids)))
        # TRUE fire-and-forget: spawn the notify as a background task so
        # the observer's POST gets a response immediately rather than
        # blocking on the trade-webhook round-trip. Task is registered
        # on app.state.notify_tasks so we can drain on shutdown.
        task = asyncio.create_task(
            _notify_telegram(cfg, text,
                             session=getattr(app.state, "public_session", None))
        )
        notify_tasks = getattr(app.state, "notify_tasks", None)
        if notify_tasks is not None:
            notify_tasks.add(task)
            task.add_done_callback(notify_tasks.discard)
    return result


def _ingress_log_start(conn: sqlite3.Connection,
                       payload: EventPayload) -> Optional[int]:
    """Persist arrival of an /event before any processing. Returns the
    ingress_id for the row, or None if the msg_id was already audited
    (idempotent redelivery)."""
    try:
        msg = payload.msg if isinstance(payload.msg, dict) else {}
        cls = payload.classification if isinstance(payload.classification, dict) else {}
        msg_id = msg.get("id")
        if msg_id is None:
            return None  # malformed payload, can't audit
        raw_payload = json.dumps({"msg": msg, "classification": cls}, default=str)
        cur = conn.execute(
            "INSERT OR IGNORE INTO ingress_events "
            "(msg_id, received_at, msg_date, kind, symbol, signal_id, raw_payload) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (msg_id,
             datetime.now(timezone.utc).isoformat(),
             str(msg.get("date")) if msg.get("date") is not None else None,
             cls.get("kind"),
             cls.get("symbol"),
             cls.get("signal_id"),
             raw_payload),
        )
        if cur.rowcount == 0:
            # Already audited (redelivery)
            row = conn.execute(
                "SELECT ingress_id FROM ingress_events WHERE msg_id=?", (msg_id,),
            ).fetchone()
            return row["ingress_id"] if row else None
        return cur.lastrowid
    except Exception as e:
        # Never let audit failure break the handler — log + continue.
        logger.exception("ingress_log_start failed: %s", e)
        return None


def _executor_outcome(result) -> tuple[Optional[int], Optional[str]]:
    """(status, error) of the Freqtrade call a delivery made, if any (#125).

    `final_status` is the HTTP status returned to the observer, which retries
    on 5xx, so it stays 200 for a handled Freqtrade rejection. The executor's
    own status and error are recorded beside it instead. When a delivery made
    several calls, the terminal one counts: the signal_update TP1 fallback's
    market close (`market_close_ft`) supersedes the failed limit in `ft`.
    """
    if not isinstance(result, dict):
        return None, None
    ft = result.get("market_close_ft")
    if not isinstance(ft, dict):
        ft = result.get("ft")
    if not isinstance(ft, dict):
        return None, None
    status = ft.get("status")
    if not isinstance(status, int) or isinstance(status, bool):
        return None, None
    if 200 <= status < 300:
        return status, None
    error = ft.get("body") or ft.get("error") or ""
    try:
        parsed = json.loads(error)
        if isinstance(parsed, dict):
            error = parsed.get("error") or parsed.get("detail") or error
    except (TypeError, ValueError):
        pass
    return status, str(error)[:500] or None


def _ingress_log_finish(conn: sqlite3.Connection, ingress_id: Optional[int],
                        result: dict, status: int) -> None:
    """Stamp the handler outcome onto the ingress row. The LATEST delivery's
    outcome wins here while raw_payload keeps the FIRST; ingress_revisions
    holds the correctly paired per-delivery record (#64)."""
    if ingress_id is None:
        return
    try:
        action = result.get("action") if isinstance(result, dict) else None
        executor_status, executor_error = _executor_outcome(result)
        conn.execute(
            "UPDATE ingress_events SET final_action=?, final_status=?, completed_at=?, "
            "executor_status=?, executor_error=? WHERE ingress_id=?",
            (action, status, datetime.now(timezone.utc).isoformat(),
             executor_status, executor_error, ingress_id),
        )
    except Exception as e:
        logger.warning("ingress_log_finish failed: %s", e)


def _ingress_revision_start(conn: sqlite3.Connection,
                            payload: EventPayload) -> Optional[int]:
    """Append one ingress_revisions row for this delivery (#64). Unlike
    ingress_events there is no dedupe: every delivery, edited or not, gets
    its own row. Audit failure never breaks the handler."""
    try:
        msg = payload.msg if isinstance(payload.msg, dict) else {}
        cls = payload.classification if isinstance(payload.classification, dict) else {}
        msg_id = msg.get("id")
        if msg_id is None:
            return None  # malformed payload, can't audit
        edit_date = msg.get("edit_date")
        cur = conn.execute(
            "INSERT INTO ingress_revisions "
            "(msg_id, received_at, msg_edit_date, kind, symbol, signal_id, raw_payload) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (msg_id,
             datetime.now(timezone.utc).isoformat(),
             str(edit_date) if edit_date is not None else None,
             cls.get("kind"),
             cls.get("symbol"),
             cls.get("signal_id"),
             json.dumps({"msg": msg, "classification": cls}, default=str)),
        )
        return cur.lastrowid
    except Exception as e:
        logger.exception("ingress_revision_start failed: %s", e)
        return None


def _ingress_revision_finish(conn: sqlite3.Connection, revision_id: Optional[int],
                             result: dict, status: int) -> None:
    """Stamp this delivery's own outcome onto its revision row."""
    if revision_id is None:
        return
    try:
        action = result.get("action") if isinstance(result, dict) else None
        executor_status, executor_error = _executor_outcome(result)
        conn.execute(
            "UPDATE ingress_revisions SET final_action=?, final_status=?, completed_at=?, "
            "executor_status=?, executor_error=? WHERE rev_id=?",
            (action, status, datetime.now(timezone.utc).isoformat(),
             executor_status, executor_error, revision_id),
        )
    except Exception as e:
        logger.warning("ingress_revision_finish failed: %s", e)


async def _process_event(payload: EventPayload):
    # A channel close/update must not race the cascade between its order
    # snapshot and submission. Opens use entry_lock and acquire this lock
    # only when creating their ladder.
    kind = payload.classification.get("kind")
    lock = _phase2_lock() if kind in ("close_partial", "close_full", "signal_update") else None
    if lock is not None:
        async with lock:
            return await _process_event_inner(payload, phase2_locked=True)
    return await _process_event_inner(payload)


async def _process_event_inner(payload: EventPayload, phase2_locked=False):
    cfg: Config = app.state.cfg
    conn: sqlite3.Connection = app.state.conn
    msg = payload.msg
    cls = payload.classification
    kind = cls.get("kind")
    symbol = cls.get("symbol")
    signal_id = cls.get("signal_id")
    msg_id = msg.get("id")

    if kind == "chat":
        return {"action": "ignored", "reason": "chat"}

    if kind == "open":
        if os.environ.get("KILLERS_DRAIN_ONLY", "false").lower() == "true":
            return {"action": "skipped", "reason": "drain_only"}
        # #64: checked here to skip the pricing work, and again right before
        # the position INSERT (no await between that check and the INSERT).
        edited = _open_edit_refusal(conn, msg_id, kind)
        if edited is not None:
            return edited
        if not symbol or not cls.get("direction"):
            return {"action": "skipped", "reason": "missing symbol or direction"}
        pair = to_freqtrade_pair(symbol)
        if not pair:
            return {"action": "skipped", "reason": "symbol_unmappable"}

        # Guardrail: cap concurrent opens
        active = conn.execute(
            "SELECT COUNT(*) FROM positions WHERE state IN ('open','requested')"
        ).fetchone()[0]
        if active >= cfg.max_open:
            return {"action": "skipped", "reason": f"max_open ({cfg.max_open})"}

        direction = cls["direction"].lower()
        if direction not in ("long", "short"):
            return {"action": "skipped", "reason": "bad_direction"}

        # Absolute posted SL price — stored for the KILLERS_POSTED_SL hard-stop
        # mode (off by default). None when the signal carried no parseable SL.
        _sl_raw = cls.get("sl")
        sl_abs = float(_sl_raw) if isinstance(_sl_raw, (int, float)) and _sl_raw > 0 else None
        if cfg.require_posted_sl and sl_abs is None:
            return {"action": "skipped", "reason": "posted_sl_required"}
        entry_range = cls.get("entry_range") or []
        entry_value = cls.get("entry")
        entry_mid = None
        if isinstance(entry_range, (list, tuple)) and len(entry_range) == 2:
            try:
                entry_mid = (float(entry_range[0]) + float(entry_range[1])) / 2
            except (TypeError, ValueError):
                entry_mid = None
        elif isinstance(entry_value, (int, float)):
            entry_mid = float(entry_value)
        if cfg.require_posted_sl and not entry_mid:
            return {"action": "skipped", "reason": "entry_bounds_missing"}
        if cfg.require_posted_sl and entry_mid:
            wrong_side = (
                (direction == "long" and sl_abs >= entry_mid)
                or (direction == "short" and sl_abs <= entry_mid)
            )
            if wrong_side:
                return {"action": "skipped", "reason": "posted_sl_wrong_side"}

        # Target-aware guard: parse the TARGETS ladder from the raw signal
        # text, fetch the live Binance mark price, and refuse to open if all
        # targets are already behind us. If some targets remain, persist the
        # filtered list so downstream close handling can match TP-hit
        # messages to specific levels.
        #
        # Direction semantics:
        #   LONG  → keep targets > mark; "all crossed" means mark >= max(targets)
        #   SHORT → keep targets < mark; "all crossed" means mark <= min(targets)
        #
        # Failure modes:
        #   - Targets line absent (channel/classifier drift) → skip guard,
        #     open without remaining-targets persistence (logged WARN).
        #   - Mark fetch fails when targets ARE present → fail closed (skip).
        #     We don't open into a position we can't verify is still viable.
        raw_text = msg.get("text") if isinstance(msg, dict) else None
        signal_targets = extract_targets_from_text(raw_text)
        remaining_targets: list[float] = []
        # Fetch mark once up front. We use it for both the entry-slippage
        # gate and the target-remaining filter, so a single Binance round-trip
        # serves both checks.
        mark: Optional[float] = None
        needs_mark = (
            (signal_targets and len(signal_targets) > 0)
            or cfg.max_entry_slippage_pct > 0
            or cfg.require_posted_sl
        )
        if needs_mark:
            mark = await get_execution_mark_price(
                symbol, session=getattr(app.state, "public_session", None),
            )
            if mark is None:
                logger.error(
                    "[GUARD] mark fetch failed for %s — refusing to open "
                    "(fail-closed: %d targets, slippage_pct=%.1f)",
                    symbol, len(signal_targets), cfg.max_entry_slippage_pct,
                )
                return {"action": "skipped",
                        "reason": "mark_fetch_failed (guard fail-closed)",
                        "signal_targets": signal_targets}

        # A delayed signal must never open after its own posted stop has
        # already been crossed. Entry-midpoint validation alone cannot catch
        # market movement between the Telegram post and execution.
        if sl_abs is not None and mark is not None and _posted_sl_breached(
            direction, mark, sl_abs
        ):
            logger.warning(
                "[POSTED-SL GUARD] %s %s mark=%.6g already breached SL=%.6g — skipping",
                symbol, direction.upper(), mark, sl_abs,
            )
            return {
                "action": "skipped",
                "reason": "posted_sl_already_breached",
                "mark": mark,
                "posted_sl": sl_abs,
            }

        # ── Entry slippage gate ───────────────────────────────────────────
        # If we'd fill too far past the signaler's entry boundary, skip.
        # This is what would have caught HYPE #2144: signal entry 56.80-57.00,
        # mark $60.86 at fill time = +6.78% slippage = past 3% gate → SKIP.
        #
        # When the cap is enabled but entry bounds are unparseable, FAIL
        # CLOSED rather than silently opening — the operator turned the
        # gate ON specifically to limit slippage, so missing data means
        # we cannot honor that contract.
        # Entry order shape. Default market; the slippage gate may switch
        # this to a resting limit at the zone edge (limit-in-zone) when the
        # mark has run past the posted zone but the feature is enabled.
        entry_ordertype = "market"
        entry_limit_price: Optional[float] = None
        if cfg.max_entry_slippage_pct > 0 and mark is not None:
            entry_lo = cls.get("entry_lo")
            entry_hi = cls.get("entry_hi")
            # Some classifications carry a single `entry` instead of range
            # (rule-fast-path emits {entry, entry_range:None} or
            # {entry:None, entry_range:[lo,hi]}); handle both shapes.
            if entry_lo is None and entry_hi is None:
                entry_single = cls.get("entry")
                entry_range = cls.get("entry_range")
                if isinstance(entry_range, (list, tuple)) and len(entry_range) == 2:
                    entry_lo, entry_hi = entry_range[0], entry_range[1]
                elif isinstance(entry_single, (int, float)):
                    entry_lo = entry_hi = entry_single
            usable_bounds = (
                isinstance(entry_lo, (int, float))
                and isinstance(entry_hi, (int, float))
                and entry_lo > 0 and entry_hi > 0
            )
            if not usable_bounds:
                logger.error(
                    "[SLIPPAGE GUARD] %s %s entry bounds unparseable "
                    "(entry_lo=%r entry_hi=%r) but cap=%.1f%% enabled — fail-closed",
                    symbol, direction.upper(), entry_lo, entry_hi,
                    cfg.max_entry_slippage_pct,
                )
                return {"action": "skipped",
                        "reason": "entry_bounds_missing",
                        "mark": mark,
                        "entry_lo": entry_lo,
                        "entry_hi": entry_hi,
                        "max_slippage_pct": cfg.max_entry_slippage_pct}
            if direction == "long":
                bound = entry_hi
                slip_pct = (mark - bound) / bound * 100.0
            else:  # short
                bound = entry_lo
                slip_pct = (bound - mark) / bound * 100.0
            if slip_pct > cfg.max_entry_slippage_pct:
                if cfg.entry_limit_in_zone:
                    # Mark ran past the zone, but rather than chase (market)
                    # or discard (skip), rest a LIMIT at the near edge —
                    # `bound` is entry_hi (LONG) / entry_lo (SHORT). It fills
                    # only if price pulls back into the signaler's zone, at
                    # his price, or expires per unfilledtimeout.entry. The
                    # limit price caps slippage at the zone edge by
                    # construction, so the gate no longer needs to skip.
                    entry_ordertype = "limit"
                    entry_limit_price = bound
                    logger.info(
                        "[LIMIT-IN-ZONE] %s %s mark=%.6g %.2f%% past zone "
                        "%.6g-%.6g → resting LIMIT @ %.6g (near edge)",
                        symbol, direction.upper(), mark, slip_pct,
                        entry_lo, entry_hi, bound,
                    )
                else:
                    logger.warning(
                        "[SLIPPAGE GUARD] %s %s entry=%.6g-%.6g mark=%.6g "
                        "slippage=%.2f%% > %.1f%% — skipping open",
                        symbol, direction.upper(), entry_lo, entry_hi, mark,
                        slip_pct, cfg.max_entry_slippage_pct,
                    )
                    return {"action": "skipped",
                            "reason": "entry_slippage_exceeded",
                            "mark": mark,
                            "entry_lo": entry_lo,
                            "entry_hi": entry_hi,
                            "slippage_pct": round(slip_pct, 2),
                            "max_slippage_pct": cfg.max_entry_slippage_pct}

        # ── Target remaining filter ───────────────────────────────────────
        # Reference price for "is this target still ahead?": for a market
        # fill that's the live mark, but for a resting limit-in-zone entry
        # we will actually fill at the zone edge, not the runaway mark —
        # so evaluate the ladder against the limit price. Otherwise targets
        # that the current mark has overshot (but a pullback-fill would
        # leave ahead of us) get wrongly dropped.
        target_ref = (entry_limit_price
                      if entry_ordertype == "limit" and entry_limit_price is not None
                      else mark)

        # Size only after the execution price is known. This prevents an
        # allowed move away from the signal midpoint from silently increasing
        # the dollar loss at the posted stop. The stop-limit execution band is
        # included as well, so the target is end-to-end rather than trigger-only.
        stake, leverage, sl_dist = compute_stake(
            cls,
            cfg,
            effective_entry=target_ref,
            stop_limit_ratio=cfg.stop_limit_ratio,
        )
        if stake < cfg.min_margin_usd:
            return {
                "action": "skipped",
                "reason": "risk_below_exchange_minimum",
                "risk_usd": cfg.risk_usd,
                "min_margin_usd": cfg.min_margin_usd,
                "effective_entry": target_ref,
                "sl_distance_pct": sl_dist,
            }
        # Loss at the posted stop is notional × sl_dist, so a venue minimum
        # notional puts a hard floor under the achievable risk. When the
        # risk-sized notional lands below that floor, Freqtrade's
        # custom_stake_amount backstop would reject the entry anyway (2026-08-25
        # UNI #2213: $8.47 < $11.29 minimum → 502). Skip here with a clean
        # reason instead of firing a forceenter that cannot succeed.
        if stake * leverage < cfg.min_notional_usd:
            return {
                "action": "skipped",
                "reason": "below_venue_min_notional",
                "risk_usd": cfg.risk_usd,
                "notional_usd": round(stake * leverage, 2),
                "min_notional_usd": cfg.min_notional_usd,
                "effective_entry": target_ref,
                "sl_distance_pct": sl_dist,
            }
        if signal_targets:
            remaining_targets = filter_remaining_targets(
                signal_targets, target_ref, direction,
            )
            if not remaining_targets:
                logger.warning(
                    "[TARGET GUARD] all targets crossed for %s %s: ref=%s, targets=%s — skipping open",
                    symbol, direction.upper(), target_ref, signal_targets,
                )
                return {"action": "skipped",
                        "reason": "all_targets_crossed",
                        "mark": mark,
                        "signal_targets": signal_targets}
            crossed = len(signal_targets) - len(remaining_targets)
            if crossed > 0:
                logger.info(
                    "[TARGET GUARD] %s %s ref=%s: %d/%d targets already crossed, "
                    "%d remaining=%s",
                    symbol, direction.upper(), target_ref, crossed, len(signal_targets),
                    len(remaining_targets), remaining_targets,
                )
        else:
            logger.warning(
                "[TARGET GUARD] no TARGETS line parsed from signal text for %s "
                "msg_id=%d — opening without target guard",
                symbol, msg_id,
            )

        frozen_policy = None
        if getattr(cfg, "tp_mode", "legacy") == "nearest_source":
            try:
                frozen_policy = snapshot_nearby(signal_targets, target_ref, direction == "short")
                # Entry sizing remains unchanged. Actual quantum/residual checks follow the fill.
                from decimal import Decimal
                value = Decimal(str(stake)) * Decimal(str(leverage)) / Decimal(str(target_ref)) * Decimal(frozen_policy["targets"][0]["price"])
                if value < 10:
                    raise ValueError("whole position below minimum at first target")
            except (ValueError, ArithmeticError, TypeError) as exc:
                return {"action": "skipped", "reason": "tp_policy_infeasible", "detail": str(exc)}
        elif getattr(cfg, "tp_allocations", None):
            try:
                frozen_policy = snapshot_policy(cfg.tp_allocations, signal_targets, target_ref, direction == "short")
                preflight(frozen_policy, stake * leverage, target_ref)
            except (ValueError, ArithmeticError, TypeError) as exc:
                return {"action": "skipped", "reason": "tp_policy_infeasible", "detail": str(exc)}

        # Insert tentative position record BEFORE the REST call so we have audit
        # spine even if the call fails. UNIQUE constraint on open_msg_id makes
        # this idempotent — duplicate event delivery returns the existing row.
        targets_json = json.dumps(remaining_targets) if remaining_targets else None
        # #64: a message that already acted (close/update on some position)
        # and is edited into `open` must not open a new position. Checked with
        # no await before the INSERT below. chat writes no events rows, so a
        # chat -> open edit still opens once.
        edited = _open_edit_refusal(conn, msg_id, kind)
        if edited is not None:
            return edited
        try:
            cur = conn.execute(
                "INSERT INTO positions (signal_id, symbol, pair, direction, state, "
                " open_msg_id, open_date, stake_usd, leverage, sl_distance_pct, sl_abs, "
                " last_event_at, targets_remaining, tp_policy) "
                "VALUES (?, ?, ?, ?, 'requested', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (signal_id, symbol, pair, direction, msg_id, str(msg.get("date")),
                 stake, leverage, sl_dist, sl_abs, datetime.now(timezone.utc).isoformat(),
                 targets_json, json.dumps(frozen_policy) if frozen_policy else None),
            )
            pos_id = cur.lastrowid
        except sqlite3.IntegrityError:
            existing = conn.execute(
                "SELECT pos_id, state, ft_trade_id FROM positions WHERE open_msg_id = ?",
                (msg_id,),
            ).fetchone()
            logger.info("[OPEN DUPE] msg_id=%d already processed pos_id=%d state=%s ft_trade_id=%s",
                        msg_id, existing["pos_id"], existing["state"], existing["ft_trade_id"])
            return {"action": "deduped", "pos_id": existing["pos_id"],
                    "state": existing["state"], "ft_trade_id": existing["ft_trade_id"]}

        # Fire the order
        entry_tag = f"signal:{signal_id or msg_id}"
        if sl_abs is not None:
            entry_tag += f"|sl:{sl_abs:.12g}"
        resp = await ft_force_enter(
            cfg, pair, direction, stake, leverage,
            session=getattr(app.state, "ft_session", None),
            ordertype=entry_ordertype, price=entry_limit_price,
            entry_tag=entry_tag,
        )
        conn.execute(
            "INSERT INTO events (pos_id, msg_id, event_at, kind, payload, response) "
            "VALUES (?, ?, ?, 'open', ?, ?)",
            (pos_id, msg_id, datetime.now(timezone.utc).isoformat(),
             json.dumps({"pair": pair, "side": direction, "stake": stake,
                         "leverage": leverage,
                         "ordertype": entry_ordertype,
                         "limit_price": entry_limit_price,
                         "effective_entry": target_ref,
                         "entry_tag": entry_tag,
                         "signal_targets": signal_targets,
                         "remaining_targets": remaining_targets}),
             json.dumps(resp)),
        )

        # Try to extract Freqtrade trade_id + filled amount from the response body
        ft_trade_id = None
        ft_amount = None
        try:
            body = json.loads(resp["body"])
            ft_trade_id = body.get("trade_id") or body.get("tradeid")
            ft_amount = body.get("amount")
        except Exception:
            pass

        new_state = "open" if (200 <= resp["status"] < 300) else "failed"
        conn.execute(
            "UPDATE positions SET state = ?, ft_trade_id = ?, last_event_at = ? "
            "WHERE pos_id = ?",
            (new_state, ft_trade_id, datetime.now(timezone.utc).isoformat(), pos_id),
        )

        # ── Phase 2: active TP-limit-order placement ──────────────────────
        # The Killers signaler publishes the FULL TP ladder at open time
        # and never mid-trade-closes at non-TP prices. Wiring those TPs
        # directly to the exchange as limit exits captures fills at
        # exchange-latency speed without round-tripping through the
        # channel's "Target N hit" announcement (which is post-hoc).
        placed_tps: list[dict] = []
        if (new_state == "open" and cfg.active_tp_limits
                and ft_trade_id and ft_amount and remaining_targets):
            try:
                amount_total = float(ft_amount)
            except (TypeError, ValueError):
                amount_total = 0.0
            n = len(remaining_targets)
            if amount_total > 0 and n > 0:
                slice_amt = amount_total / n
                placed_tps = await _place_target_limits(
                    cfg, conn, pos_id, ft_trade_id, remaining_targets, slice_amt,
                )

        entry_desc = (
            f"limit@{entry_limit_price:.6g}" if entry_ordertype == "limit"
            else "market"
        )
        logger.info(
            "[OPEN] pos_id=%d signal=#%s %s %s pair=%s stake=$%.0f lev=%.1fx "
            "entry=%s remaining_targets=%s tp_orders_placed=%d → ft_status=%d ft_trade_id=%s",
            pos_id, signal_id, symbol, direction.upper(), pair, stake, leverage,
            entry_desc, remaining_targets, len(placed_tps), resp["status"], ft_trade_id,
        )
        return {"action": "force_enter" if new_state == "open" else "entry_rejected",
                "pos_id": pos_id, "ft": resp,
                "ordertype": entry_ordertype,
                "limit_price": entry_limit_price,
                "entry_tag": entry_tag,
                "remaining_targets": remaining_targets,
                "signal_targets": signal_targets,
                "tp_orders_placed": placed_tps}

    if kind in ("close_full", "close_partial"):
        if not symbol:
            return {"action": "skipped", "reason": "missing symbol on close"}
        pos, match_reason = find_active_position(conn, signal_id, symbol)
        if match_reason == "ambiguous":
            logger.warning("[CLOSE AMBIG] msg_id=%d signal=#%s sym=%s — refusing to close",
                           msg_id, signal_id, symbol)
            return {"action": "skipped", "reason": "ambiguous_close"}
        if not pos or not pos.get("ft_trade_id"):
            return {"action": "skipped", "reason": f"no_active_position ({match_reason})"}

        # Atomic claim BEFORE any await: SQLite's UNIQUE(pos_id, msg_id, kind)
        # is the only race-safe gate. A plain SELECT-then-await would let
        # concurrent requests both pass the check and both hit Freqtrade. Insert
        # a `pending` event row first; if rowcount==0 we're a duplicate and bail
        # without touching FT. After the FT call we UPDATE the same row with
        # the real response. Mirrors the Insiders msg-claim pattern.
        pct_open_raw = pos.get("pct_open")
        pct_remaining_before = 100.0 if pct_open_raw is None else float(pct_open_raw)
        if pct_remaining_before <= 0:
            return {"action": "skipped", "reason": "pct_open already zero"}

        # Compute close intent in ORIGINAL percentage points (matches Insiders
        # simulator semantics: pct_open = 100 - sum(close_partial.pct_of_original)).
        # close_full → close all remaining.
        # close_partial → classifier's pct is "X% of the original position"
        #                 (Killers channel convention: "TP1 hit, take 50%" means
        #                 close 50pp of the original size).
        if kind == "close_full":
            close_pp_of_original = pct_remaining_before  # close everything left
        else:
            raw_pct = cls.get("pct")
            if isinstance(raw_pct, (int, float)) and 0 < raw_pct <= 100:
                close_pp_of_original = float(raw_pct)
            else:
                close_pp_of_original = DEFAULT_PARTIAL_PCT
        # Cap at remaining: signaler saying "close 50%" when only 30 is left
        # collapses to closing the rest.
        close_pp_of_original = min(close_pp_of_original, pct_remaining_before)
        # Convert original-pp to remainder-fraction (what FT amount actually needs)
        close_pct_of_remaining = (close_pp_of_original / pct_remaining_before) * 100.0

        claim_payload = json.dumps({
            "ft_trade_id": pos["ft_trade_id"],
            "close_pp_of_original": close_pp_of_original,
            "pct_remaining_before": pct_remaining_before,
            "pending": True,
        })
        # #64: no await between this check and the claim below.
        refused = _refuse_if_msg_already_acted(conn, pos, msg_id, kind)
        if refused is not None:
            return refused
        claim = conn.execute(
            "INSERT OR IGNORE INTO events "
            "(pos_id, msg_id, event_at, kind, payload, response) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (pos["pos_id"], msg_id, datetime.now(timezone.utc).isoformat(),
             kind, claim_payload, json.dumps({"status": "pending"})),
        )
        if claim.rowcount == 0:
            # Concurrent or prior delivery already claimed this (pos_id, msg_id,
            # kind). Don't double-fire FT.
            logger.info("[%s DUPE] msg_id=%d pos_id=%d kind=%s — already claimed",
                        kind.upper(), msg_id, pos["pos_id"], kind)
            return {"action": "deduped", "pos_id": pos["pos_id"], "kind": kind}

        # ── Phase 2 audit-only path ───────────────────────────────────────
        # When active TP limits are placed at open time, channel
        # close_partial messages are post-hoc announcements of fills the
        # exchange should have already captured. Calling ft_force_exit
        # market here would double-exit (limit filled or about-to-fill +
        # market reduce). Force a reconcile FIRST (in case the limit just
        # filled and we haven't ticked).
        #
        # CRITICAL: audit-only is only safe when the exchange ACTUALLY has a
        # live limit exit covering this trade. A stalled ladder (the active
        # limit was cancelled by FT for a re-margin/partial reduction, or was
        # never armed because FT was down at open) still has phase-2 rows but
        # NO live limit — swallowing the channel close there would leave the
        # position naked AND drop the signaler's close intent. So we check
        # Freqtrade's REAL order state, not local row state. No live limit →
        # fall through to the market exit so the channel close is honored.
        # close_full always goes through the market path regardless.
        phase2_audit_only = False
        if kind == "close_partial" and cfg.active_tp_limits:
            ft_session = getattr(app.state, "ft_session", None)
            try:
                reconcile = (_reconcile_target_orders_inner if phase2_locked
                             else _reconcile_target_orders)
                await reconcile(cfg, conn, session=ft_session)
            except Exception as e:
                logger.warning("inline reconcile before close_partial failed: %s", e)
            uncertain = conn.execute(
                "SELECT 1 FROM target_orders WHERE pos_id=? "
                "AND state IN ('unknown','placing') LIMIT 1", (pos["pos_id"],),
            ).fetchone()
            if uncertain:
                conn.execute(
                    "UPDATE events SET response=? WHERE pos_id=? AND msg_id=? AND kind=?",
                    (json.dumps({"status": "pending", "deferred_reason": "tp_submission_unknown"}),
                     pos["pos_id"], msg_id, kind),
                )
                return {"action": "deferred", "reason": "tp_submission_unknown",
                        "pos_id": pos["pos_id"], "kind": kind}
            phase2_rows = conn.execute(
                "SELECT COUNT(*) FROM target_orders WHERE pos_id=? "
                "AND state IN ('pending','active','filled','retry','unknown','placing')",
                (pos["pos_id"],),
            ).fetchone()[0]
            live_limit = False
            confirm_failed = False
            if phase2_rows > 0:
                trade_snap = await ft_get_trade(
                    cfg, pos["ft_trade_id"], session=ft_session,
                )
                if trade_snap is not None:
                    live_limit = _has_open_limit_exit(
                        trade_snap.get("orders") or [],
                        is_short=bool(trade_snap.get("is_short")),
                    )
                else:
                    confirm_failed = True
            if live_limit:
                phase2_audit_only = True
                logger.info(
                    "[%s AUDIT-ONLY] msg_id=%d pos_id=%d — live limit exit on FT; "
                    "channel target-hit is post-hoc, NOT calling ft_force_exit",
                    kind.upper(), msg_id, pos["pos_id"],
                )
                conn.execute(
                    "UPDATE events SET response = ? "
                    "WHERE pos_id = ? AND msg_id = ? AND kind = ?",
                    (json.dumps({"status": "audit_only",
                                 "reason": "active_tp_limits"}),
                     pos["pos_id"], msg_id, kind),
                )
                return {"action": "audit_only",
                        "pos_id": pos["pos_id"], "kind": kind,
                        "reason": "active_tp_limits",
                        "phase2_rows": phase2_rows}
            elif confirm_failed:
                # Couldn't reach FT to confirm the live-limit state. If we
                # LOCALLY believe a limit is active, market-closing now risks a
                # double-exit (FT GET and POST hit the same host; a GET-fail /
                # POST-success window would close on top of a filling limit —
                # codex review). Defer: leave the position to the resting limit
                # + the position-level reconciler. Only fall through to market
                # when no local 'active' row exists (then there is no live limit
                # to double against).
                active_local = conn.execute(
                    "SELECT COUNT(*) FROM target_orders "
                    "WHERE pos_id=? AND state IN ('active','unknown','placing')",
                    (pos["pos_id"],),
                ).fetchone()[0]
                if active_local > 0:
                    logger.warning(
                        "[%s DEFERRED] msg_id=%d pos_id=%d — FT unreachable + local "
                        "active TP row; skipping market close to avoid double-exit",
                        kind.upper(), msg_id, pos["pos_id"],
                    )
                    # Keep the event row status='pending' (not a terminal state)
                    # so it surfaces in GET /events/pending and stays resolvable
                    # via /events/pending/{id}/resolve — the claim's UNIQUE
                    # constraint means it is never auto-retried, so the operator
                    # path is the only recovery (codex review).
                    conn.execute(
                        "UPDATE events SET response = ? "
                        "WHERE pos_id = ? AND msg_id = ? AND kind = ?",
                        (json.dumps({"status": "pending",
                                     "deferred_reason": "ft_unreachable_active_row"}),
                         pos["pos_id"], msg_id, kind),
                    )
                    return {"action": "deferred",
                            "pos_id": pos["pos_id"], "kind": kind,
                            "reason": "ft_unreachable_active_row"}
                logger.warning(
                    "[%s] msg_id=%d pos_id=%d — FT unreachable but no local active "
                    "row; honoring channel close via market exit",
                    kind.upper(), msg_id, pos["pos_id"],
                )
            elif phase2_rows > 0:
                logger.warning(
                    "[%s STALLED-LADDER] msg_id=%d pos_id=%d — %d phase-2 rows but "
                    "NO live limit on FT; honoring channel close via market exit",
                    kind.upper(), msg_id, pos["pos_id"], phase2_rows,
                )

        request_id = _record_exit_request(
            conn, pos,
            "channel_close" if kind == "close_full" else "channel_partial_close",
            msg_id, "market")
        resp = await ft_force_exit(
            cfg, pos["ft_trade_id"], pct=close_pct_of_remaining,
            session=getattr(app.state, "ft_session", None),
        )
        _finish_exit_request(conn, request_id, resp)
        # Patch the claim row with the real FT response.
        conn.execute(
            "UPDATE events SET response = ? "
            "WHERE pos_id = ? AND msg_id = ? AND kind = ?",
            (json.dumps(resp), pos["pos_id"], msg_id, kind),
        )

        ft_ok = 200 <= resp["status"] < 300
        new_pct_open = pct_remaining_before
        if ft_ok:
            new_pct_open = max(0.0, round(pct_remaining_before - close_pp_of_original, 4))

        if ft_ok and new_pct_open <= FULL_CLOSE_RESIDUAL_PCT:
            new_state = "closed"
            conn.execute(
                "UPDATE positions SET state = ?, pct_open = 0, "
                "close_msg_id = ?, close_date = ?, close_reason = ?, "
                "last_event_at = ? WHERE pos_id = ?",
                (new_state, msg_id, str(msg.get("date")),
                 kind, datetime.now(timezone.utc).isoformat(), pos["pos_id"]),
            )
            # Phase 2: market exit on close_full implicitly closes the
            # position on FT's side, which the exchange interprets as
            # cancellation of any pending LIMIT exit orders attached to
            # this trade. Mark our local target_orders rows accordingly
            # so the reconciler doesn't keep polling cancelled orders.
            conn.execute(
                "UPDATE target_orders SET state='cancelled', "
                "notes=COALESCE(notes,'') || ' | position-closed', "
                "last_check_at=? WHERE pos_id=? AND state IN ('pending','active','retry','unknown','placing','blocked','rejected')",
                (datetime.now(timezone.utc).isoformat(), pos["pos_id"]),
            )
        elif ft_ok:
            # Partial succeeded; position stays open with reduced size.
            new_state = pos["state"]  # 'open' stays 'open'
            conn.execute(
                "UPDATE positions SET pct_open = ?, last_event_at = ? "
                "WHERE pos_id = ?",
                (new_pct_open, datetime.now(timezone.utc).isoformat(),
                 pos["pos_id"]),
            )
        else:
            # FT rejected/failed: do NOT mutate state or pct_open. Reconciler
            # or operator handles divergence.
            new_state = pos["state"]
            logger.error(
                "[%s FAILED] pos_id=%d signal=#%s %s ft_trade_id=%d "
                "→ ft_status=%d body=%s — state/pct_open NOT mutated",
                kind.upper(), pos["pos_id"], signal_id, symbol,
                pos["ft_trade_id"], resp["status"], resp.get("body", "")[:200],
            )

        if ft_ok:
            logger.info(
                "[%s] pos_id=%d signal=#%s %s ft_trade_id=%d "
                "close=%.1fpp of original (=%.1f%% of remainder %.1f%%) "
                "→ new pct_open=%.1f%% state=%s",
                kind.upper(), pos["pos_id"], signal_id, symbol,
                pos["ft_trade_id"], close_pp_of_original,
                close_pct_of_remaining, pct_remaining_before,
                new_pct_open, new_state,
            )
        # #125: a refused exit is not an exit. Freqtrade's status and error
        # are stamped onto the ingress row by handle_event.
        return {"action": "force_exit" if ft_ok else "exit_rejected",
                "pos_id": pos["pos_id"],
                "ft": resp,
                "pct_closed_of_original": close_pp_of_original if ft_ok else 0.0,
                "pct_open_after": new_pct_open,
                "kind": kind}

    if kind == "signal_update":
        # A mid-trade PLAN CHANGE to an open setup (e.g. "we are adjusting the
        # $KITE setup to close at first target"). Distinct from close_partial
        # (a target-hit report) and close_full (a plain close): the channel is
        # telling us to CHANGE the exit plan of a live position. Missing this
        # class cost −$9.42 on KITE #2154 (classified `chat` → ignored).
        if not symbol:
            return {"action": "skipped", "reason": "missing symbol on signal_update"}
        instruction = cls.get("instruction") or "other"

        pos, match_reason = find_active_position(conn, signal_id, symbol)
        if match_reason == "ambiguous":
            logger.warning(
                "[SIGNAL_UPDATE AMBIG] msg_id=%d signal=#%s sym=%s — refusing to act",
                msg_id, signal_id, symbol)
            return {"action": "skipped", "reason": "ambiguous_signal_update"}
        if not pos or not pos.get("ft_trade_id"):
            return {"action": "skipped",
                    "reason": f"no_active_position ({match_reason})"}

        # tighten_sl / other → no executable primitive. Log LOUDLY (mirrors the
        # move_sl deferral) so the operator sees a plan change we could not act
        # on. No claim row: nothing was executed, and a future redelivery should
        # still surface the same WARNING.
        if instruction in ("tighten_sl", "other"):
            logger.warning(
                "[SIGNAL_UPDATE NO-OP] msg_id=%d pos_id=%d instruction=%s "
                "raw=%r — no executable primitive (logged only)",
                msg_id, pos["pos_id"], instruction, cls.get("raw_instruction"))
            return {"action": "logged",
                    "reason": "no executable primitive",
                    "instruction": instruction,
                    "pos_id": pos["pos_id"], "kind": kind}

        # Atomic dedupe-claim BEFORE any await (same UNIQUE(pos_id,msg_id,kind)
        # gate as the close branch). Prevents a redelivered signal_update from
        # double-firing FT.
        claim_payload = json.dumps({
            "ft_trade_id": pos["ft_trade_id"],
            "instruction": instruction,
            "pending": True,
        })
        # #64: no await between this check and the claim below.
        refused = _refuse_if_msg_already_acted(conn, pos, msg_id, kind)
        if refused is not None:
            return refused
        claim = conn.execute(
            "INSERT OR IGNORE INTO events "
            "(pos_id, msg_id, event_at, kind, payload, response) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (pos["pos_id"], msg_id, datetime.now(timezone.utc).isoformat(),
             kind, claim_payload, json.dumps({"status": "pending"})),
        )
        if claim.rowcount == 0:
            logger.info(
                "[SIGNAL_UPDATE DUPE] msg_id=%d pos_id=%d instruction=%s — "
                "already claimed", msg_id, pos["pos_id"], instruction)
            return {"action": "deduped", "pos_id": pos["pos_id"], "kind": kind}

        ft_session = getattr(app.state, "ft_session", None)
        now_iso = datetime.now(timezone.utc).isoformat()

        async def _full_market_close() -> tuple[dict, bool]:
            """Full market close + local bookkeeping (close_reason=
            signal_update_close). Mirrors the close_full path: mark position
            closed and cancel any resting ladder rows."""
            request_id = _record_exit_request(conn, pos, "signal_update_close",
                                              msg_id, "market")
            resp = await ft_force_exit(cfg, pos["ft_trade_id"], pct=None,
                                       session=ft_session)
            _finish_exit_request(conn, request_id, resp)
            conn.execute(
                "UPDATE events SET response = ? "
                "WHERE pos_id = ? AND msg_id = ? AND kind = ?",
                (json.dumps(resp), pos["pos_id"], msg_id, kind))
            ok = 200 <= resp["status"] < 300
            if ok:
                conn.execute(
                    "UPDATE positions SET state='closed', pct_open=0, "
                    "close_msg_id=?, close_date=?, close_reason=?, "
                    "last_event_at=? WHERE pos_id=?",
                    (msg_id, str(msg.get("date")), "signal_update_close",
                     now_iso, pos["pos_id"]))
                conn.execute(
                    "UPDATE target_orders SET state='cancelled', "
                    "notes=COALESCE(notes,'') || ' | signal-update-close', "
                    "last_check_at=? WHERE pos_id=? AND state IN ('pending','active','retry','unknown','placing','blocked','rejected')",
                    (now_iso, pos["pos_id"]))
                logger.info(
                    "[SIGNAL_UPDATE close] pos_id=%d signal=#%s %s ft_trade_id=%d "
                    "→ full market close (reason=signal_update_close)",
                    pos["pos_id"], signal_id, symbol, pos["ft_trade_id"])
            else:
                logger.error(
                    "[SIGNAL_UPDATE close FAILED] pos_id=%d ft_trade_id=%d "
                    "ft_status=%d body=%s — state NOT mutated",
                    pos["pos_id"], pos["ft_trade_id"], resp["status"],
                    resp.get("body", "")[:200])
            return resp, ok

        if instruction == "close_full_now":
            resp, ok = await _full_market_close()
            return {"action": "force_exit" if ok else "force_exit_failed",
                    "pos_id": pos["pos_id"], "ft": resp,
                    "instruction": instruction, "kind": kind,
                    "close_reason": "signal_update_close"}

        # instruction == "close_at_target_1"
        # ── Resolve TP1 price ─────────────────────────────────────────────
        if conn.execute(
            "SELECT 1 FROM target_orders WHERE pos_id=? "
            "AND state IN ('unknown','placing') LIMIT 1", (pos["pos_id"],),
        ).fetchone():
            conn.execute(
                "UPDATE events SET response=? WHERE pos_id=? AND msg_id=? AND kind=?",
                (json.dumps({"status": "pending", "deferred_reason": "tp_submission_unknown"}),
                 pos["pos_id"], msg_id, kind),
            )
            return {"action": "deferred", "reason": "tp_submission_unknown",
                    "pos_id": pos["pos_id"], "kind": kind}
        # Explicit TP1 instructions refer to the original signal, not the
        # first executable group (which might be TP5 or TP8).
        tp1: Optional[float] = None
        original = conn.execute(
            "SELECT payload FROM events WHERE pos_id=? AND kind='open' ORDER BY event_id LIMIT 1",
            (pos["pos_id"],),
        ).fetchone()
        for encoded in (original["payload"] if original else None,
                        pos.get("targets_remaining")):
            try:
                rem = json.loads(encoded or "[]")
                if isinstance(rem, dict):
                    rem = rem.get("signal_targets") or []
                if rem:
                    tp1 = float(rem[0])
                    break
            except (TypeError, ValueError):
                continue
        if tp1 is None:
            tp_row = conn.execute(
                "SELECT price FROM target_orders WHERE pos_id=? AND idx=0 LIMIT 1",
                (pos["pos_id"],),
            ).fetchone()
            if tp_row is not None:
                tp1 = float(tp_row["price"])
        if tp1 is None or tp1 <= 0:
            logger.warning(
                "[SIGNAL_UPDATE close_at_target_1] pos_id=%d signal=#%s %s — "
                "cannot resolve TP1 price (no target rows / targets_remaining); "
                "leaving position untouched", pos["pos_id"], signal_id, symbol)
            conn.execute(
                "UPDATE events SET response = ? "
                "WHERE pos_id = ? AND msg_id = ? AND kind = ?",
                (json.dumps({"status": "skipped", "reason": "tp1_unresolvable"}),
                 pos["pos_id"], msg_id, kind))
            return {"action": "skipped", "reason": "tp1_unresolvable",
                    "pos_id": pos["pos_id"], "kind": kind}

        direction = (pos.get("direction") or "long").lower()
        # ── Fetch current mark + remaining base amount from FT ────────────
        trade = await ft_get_trade(cfg, pos["ft_trade_id"], session=ft_session)
        mark: Optional[float] = None
        remaining_amount: Optional[float] = None
        if trade is not None:
            cr = trade.get("current_rate")
            try:
                mark = float(cr) if cr is not None else None
            except (TypeError, ValueError):
                mark = None
            amt = trade.get("amount")
            try:
                remaining_amount = float(amt) if amt is not None else None
            except (TypeError, ValueError):
                remaining_amount = None
        if mark is None:
            # Fall back to the configured venue's public price (best-effort).
            mark = await get_execution_mark_price(
                symbol, session=getattr(app.state, "public_session", None))
        if mark is None:
            logger.warning(
                "[SIGNAL_UPDATE close_at_target_1] pos_id=%d %s — mark "
                "unavailable; deferring (event stays pending)",
                pos["pos_id"], symbol)
            conn.execute(
                "UPDATE events SET response = ? "
                "WHERE pos_id = ? AND msg_id = ? AND kind = ?",
                (json.dumps({"status": "pending",
                             "deferred_reason": "mark_unavailable"}),
                 pos["pos_id"], msg_id, kind))
            return {"action": "deferred", "reason": "mark_unavailable",
                    "pos_id": pos["pos_id"], "kind": kind}

        # Already at/beyond TP1 (long: mark>=tp1*0.999, short: mark<=tp1*1.001)
        # → the favorable price is here, close now at market.
        at_target = (mark >= tp1 * 0.999 if direction == "long"
                     else mark <= tp1 * 1.001)
        if at_target:
            logger.info(
                "[SIGNAL_UPDATE close_at_target_1] pos_id=%d %s mark=%.8g at/beyond "
                "TP1=%.8g → market close now", pos["pos_id"], symbol, mark, tp1)
            resp, ok = await _full_market_close()
            return {"action": "force_exit" if ok else "force_exit_failed",
                    "pos_id": pos["pos_id"], "ft": resp,
                    "instruction": instruction, "kind": kind,
                    "close_reason": "signal_update_close",
                    "tp1": tp1, "mark": mark, "path": "market_at_target"}

        # Mark below TP1: cancel the resting ladder limit(s), then post a single
        # consolidated LIMIT exit for the FULL remaining amount at TP1. When it
        # fills, the whole position closes at the signaler's first target.
        if remaining_amount is None or remaining_amount <= 0:
            logger.warning(
                "[SIGNAL_UPDATE close_at_target_1] pos_id=%d %s — remaining base "
                "amount unavailable from FT; deferring", pos["pos_id"], symbol)
            conn.execute(
                "UPDATE events SET response = ? "
                "WHERE pos_id = ? AND msg_id = ? AND kind = ?",
                (json.dumps({"status": "pending",
                             "deferred_reason": "amount_unavailable"}),
                 pos["pos_id"], msg_id, kind))
            return {"action": "deferred", "reason": "amount_unavailable",
                    "pos_id": pos["pos_id"], "kind": kind}

        lock = None if phase2_locked else _phase2_lock()
        if lock is not None:
            await lock.acquire()
        try:
            # 1. Cancel the live resting ladder limit (best-effort; a 4xx
            #    "no open order" is fine — nothing to cancel). Coerce raised
            #    network errors to status-0: a timed-out DELETE may still have
            #    been accepted by FT, so we must continue into the consolidated
            #    post + fallback state machine rather than escape with the
            #    ladder possibly gone.
            try:
                cancel_resp = await ft_cancel_open_order(
                    cfg, pos["ft_trade_id"], session=ft_session)
            except Exception as e:  # noqa: BLE001 — must not escape mid-sequence
                logger.warning(
                    "[SIGNAL_UPDATE close_at_target_1] pos_id=%d cancel raised "
                    "%s — continuing into consolidated-post fallback",
                    pos["pos_id"], e)
                cancel_resp = {"status": 0, "error": str(e)}
            logger.info(
                "[SIGNAL_UPDATE close_at_target_1] pos_id=%d cancel open-order "
                "status=%d", pos["pos_id"], cancel_resp.get("status", 0))
            # 2. Retire every existing ladder row so the cascade / reconciler
            #    re-arm guards see NO pending rung to place over our consolidated
            #    exit (_adopt_or_post_next_tp only acts on 'pending' rows; the
            #    reconciler's unarmed query only fires when NO rows exist).
            conn.execute(
                "UPDATE target_orders SET state='cancelled', "
                "notes=COALESCE(notes,'') || ' | superseded by signal_update TP1', "
                "last_check_at=? WHERE pos_id=? AND state IN ('pending','active','retry','unknown','placing','blocked','rejected')",
                (now_iso, pos["pos_id"]))
            # 3. Post the consolidated full-remaining limit at TP1. Coerce a
            #    raised network/timeout error into a status-0 dict so an
            #    exception can never bypass the retry/market-close fallback and
            #    leave the event 'pending' after the cancel already fired.
            tp1_requests: list[Optional[int]] = []

            async def _post_tp1_limit() -> dict:
                request_id = _record_exit_request(conn, pos, "signal_update_tp1",
                                                  msg_id, "limit")
                tp1_requests.append(request_id)
                try:
                    resp = await ft_force_exit_limit(
                        cfg, pos["ft_trade_id"], amount=remaining_amount,
                        price=tp1, session=ft_session)
                except Exception as e:  # noqa: BLE001 — must not escape post-cancel
                    logger.error(
                        "[SIGNAL_UPDATE close_at_target_1] pos_id=%d %s "
                        "limit post raised %r", pos["pos_id"], symbol, e)
                    resp = {"status": 0, "body": f"exception: {e!r}"}
                _finish_exit_request(conn, request_id, resp)
                return resp

            resp = await _post_tp1_limit()
            ok = 200 <= resp["status"] < 300
            if not ok:
                # The resting limit was already cancelled and every ladder row
                # retired, so the position currently has NO exit order. Retry
                # the consolidated limit exactly ONCE before any fallback — a
                # transient FT hiccup shouldn't escalate straight to a market
                # close.
                logger.warning(
                    "[SIGNAL_UPDATE close_at_target_1 RETRY] pos_id=%d %s "
                    "consolidated limit post failed ft_status=%d body=%s — "
                    "retrying once after 2s", pos["pos_id"], symbol,
                    resp["status"], resp.get("body", "")[:200])
                await asyncio.sleep(2)
                resp = await _post_tp1_limit()
                ok = 200 <= resp["status"] < 300
            new_order_id = None
            actual_amount = remaining_amount
            mkt_resp: Optional[dict] = None
            if ok:
                trade2 = await ft_get_trade(cfg, pos["ft_trade_id"],
                                            session=ft_session)
                if trade2 is not None:
                    found = _find_open_limit_exit_at_price(
                        trade2.get("orders") or [], tp1,
                        is_short=bool(trade2.get("is_short")))
                    if found is not None:
                        new_order_id = found.get("order_id")
                        try:
                            actual_amount = float(found.get("amount")
                                                  or remaining_amount)
                        except (TypeError, ValueError):
                            actual_amount = remaining_amount
                if new_order_id and tp1_requests:
                    _finish_exit_request(conn, tp1_requests[-1], None,
                                         ft_order_id=new_order_id)
                next_idx = (conn.execute(
                    "SELECT COALESCE(MAX(idx), -1) + 1 FROM target_orders "
                    "WHERE pos_id=?", (pos["pos_id"],)).fetchone()[0])
                conn.execute(
                    "INSERT INTO target_orders (pos_id, idx, price, amount, "
                    "state, ft_order_id, placed_at, last_check_at, notes) "
                    "VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?)",
                    (pos["pos_id"], next_idx, tp1, round(actual_amount, 8),
                     new_order_id, now_iso, now_iso,
                     "signal_update close_at_target_1 (full remaining)"))
                logger.info(
                    "[SIGNAL_UPDATE close_at_target_1] pos_id=%d %s POSTED "
                    "consolidated limit amount=%.8g price=%.8g ft_order_id=%s",
                    pos["pos_id"], symbol, actual_amount, tp1, new_order_id)
                final_status = "limit_posted"
            else:
                # Both limit posts failed → the position is uncovered. A below-
                # TP1 MARKET close is within the "close at first target"
                # instruction's intent; leaving the position with no exit order
                # is NOT. Force the full-remaining market close now.
                logger.error(
                    "[SIGNAL_UPDATE close_at_target_1 FAILED] pos_id=%d %s "
                    "consolidated limit post failed twice ft_status=%d body=%s "
                    "— position uncovered, forcing MARKET close",
                    pos["pos_id"], symbol, resp["status"],
                    resp.get("body", "")[:200])
                try:
                    mkt_resp, mkt_ok = await _full_market_close()
                except Exception as e:  # noqa: BLE001 — must reach terminal state
                    logger.error(
                        "[SIGNAL_UPDATE close_at_target_1] pos_id=%d %s market "
                        "close raised %r", pos["pos_id"], symbol, e)
                    mkt_resp, mkt_ok = {"status": 0, "body": f"exception: {e!r}"}, False
                if mkt_ok:
                    final_status = "limit_failed_market_closed"
                    logger.warning(
                        "[SIGNAL_UPDATE close_at_target_1 LIMIT_FAILED_MARKET_"
                        "CLOSED] pos_id=%d %s ft_trade_id=%d — TP1 limit "
                        "unpostable; closed FULL remaining at MARKET (below "
                        "TP1) to keep the position covered. ft_status=%d",
                        pos["pos_id"], symbol, pos["ft_trade_id"],
                        mkt_resp["status"])
                else:
                    final_status = "UNCOVERED_POSITION_ALERT"
                    logger.critical(
                        "[SIGNAL_UPDATE UNCOVERED_POSITION_ALERT] pos_id=%d %s "
                        "ft_trade_id=%d — limit post failed twice AND market "
                        "close failed (ft_status=%d). POSITION HAS NO EXIT "
                        "ORDER — MANUAL INTERVENTION REQUIRED.",
                        pos["pos_id"], symbol, pos["ft_trade_id"],
                        mkt_resp["status"])
        finally:
            if lock is not None:
                lock.release()

        # The event MUST reach a terminal status here — the cancel has already
        # executed, so leaving it 'pending' would both hide an uncovered
        # position and let dedupe block any redelivery.
        conn.execute(
            "UPDATE events SET response = ? "
            "WHERE pos_id = ? AND msg_id = ? AND kind = ?",
            (json.dumps({"status": final_status,
                         "tp1": tp1, "cancel_status": cancel_resp.get("status"),
                         "ft": resp, "market_close_ft": mkt_resp}),
             pos["pos_id"], msg_id, kind))
        return {"action": final_status,
                "pos_id": pos["pos_id"], "ft": resp,
                # #125: when both limit posts failed, the market close is
                # the call that decided the position's fate.
                "market_close_ft": mkt_resp,
                "instruction": instruction, "kind": kind,
                "tp1": tp1, "mark": mark, "path": "limit_at_tp1",
                "ft_order_id": new_order_id}

    if kind == "move_sl":
        if not symbol:
            return {"action": "skipped", "reason": "missing symbol on move_sl"}
        pos, match_reason = find_active_position(conn, signal_id, symbol)
        if not pos or not pos.get("ft_trade_id"):
            return {"action": "skipped", "reason": f"no_active_position ({match_reason})"}

        requested = cls.get("sl")
        new_sl = None
        if isinstance(requested, (int, float)) and requested > 0:
            new_sl = float(requested)
        elif isinstance(requested, str) and requested.lower() in (
            "breakeven", "break_even", "entry", "be",
        ):
            trade = await ft_get_trade(
                cfg, int(pos["ft_trade_id"]),
                session=getattr(app.state, "ft_session", None),
            )
            if trade:
                raw_open = trade.get("open_rate") or trade.get("open_rate_requested")
                if isinstance(raw_open, (int, float)) and raw_open > 0:
                    new_sl = float(raw_open)
        if new_sl is None:
            return {"action": "skipped", "reason": "move_sl_unparseable"}

        mark = await get_execution_mark_price(
            symbol, session=getattr(app.state, "public_session", None),
        )
        if mark is None:
            return {"action": "skipped", "reason": "move_sl_mark_unavailable"}
        direction = pos["direction"].lower()
        if (direction == "long" and new_sl >= mark) or (
            direction == "short" and new_sl <= mark
        ):
            return {"action": "skipped", "reason": "move_sl_wrong_side"}

        old_sl = pos.get("sl_abs")
        if old_sl is not None:
            old_sl = float(old_sl)
            loosens = (
                (direction == "long" and new_sl < old_sl)
                or (direction == "short" and new_sl > old_sl)
            )
            if loosens:
                return {"action": "skipped", "reason": "move_sl_would_loosen"}

        # #96: a moved stop is this message's one action. It changes sl_abs,
        # which the posted-SL check and Freqtrade's custom_stoploss act on,
        # so it is recorded and gated like a close. No await from here on.
        refused = _refuse_if_msg_already_acted(conn, pos, msg_id, kind)
        if refused is not None:
            return refused
        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute("BEGIN")
        try:
            claim = conn.execute(
                "INSERT OR IGNORE INTO events "
                "(pos_id, msg_id, event_at, kind, payload, response) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (pos["pos_id"], msg_id, now_iso, kind,
                 json.dumps({"ft_trade_id": pos["ft_trade_id"],
                             "old_sl": old_sl, "new_sl": new_sl, "mark": mark}),
                 json.dumps({"status": "applied"})),
            )
            if claim.rowcount == 0:
                conn.execute("ROLLBACK")
                logger.info("[MOVE SL DUPE] msg_id=%d pos_id=%d — already applied",
                            msg_id, pos["pos_id"])
                return {"action": "deduped", "pos_id": pos["pos_id"], "kind": kind}
            conn.execute(
                "UPDATE positions SET sl_abs=?, last_event_at=? WHERE pos_id=?",
                (new_sl, now_iso, pos["pos_id"]),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        logger.info(
            "[MOVE SL] pos_id=%d %s %s old=%s new=%s",
            pos["pos_id"], symbol, direction.upper(), old_sl, new_sl,
        )
        return {"action": "stop_updated", "pos_id": pos["pos_id"],
                "old_sl": old_sl, "new_sl": new_sl}

    if kind == "increase":
        return {"action": "logged", "reason": "increase not executed in MVP"}

    return {"action": "ignored", "reason": f"unknown_kind:{kind}"}
