"""Hyperliquid candidate for #310. Separate feed and epoch from the Upbit pilot."""
import json
import logging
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
        if (self.config.get("dry_run") is not True or self.config["exchange"]["name"] != "hyperliquid"
                or self.config["max_open_trades"] != 2 or self.order_types["stoploss_on_exchange"]):
            raise RuntimeError("KRW candidate requires isolated two-slot Hyperliquid simulation")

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
            if (not self.config["dry_run"] or side != "short" or order_type != "market"
                    or start is None or entry_tag != f"krw-open:{start}"
                    or not start <= now < start + 30_000 or not 0 <= now - snapshot["at"] <= 30_000):
                return False
            # One new KRW market per token in this isolated strategy database.
            return not Trade.get_trades_proxy(pair=pair)
        except Exception:
            LOG.exception("KRW admission unavailable")
            return False
