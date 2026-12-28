"""#301: paired paper/backtest challenger. Keep the original exits and protections."""
import numpy as np
from pandas import DataFrame

from KeltnerBounceV1 import KeltnerBounceV1


class KeltnerBounceUngated(KeltnerBounceV1):
    """Trade lower-band recoveries on either side of SMA50 with valid BTC data."""

    def bot_start(self, **kwargs) -> None:
        if (self.config["runmode"].value not in {"backtest", "dry_run"}
                or self.config.get("dry_run") is not True):
            raise RuntimeError("KeltnerBounceUngated is for backtest and dry-run only")
        if self.config["runmode"].value == "dry_run" and self.order_types["stoploss_on_exchange"]:
            raise RuntimeError("paper strategy requires in-process stops")

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        frame = super().populate_entry_trend(dataframe, metadata)
        btc = frame["btc_usdt_close_1h"]
        sma = frame["btc_usdt_sma50_1h"]
        valid = np.isfinite(btc) & np.isfinite(sma) & (btc > 0) & (sma > 0)
        enter = (frame["entry_candidate"] == 1) & valid
        frame["enter_long"] = enter.astype(int)
        frame["enter_tag"] = None
        frame.loc[enter & (frame["btc_gate"] == 1), "enter_tag"] = "baseline"
        frame.loc[enter & (frame["btc_gate"] == 0), "enter_tag"] = "btc_recovery"
        return frame
