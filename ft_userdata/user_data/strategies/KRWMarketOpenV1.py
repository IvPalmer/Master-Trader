"""Hyperliquid candidate for #310. Separate feed and epoch from the Upbit pilot."""
import json
import logging
import math
import re
from pathlib import Path

import pandas as pd
from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy

FEED = Path("/var/lib/krw-open/entries.json")
MINUTE = 60_000
LOG = logging.getLogger(__name__)


def entry_start(snapshot, pair):
    if not re.fullmatch(r"[A-Z0-9]{1,15}/USDC:USDC", pair):
        return None
    if pair not in snapshot["pairs"]:
        return None
    start = snapshot["starts"].get(pair)
    first = snapshot["observed"].get(pair)
    if type(first) is not int or type(start) is not int or start % MINUTE:
        return None
    if first < snapshot["epoch"] or not start - 2 * MINUTE <= first < start:
        return None
    return start


class KRWMarketOpenV1(IStrategy):
    INTERFACE_VERSION = 3
    can_short = True
    timeframe = "1m"
    startup_candle_count = 1
    process_only_new_candles = True
    minimal_roi = {"0": 100, "1440": -1}
    stoploss = -.06
    trailing_stop = False
    use_exit_signal = False
    position_adjustment_enable = False
    ignore_buying_expired_candle_after = 30

    def bot_start(self, **kwargs):
        cfg = self.config
        self._ready = False
        dry = cfg.get("dry_run")
        mode = "dryrun" if dry else "live"
        if (type(dry) is not bool or cfg["exchange"]["name"] != "hyperliquid"
                or cfg["max_open_trades"] != 2 or cfg["stake_currency"] != "USDC"
                or cfg["trading_mode"] != "futures" or cfg["margin_mode"] != "isolated"
                or not 0 < float(cfg["stake_amount"]) <= 50 or cfg.get("force_entry_enable")
                or cfg["db_url"] != f"sqlite:////freqtrade/user_data/tradesv3.{mode}.KRWMarketOpenV1.sqlite"
                or self.order_types["stoploss_on_exchange"] is not (not dry)):
            raise RuntimeError("KRW mode, exposure, protection or database mismatch")
        if not dry:
            urls = cfg["exchange"].get("ccxt_config", {}).get("urls", {}).get("api", {})
            if (cfg.get("cancel_open_orders_on_exit") is not False
                    or cfg.get("initial_state") != "stopped"
                    or cfg.get("runmode") != "live"
                    or self.stoploss != -.06 or self.timeframe != "1m"
                    or any(urls.get(k) != "http://hl-gateway:8080/killers"
                           for k in ("public", "private"))):
                raise RuntimeError("KRW live startup requires staged activation and dedicated gateway")
        self._ready = True
        self._dry = dry

    def leverage(self, pair, current_time, current_rate, proposed_leverage,
                 max_leverage, entry_tag, side, **kwargs):
        return 1.0

    def populate_indicators(self, dataframe, metadata):
        return dataframe

    def populate_exit_trend(self, dataframe, metadata):
        dataframe["exit_short"] = 0
        dataframe["exit_long"] = 0
        return dataframe

    def populate_entry_trend(self, dataframe, metadata):
        dataframe["enter_short"] = 0
        dataframe["enter_long"] = 0
        dataframe["enter_tag"] = None
        try:
            start = entry_start(json.loads(FEED.read_bytes()), metadata["pair"])
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            LOG.warning("KRW event feed unavailable or invalid")
            return dataframe
        if start is not None:
            # Freqtrade acts on a completed candle, at the next minute open.
            signal = dataframe["date"].eq(pd.Timestamp(start - MINUTE, unit="ms", tz="UTC"))
            dataframe.loc[signal & (dataframe["volume"] > 0), ["enter_short", "enter_tag"]] = (
                1, f"krw-open:{start}")
        return dataframe

    def confirm_trade_entry(self, pair, order_type, amount, rate, time_in_force,
                            current_time, entry_tag, side, **kwargs):
        try:
            snapshot = json.loads(FEED.read_bytes())
            start = entry_start(snapshot, pair)
            now = int(current_time.timestamp() * 1000)
            if (not self._ready or self.config["dry_run"] is not self._dry
                    or side != "short" or order_type != "market"
                    or not all(math.isfinite(x) and x > 0 for x in (amount, rate))
                    or amount * rate > float(self.config["stake_amount"]) + 1e-8
                    or start is None or entry_tag != f"krw-open:{start}"
                    or not start <= now < start + 30_000 or not 0 <= now - snapshot["at"] <= 30_000):
                return False
            # One new KRW market per token in this isolated strategy database.
            return not Trade.get_trades_proxy(pair=pair)
        except Exception:
            LOG.exception("KRW admission unavailable")
            return False
