"""Regression contracts for the 2026-08-24 live-fleet review remediation."""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
import types
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parent.parent
STRATEGIES = ROOT / "ft_userdata" / "user_data" / "strategies"
CONFIGS = ROOT / "ft_userdata" / "user_data" / "configs"


def _class_assignment(path: Path, class_name: str, attribute: str):
    tree = ast.parse(path.read_text())
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name)
    for node in cls.body:
        if isinstance(node, ast.Assign):
            if any(isinstance(target, ast.Name) and target.id == attribute for target in node.targets):
                return ast.literal_eval(node.value)
    raise AssertionError(f"{class_name}.{attribute} not found")


@pytest.mark.parametrize(
    ("strategy", "class_name"),
    [("FundingFadeV1.py", "FundingFadeV1"), ("KeltnerBounceV1.py", "KeltnerBounceV1")],
)
def test_custom_exit_strategies_enable_exit_callbacks(strategy, class_name):
    assert _class_assignment(STRATEGIES / strategy, class_name, "use_exit_signal") is True


@contextmanager
def _strategy_import_stubs():
    names = ["freqtrade", "freqtrade.strategy", "talib", "talib.abstract"]
    saved = {name: sys.modules.get(name) for name in names}
    freqtrade = types.ModuleType("freqtrade")
    strategy = types.ModuleType("freqtrade.strategy")
    strategy.IStrategy = object
    strategy.informative = lambda *args, **kwargs: (lambda fn: fn)
    strategy.stoploss_from_absolute = lambda **kwargs: kwargs["stop_rate"] / kwargs["current_rate"]
    talib = types.ModuleType("talib")
    talib_abstract = types.ModuleType("talib.abstract")
    talib.abstract = talib_abstract
    sys.modules.update(
        {
            "freqtrade": freqtrade,
            "freqtrade.strategy": strategy,
            "talib": talib,
            "talib.abstract": talib_abstract,
        }
    )
    try:
        yield
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous


def _load_strategy(filename: str):
    with _strategy_import_stubs():
        path = STRATEGIES / filename
        spec = importlib.util.spec_from_file_location(f"review_{path.stem}", path)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module


def test_oi_uses_nearest_eligible_baseline_and_expires_failures():
    module = _load_strategy("OITrendPullbackV1.py")
    strategy = module.OITrendPullbackV1.__new__(module.OITrendPullbackV1)
    strategy._oi_history = {"BTC/USDT": [(3_000.0, 80.0), (7_000.0, 100.0)]}
    strategy._oi_growth = {}
    strategy._oi_growth_updated = {}

    strategy._record_oi_result("BTC/USDT", 103.0, 10_000.0, 10_000.0)
    assert strategy._oi_growth["BTC/USDT"] == pytest.approx(0.03)
    assert strategy._fresh_oi_growth("BTC/USDT", 10_900.0) == pytest.approx(0.03)
    assert strategy._fresh_oi_growth("BTC/USDT", 10_901.0) is None

    strategy._oi_growth["BTC/USDT"] = 0.05
    strategy._oi_growth_updated["BTC/USDT"] = 11_000.0
    strategy._record_oi_result("BTC/USDT", None, 11_001.0, None)
    assert "BTC/USDT" not in strategy._oi_growth
    assert "BTC/USDT" not in strategy._oi_growth_updated


def test_btc_funding_outage_is_masked_after_feed_recovers(monkeypatch, tmp_path):
    """A fresh tail must not hide a three-day outage inside the feather."""
    pd = pytest.importorskip("pandas")
    module = _load_strategy("FundingFadeV1.py")
    gap_start = pd.Timestamp("2026-05-01T00:00:00Z")
    resume = gap_start + pd.Timedelta(days=3)
    events = pd.date_range(end=gap_start, periods=100, freq="8h").append(
        pd.date_range(start=resume, periods=10, freq="8h")
    )
    funding = pd.DataFrame({"date": events, "funding_rate": 0.0001})
    (tmp_path / "BTC_USDT-funding.feather").touch()
    monkeypatch.setattr(module, "FUNDING_DIR", tmp_path)
    monkeypatch.setattr(module.pd, "read_feather", lambda path: funding.copy())
    strategy = module.FundingFadeV1.__new__(module.FundingFadeV1)
    strategy._missing_funding_last_warn = {}
    # Include exact freshness boundary, prehistory, recovery, and tail outage.
    times = [
        events[0] - pd.Timedelta(hours=1),
        gap_start,
        gap_start + pd.Timedelta(hours=24),
        *pd.date_range(start=gap_start + pd.Timedelta(hours=25),
                       end=resume - pd.Timedelta(hours=1), freq="1h"),
        resume,
        events[-1] + pd.Timedelta(hours=25),
    ]
    frame = pd.DataFrame({"date": times}, index=range(100, 100 + len(times)))
    result = strategy._get_btc_funding_30d_mean(frame)
    assert result.index.equals(frame.index)
    assert pd.isna(result.iloc[0]), "funding before the first event is lookahead"
    assert result.iloc[1:3].notna().all(), "24h boundary remains valid"
    assert len(result.iloc[3:-2]) == 47
    assert result.iloc[3:-2].isna().all(), "interior outage must fail closed"
    assert result.iloc[-2] == pytest.approx(0.0001), "recovery restores the gate"
    assert pd.isna(result.iloc[-1]), "tail outage must still fail closed"


def _fresh_oi_strategy():
    module = _load_strategy("OITrendPullbackV1.py")
    strategy = module.OITrendPullbackV1.__new__(module.OITrendPullbackV1)
    strategy._oi_history = {}
    strategy._oi_growth = {}
    strategy._oi_growth_updated = {}
    return module, strategy


@pytest.mark.parametrize("baseline_age", [3_001.0, 7_199.0])
def test_oi_rejects_baseline_beyond_one_poll_interval(baseline_age):
    _, strategy = _fresh_oi_strategy()
    strategy._oi_history = {"BTC/USDT": [(10_000.0 - baseline_age, 100.0)]}
    strategy._record_oi_result("BTC/USDT", 103.0, 10_000.0, 10_000.0)
    assert strategy._fresh_oi_growth("BTC/USDT", 10_000.0) is None


def test_oi_growth_uses_exchange_endpoints_and_expires_from_observation():
    _, strategy = _fresh_oi_strategy()
    strategy._oi_history = {"BTC/USDT": [(7_000.0, 100.0)]}
    # Sample taken at 9700, collected five minutes later. Endpoints are 45m
    # apart, and the 15m freshness window expires at 10600, not 10900.
    strategy._record_oi_result("BTC/USDT", 103.0, 10_000.0, 9_700.0)
    assert strategy._oi_growth_updated["BTC/USDT"] == 9_700.0
    assert strategy._fresh_oi_growth("BTC/USDT", 10_600.0) == pytest.approx(0.03)
    assert strategy._fresh_oi_growth("BTC/USDT", 10_601.0) is None


@pytest.mark.parametrize("observed_at", [None, 9_099.0, 10_001.0, float("nan")])
def test_oi_invalid_observation_invalidates_existing_confirmation(observed_at):
    _, strategy = _fresh_oi_strategy()
    strategy._oi_growth["BTC/USDT"] = 0.03
    strategy._oi_growth_updated["BTC/USDT"] = 9_999.0
    strategy._record_oi_result("BTC/USDT", 103.0, 10_000.0, observed_at)
    assert strategy._fresh_oi_growth("BTC/USDT", 10_000.0) is None
    assert strategy._oi_history == {}, "invalid observations must not seed baselines"


def test_oi_repeated_observation_cannot_refresh_confirmation():
    _, strategy = _fresh_oi_strategy()
    strategy._oi_history = {"BTC/USDT": [(7_000.0, 100.0)]}
    strategy._record_oi_result("BTC/USDT", 103.0, 9_700.0, 9_700.0)
    strategy._record_oi_result("BTC/USDT", 103.0, 10_500.0, 9_700.0)
    assert len(strategy._oi_history["BTC/USDT"]) == 2
    assert strategy._oi_growth_updated["BTC/USDT"] == 9_700.0
    assert strategy._fresh_oi_growth("BTC/USDT", 10_601.0) is None


@pytest.mark.parametrize("runmode", ["live", "dry_run", "backtest"])
def test_oi_live_value_never_fills_historical_rows(monkeypatch, runmode):
    pd = pytest.importorskip("pandas")
    module, strategy = _fresh_oi_strategy()
    strategy.config = {"runmode": SimpleNamespace(value=runmode)}
    strategy._oi_growth["BTC/USDT"] = 0.03
    strategy._oi_growth_updated["BTC/USDT"] = 10_000.0
    monkeypatch.setattr(module.time, "time", lambda: 10_000.0)
    monkeypatch.setattr(module.ta, "EMA", lambda frame, timeperiod: frame["close"], raising=False)
    monkeypatch.setattr(module.ta, "RSI", lambda frame, timeperiod: frame["close"], raising=False)
    frame = pd.DataFrame({
        "close": [100.0] * 30, "volume": [1.0] * 30,
        "btc_usdt_close_1h": [100.0] * 30,
        "btc_usdt_ema50_1h": [99.0] * 30,
        "btc_usdt_ema200_1h": [98.0] * 30,
    })
    result = strategy.populate_indicators(frame, {"pair": "BTC/USDT"})
    assert result["oi_growth"].iloc[:-1].isna().all()
    if runmode == "backtest":
        assert result["oi_growth"].isna().all()
    else:
        assert result["oi_growth"].iloc[-1] == pytest.approx(0.03)


def test_oi_fetch_preserves_exchange_time(monkeypatch):
    import io

    module, _ = _fresh_oi_strategy()
    payload = {"openInterest": "103.0", "time": 9_700_000}
    monkeypatch.setattr(
        module.urllib.request, "urlopen",
        lambda request, timeout: io.BytesIO(json.dumps(payload).encode()),
    )
    assert module.OITrendPullbackV1._fetch_oi("BTC/USDT") == ("BTC/USDT", 103.0, 9_700.0)


def test_oi_async_harvest_does_not_refresh_an_old_response(monkeypatch):
    from concurrent.futures import Future

    module, strategy = _fresh_oi_strategy()
    strategy.config = {"runmode": "dry_run"}
    strategy._last_oi_poll = 10_000.0
    strategy._oi_history = {"BTC/USDT": [(6_300.0, 100.0)]}
    result = Future()
    result.set_result(("BTC/USDT", 103.0, 9_000.0))
    strategy._oi_futures = {"BTC/USDT": result}
    monkeypatch.setattr(module.time, "time", lambda: 10_000.0)
    strategy.bot_loop_start(None)
    assert strategy._oi_futures == {}
    assert strategy._fresh_oi_growth("BTC/USDT", 10_000.0) is None


def test_oi_backtest_never_polls_live_endpoint(monkeypatch):
    module, strategy = _fresh_oi_strategy()
    strategy.config = {"runmode": "backtest"}
    # Any attempt to inspect the batch, before even submitting HTTP, fails.
    strategy._oi_futures = {"BTC/USDT": object()}
    strategy.bot_loop_start(None)
    assert strategy._oi_history == {}


def test_oi_funnel_does_not_rank_latest_only_value_against_history(monkeypatch, caplog):
    pd = pytest.importorskip("pandas")
    module, strategy = _fresh_oi_strategy()
    strategy._funnel_last_log = {}
    strategy._oi_growth["BTC/USDT"] = 0.03
    strategy._oi_growth_updated["BTC/USDT"] = 10_000.0
    monkeypatch.setattr(module.time, "time", lambda: 10_000.0)
    terms = {
        "oi_growth_2pct": pd.Series([False, False, True]),
        "price_reclaim": pd.Series([True, False, True]),
    }
    with caplog.at_level("INFO"):
        strategy._log_entry_funnel(
            pd.DataFrame(index=range(3)), {"pair": "BTC/USDT"},
            terms, terms["oi_growth_2pct"] & terms["price_reclaim"],
        )
    assert "binding constraint=price_reclaim" in caplog.text


def test_oi_price_exit_uses_custom_exit_without_same_candle_entry_veto():
    pd = pytest.importorskip("pandas")
    from datetime import datetime, timezone

    module = _load_strategy("OITrendPullbackV1.py")
    strategy = module.OITrendPullbackV1.__new__(module.OITrendPullbackV1)
    frame = pd.DataFrame(
        {
            "close": [99.0, 99.0, 101.0],
            "ema50": [100.0, 100.0, 100.0],
            "oi_growth": [float("nan"), 0.02, -0.02],
            "date": pd.to_datetime(
                ["2026-08-24T18:00:00Z", "2026-08-24T19:00:00Z", None],
                utc=True,
            ),
        }
    )

    result = strategy.populate_exit_trend(frame.copy(), {})

    # No dataframe exit signal: Freqtrade may admit an EMA20 reclaim below
    # EMA50 instead of silently vetoing enter_long on the same candle.
    assert result["exit_long"].tolist() == [0, 0, 0]

    trade = SimpleNamespace(
        open_date_utc=datetime(2026, 8, 24, 18, 0, tzinfo=timezone.utc)
    )

    # The entry candle cannot immediately unwind the new trade, even below
    # EMA50. The first complete candle that began after entry can exit it.
    strategy.dp = SimpleNamespace(
        get_analyzed_dataframe=lambda pair, timeframe: (frame.iloc[:1], None)
    )
    assert strategy.custom_exit(
        "BTC/USDT", trade, None, 99.0, -0.01
    ) is None
    strategy.dp = SimpleNamespace(
        get_analyzed_dataframe=lambda pair, timeframe: (frame.iloc[1:2], None)
    )
    assert strategy.custom_exit(
        "BTC/USDT", trade, None, 99.0, -0.01
    ) == "ema50_break"

    # Warm-up/invalid timestamps and a price above EMA50 remain safe no-ops.
    strategy.dp = SimpleNamespace(
        get_analyzed_dataframe=lambda pair, timeframe: (frame.iloc[-1:], None)
    )
    assert strategy.custom_exit(
        "BTC/USDT", trade, None, 101.0, 0.01
    ) is None

    # Restart/warm-up and timezone-naive inputs stay deterministic.
    strategy.dp = None
    assert strategy.custom_exit("BTC/USDT", trade, None, 99.0, -0.01) is None
    naive_frame = pd.DataFrame(
        {
            "date": [datetime(2026, 8, 24, 19, 0)],
            "close": [99.0],
            "ema50": [100.0],
        }
    )
    strategy.dp = SimpleNamespace(
        get_analyzed_dataframe=lambda pair, timeframe: (naive_frame, None)
    )
    naive_trade = SimpleNamespace(open_date_utc=datetime(2026, 8, 24, 18, 0))
    assert strategy.custom_exit(
        "BTC/USDT", naive_trade, None, 99.0, -0.01
    ) == "ema50_break"
    nan_frame = naive_frame.copy()
    nan_frame["close"] = float("nan")
    strategy.dp = SimpleNamespace(
        get_analyzed_dataframe=lambda pair, timeframe: (nan_frame, None)
    )
    assert strategy.custom_exit(
        "BTC/USDT", naive_trade, None, 99.0, -0.01
    ) is None


def test_killers_stop_is_absolute_recomputed_and_after_fill_aware():
    module = _load_strategy("KillersScalpV1.py")
    strategy = module.KillersScalpV1.__new__(module.KillersScalpV1)
    strategy._sl_cache = {}
    strategy._sl_cache_updated = {}
    strategy._sl_refreshing = set()
    strategy._schedule_stop_refresh = lambda trade_id: None
    trade = SimpleNamespace(
        id=7, enter_tag="signal:2144|sl:95", entry_tag=None,
        is_short=False, leverage=1.0,
    )

    first = strategy.custom_stoploss("BTC/USDC:USDC", trade, None, 100.0, 0.0, True)
    second = strategy.custom_stoploss("BTC/USDC:USDC", trade, None, 110.0, 0.1, False)

    assert strategy._sl_cache[7] == 95.0
    assert first == pytest.approx(0.95)
    assert second == pytest.approx(95.0 / 110.0)
    assert first != second  # relative value is not cached/trailing.


def _killers_cold_strategy():
    """A freshly restarted strategy whose receiver lookup is failing."""
    module = _load_strategy("KillersScalpV1.py")
    strategy = module.KillersScalpV1.__new__(module.KillersScalpV1)
    strategy._sl_cache = {}
    strategy._sl_cache_updated = {}
    strategy._sl_refreshing = set()
    strategy._schedule_stop_refresh = lambda trade_id: None
    return strategy


@pytest.mark.parametrize(
    "is_short, tag_stop, raised_stop, rate",
    [(False, 95, 100.0, 104.0), (True, 105, 100.0, 96.0)],
)
def test_killers_exit_fill_does_not_loosen_a_raised_stop(is_short, tag_stop, raised_stop, rate):
    # #181: Freqtrade calls custom_stoploss(after_fill=True) after a TP fill and
    # lets that call widen the stop. With an empty cache and the receiver down
    # the strategy falls back to the entry-tag stop, which would undo a stop
    # the receiver had already raised.
    strategy = _killers_cold_strategy()
    trade = SimpleNamespace(
        id=7, enter_tag=f"signal:2144|sl:{tag_stop}", entry_tag=None,
        is_short=is_short, leverage=1.0, nr_of_successful_exits=1,
        stop_loss=raised_stop,
    )

    assert strategy.custom_stoploss("BTC/USDC:USDC", trade, None, rate, 0.04, True) is None


def test_killers_exit_fill_still_applies_a_tighter_stop():
    strategy = _killers_cold_strategy()
    strategy._sl_cache[7] = 101.0  # receiver has raised the stop past the held one
    strategy._sl_cache_updated[7] = 1.0
    trade = SimpleNamespace(
        id=7, enter_tag="signal:2144|sl:95", entry_tag=None,
        is_short=False, leverage=1.0, nr_of_successful_exits=2,
        stop_loss=100.0,
    )

    result = strategy.custom_stoploss("BTC/USDC:USDC", trade, None, 104.0, 0.04, True)

    assert result == pytest.approx(101.0 / 104.0)


def test_killers_entry_fill_still_widens_to_the_posted_stop():
    strategy = _killers_cold_strategy()
    trade = SimpleNamespace(
        id=7, enter_tag="signal:2144|sl:90", entry_tag=None,
        is_short=False, leverage=1.0, nr_of_successful_exits=0,
        stop_loss=93.0,  # Freqtrade's initial -7% floor at entry 100
    )

    result = strategy.custom_stoploss("BTC/USDC:USDC", trade, None, 100.0, 0.0, True)

    assert result == pytest.approx(0.90)  # widened below the floor to the posted stop


def test_killers_rejects_freqtrade_minimum_stake_bump():
    module = _load_strategy("KillersScalpV1.py")
    strategy = module.KillersScalpV1.__new__(module.KillersScalpV1)

    rejected = strategy.custom_stake_amount(
        "BTC/USDC:USDC", None, 100.0, 4.99, 5.0, 100.0, 3.0,
        "signal:1|sl:95", "long",
    )
    accepted = strategy.custom_stake_amount(
        "BTC/USDC:USDC", None, 100.0, 5.0, 5.0, 100.0, 3.0,
        "signal:1|sl:95", "long",
    )

    assert rejected == 0.0
    assert accepted == 5.0


@pytest.mark.parametrize(
    "filename",
    ["KillersScalpV1.json", "InsidersScalpV2.json", "ShortKeltnerV2HL-live.json"],
)
def test_hyperliquid_live_configs_have_native_limit_stops(filename):
    config = json.loads((CONFIGS / filename).read_text())
    orders = config["order_types"]
    assert config["dry_run"] is False
    assert orders["stoploss"] == "limit"
    assert orders["stoploss_on_exchange"] is True
    assert orders["stoploss_on_exchange_limit_ratio"] == pytest.approx(0.98)


def test_production_compose_isolates_dry_and_live_databases_and_serializes_opens():
    compose = (ROOT / "ft_userdata" / "docker-compose.prod.yml").read_text()
    receiver = (ROOT / "services" / "killers-receiver" / "app" / "main.py").read_text()
    for bot in ("KillersScalpV1", "ShortKeltnerV2HLlive"):
        assert f"tradesv3.dryrun.{bot}" in compose
        assert f"tradesv3.live.{bot}" in compose
    assert "tradesv3.snapshot.ShortKeltnerV2HL.pre-live.sqlite" in compose
    assert "app.state.entry_lock = asyncio.Lock()" in receiver
    assert "async with app.state.entry_lock" in receiver


def test_production_freqtrade_image_is_digest_pinned_and_funding_v2_isolated():
    compose = (ROOT / "ft_userdata" / "docker-compose.prod.yml").read_text()
    funding = json.loads((CONFIGS / "FundingFadeV1.live.json").read_text())
    digest = (
        "freqtradeorg/freqtrade@sha256:"
        "50720a4af314a812be2cfbf5cc6331c63e9332b06f3f4372241f54bc61a35486"
    )

    assert "freqtradeorg/freqtrade:stable" not in compose
    assert compose.count(digest) == 7
    assert funding["db_url"].endswith("tradesv3.live.FundingFadeV1.v2.sqlite")


@pytest.mark.parametrize("name", ["FundingFadeV1", "KeltnerBounceV1", "ShortKeltnerV2HL"])
def test_pre_btc_candidates_are_not_entries(name):
    import pandas as pd

    strategy = getattr(_load_strategy(name + ".py"), name)()
    data = pd.DataFrame({
        "close": [8, 10, 8, 10, 8, 10], "kelt_lower": 9, "kelt_upper": 9,
        "rsi": 75, "volume": [0, 3, 3, 3, 3, 0], "vol_sma": 1,
        "btc_gate": [0, 0, 0, 1, 1, 1], "btc_bear": [0, 0, 0, 1, 1, 1],
        "adx": 30, "funding_below_mean": 1, "price_reversal": [0, 1, 0, 1, 0, 1],
    })
    frame = strategy.populate_entry_trend(data, {})
    short = name == "ShortKeltnerV2HL"
    signal = "enter_short" if short else "enter_long"
    assert frame.index[frame.entry_candidate == 1].tolist() == ([2, 4] if short else [1, 3])
    assert frame.index[frame[signal] == 1].tolist() == ([4] if short else [3])


def test_keltner_challenger_preserves_control_and_separates_new_entries(monkeypatch):
    import pandas as pd

    original = _load_strategy("KeltnerBounceV1.py")
    monkeypatch.setitem(sys.modules, "KeltnerBounceV1", original)
    candidate = _load_strategy("KeltnerBounceUngated.py").KeltnerBounceUngated()
    data = pd.DataFrame({
        "close": [8, 10] * 6, "kelt_lower": 9, "vol_sma": 1,
        "volume": [2] * 11 + [0], "btc_gate": [0, 1] + [0] * 10,
        "btc_usdt_close_1h": [10, 11, 10, 9, 10, None, 10, 0, 10, 8, 10, 8],
        "btc_usdt_sma50_1h": [10] * 9 + [float("inf"), 10, 10],
    })
    control = original.KeltnerBounceV1().populate_entry_trend(data.copy(), {})
    result = candidate.populate_entry_trend(data.copy(), {})
    assert control.index[control.enter_long == 1].tolist() == [1]
    assert result.index[result.enter_long == 1].tolist() == [1, 3]
    assert result.enter_tag.dropna().tolist() == ["baseline", "btc_recovery"]
    assert result.btc_gate.equals(control.btc_gate)
    assert result.entry_candidate.equals(control.entry_candidate)


def test_keltner_challenger_matches_live_universe_but_refuses_live(monkeypatch):
    monkeypatch.setitem(sys.modules, "KeltnerBounceV1", _load_strategy("KeltnerBounceV1.py"))
    candidate = _load_strategy("KeltnerBounceUngated.py").KeltnerBounceUngated()
    paper = json.loads((CONFIGS / "KeltnerBounceUngated.json").read_text())
    live = json.loads((CONFIGS / "KeltnerBounceV1.json").read_text())
    for key in ("exchange", "pairlists", "stake_amount", "max_open_trades",
                "entry_pricing", "exit_pricing", "unfilledtimeout"):
        assert paper[key] == live[key]
    assert paper["dry_run"] and ".dryrun." in paper["db_url"]
    assert not paper["order_types"]["stoploss_on_exchange"]
    assert not any(paper[k]["enabled"] for k in ("webhook", "api_server", "telegram"))
    candidate.order_types = paper["order_types"]
    for mode in ("backtest", "dry_run"):
        candidate.config = dict(paper, runmode=SimpleNamespace(value=mode))
        candidate.bot_start()
    candidate.order_types = live["order_types"]
    with pytest.raises(RuntimeError):
        candidate.bot_start()
    for mode, dry in (("live", True), ("live", False), ("dry_run", False)):
        candidate.config = dict(paper, runmode=SimpleNamespace(value=mode), dry_run=dry)
        with pytest.raises(RuntimeError):
            candidate.bot_start()


@pytest.mark.parametrize("age", [1, 2, 3, 4])
def test_keltner_confirmation_is_causal_and_expires(monkeypatch, age):
    import pandas as pd

    monkeypatch.setitem(sys.modules, "KeltnerBounceV1", _load_strategy("KeltnerBounceV1.py"))
    strategy = _load_strategy("KeltnerBounceUngated.py").KeltnerBounceConfirmed()
    frame = pd.DataFrame({
        "date": pd.date_range("2026-01-01", periods=8, freq="h", tz="UTC"),
        "close": [8.0, 10, 11, 11, 11, 11, 11, 11], "kelt_lower": 9,
        "volume": 2, "vol_sma": 1, "btc_usdt_sma50_1h": 10,
        "btc_usdt_close_1h": [9] * (age + 1) + [11] * (7 - age),
    })
    frame["btc_gate"] = (frame.btc_usdt_close_1h > 10).astype(int)

    def signals(data):
        out = strategy.populate_entry_trend(data.copy(), {})
        return out.index[out.enter_long == 1].tolist()

    assert signals(frame) == ([age + 1] if age <= 3 else [])
    assert not signals(frame.iloc[:age + 1])
    assert not signals(frame.drop(index=2))
    frame.loc[age + 1, "close"] = 9.5
    assert not signals(frame)
    frame.loc[age + 1, "close"] = 11
    frame.loc[age, "btc_usdt_close_1h"] = float("nan")
    assert not signals(frame)
