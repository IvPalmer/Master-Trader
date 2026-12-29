"""Keep both standalone strategy files numerically identical to their original ATR."""
import numpy as np
import pandas as pd
import pytest

from test_live_fleet_review_remediation import _load_strategy


@pytest.mark.parametrize("name", ["KeltnerBounceV1", "ShortKeltnerV2HL"])
@pytest.mark.parametrize("length", [0, 1, 24, 25, 999, 30_000])
def test_atr_matches_original_through_warmup_gaps_and_missing_prices(name, length):
    module = _load_strategy(name + ".py")
    rng = np.random.default_rng(301)
    close = rng.lognormal(size=length)
    frame = pd.DataFrame({"close": close, "high": close * 1.01, "low": close * 0.99},
                         index=pd.date_range("2020-01-01", periods=length, freq="h", tz="UTC"))
    if length > 100:
        frame.iloc[30, 0] = np.nan
        frame.iloc[40, 1] = np.nan
        frame.iloc[50, 2] = np.nan
        frame.iloc[70:72] = np.nan
    prev = frame.close.shift()
    expected = pd.concat([frame.high - frame.low, (frame.high - prev).abs(),
                          (frame.low - prev).abs()], axis=1).max(axis=1)
    for period in (1, 25):
        pd.testing.assert_series_equal(module._atr(frame, period),
                                       expected.rolling(period).mean(), check_exact=True)
