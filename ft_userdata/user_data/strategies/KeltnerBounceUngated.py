"""#301: paired paper/backtest challenger. Keep the original exits and protections."""
import numpy as np
import pandas as pd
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


class KeltnerBounceConfirmed(KeltnerBounceUngated):
    """Retain a vetoed setup through three bars for the first BTC recovery."""

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        frame = super().populate_entry_trend(dataframe, metadata)
        setup = frame["enter_tag"].eq("btc_recovery")
        baseline = frame["enter_tag"].eq("baseline")
        btc = frame["btc_usdt_close_1h"]
        sma = frame["btc_usdt_sma50_1h"]
        valid = np.isfinite(btc) & np.isfinite(sma) & (btc > 0) & (sma > 0)
        closed = valid & frame["btc_gate"].eq(0)
        recovered = valid & frame["btc_gate"].eq(1)
        consecutive = frame["date"].diff().eq(pd.Timedelta(hours=1))
        eligible = recovered & (frame["volume"] > 0) & (frame["close"] > frame["kelt_lower"])
        delayed = pd.Series(False, index=frame.index)
        for age in range(1, 4):
            eligible &= consecutive.shift(age - 1, fill_value=False) & closed.shift(age, fill_value=False)
            prior = setup.shift(age, fill_value=False)
            delayed |= eligible & prior & (frame["close"] >= frame["close"].shift(age))
            # Only the most recent setup can qualify.
            eligible &= ~prior
        frame["enter_long"] = (baseline | delayed).astype(int)
        frame.loc[setup, "enter_tag"] = None
        frame.loc[delayed & ~baseline, "enter_tag"] = "btc_confirmed"
        return frame
