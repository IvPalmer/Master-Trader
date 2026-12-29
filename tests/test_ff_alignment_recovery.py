"""Offline, including pandas 3 timestamp units and refresh failures."""
import pandas as pd
import pytest

from test_live_fleet_review_remediation import _load_strategy


@pytest.fixture
def bot(monkeypatch, tmp_path):
    module = _load_strategy("FundingFadeV1.py")
    monkeypatch.setattr(module, "FUNDING_DIR", tmp_path)
    (tmp_path / "ADA_USDT-funding.feather").touch()
    (tmp_path / "BTC_USDT-funding.feather").touch()
    return module.FundingFadeV1()


def test_alignment_keeps_precision_freshness_and_original_index(bot, monkeypatch):
    t = pd.Timestamp("2026-01-01T00:00Z")
    events = pd.DataFrame({"date": pd.DatetimeIndex([t + pd.Timedelta(hours=16), t]).as_unit("ms"),
                           "funding_rate": [-.01, .01]})
    monkeypatch.setattr(pd, "read_feather", lambda path: events)
    times = [t - pd.Timedelta(nanoseconds=1), t, t + pd.Timedelta(hours=12),
             t + pd.Timedelta(hours=12, nanoseconds=1), t + pd.Timedelta(hours=16), pd.NaT]
    bars = pd.DataFrame({"date": pd.DatetimeIndex(times).as_unit("ns")}, index=range(10, 16))
    for _ in range(2):
        rates = bot._get_aligned_funding("ADA/USDT", bars)
        assert rates.index.equals(bars.index)
        assert rates.dropna().to_dict() == {11: .01, 12: .01, 14: -.01}


@pytest.mark.parametrize("bad", ["missing", "duplicate", "infinite", "invalid_time"])
def test_failed_refresh_retries_even_with_identical_mtime(bot, monkeypatch, bad):
    dates = pd.date_range("2026-01-01", periods=15, freq="8h", tz="UTC")
    valid = pd.DataFrame({"date": dates, "funding_rate": .001})
    broken = valid.copy()
    if bad == "missing":
        del broken["funding_rate"]
    elif bad == "duplicate":
        broken.loc[1, "date"] = dates[0]
    elif bad == "invalid_time":
        broken.loc[1, "date"] = pd.NaT
    else:
        broken.loc[1, "funding_rate"] = float("inf")
    bars = valid[["date"]].tail(1)
    monkeypatch.setattr(pd, "read_feather", lambda path: broken)
    assert bot._get_aligned_funding("ADA/USDT", bars).isna().all()
    assert bot._get_btc_funding_30d_mean(bars).isna().all()
    monkeypatch.setattr(pd, "read_feather", lambda path: valid)
    assert bot._get_aligned_funding("ADA/USDT", bars).iloc[0] == .001
    assert bot._get_btc_funding_30d_mean(bars).iloc[0] == pytest.approx(.001)
