"""Regression coverage for the live observability contract."""

import asyncio
import time
from urllib.parse import parse_qs, urlsplit

import app


def test_epoch_stats_ignore_lifetime_values_and_use_complete_trade_set():
    closed = [
        {"pair": "BTC/USDT", "profit_abs": 3.0, "trade_duration": 10},
        {"pair": "ETH/USDT", "profit_abs": -1.0, "trade_duration": 30},
    ]
    pnl, stats, closed_pnl = app._epoch_stats(
        closed, [{"profit_abs": 0.5}], 100.0
    )

    assert closed_pnl == 2.0
    assert pnl == {
        "closed": 2.0,
        "closed_trades": 2.0,
        "partial_exits": 0.0,
        "unrealized": 0.5,
        "all_coin": 2.5,
        "closed_pct": 2.0,
        "unrealized_pct": 0.5,
        "all_pct": 2.5,
    }
    assert stats["closed_trade_count"] == 2
    assert stats["winning_trades"] == 1
    assert stats["losing_trades"] == 1
    assert stats["profit_factor"] == 3.0
    assert stats["scope"] == "epoch"


def test_live_bot_excludes_inherited_dry_run_trade_records():
    records = [
        {
            "trade_id": 7,
            "pair": "TRX/USDT",
            "profit_abs": -0.55,
            "orders": [{"order_id": "dry_run_buy_TRX/USDT_deadbeef"}],
        },
        {
            "trade_id": 8,
            "pair": "ETH/USDT",
            "profit_abs": 0.25,
            "orders": [{"order_id": "123456789"}],
        },
    ]

    exposure, issues = app._split_open_trade_records(records, is_dry_run=False)

    assert [trade["trade_id"] for trade in exposure] == [8]
    assert issues == [{
        "kind": "dry-run-record-in-live-db",
        "severity": "critical",
        "trade_id": 7,
        "pair": "TRX/USDT",
        "open_date": None,
        "open_timestamp": None,
        "reported_profit_pct": None,
        "reported_profit_abs": -0.55,
        "detail": "simulated entry record inherited by a live process; excluded from exposure and marked P&L",
    }]

    dry_exposure, dry_issues = app._split_open_trade_records(records, is_dry_run=True)
    assert dry_exposure == records
    assert dry_issues == []


def test_fleet_status_is_red_for_live_position_ledger_fault(monkeypatch):
    bot = {"key": "live-bot"}
    snapshot = {
        "reachable": True,
        "dry_run": False,
        "position_integrity": {"status": "critical"},
    }
    monkeypatch.setattr(app, "BOTS", [bot])
    monkeypatch.setattr(app, "_cache", {
        "bots": {"live-bot": snapshot},
        "last_reachable_at": {"live-bot": time.time()},
    })

    status = app._fleet_status()

    assert status["level"] == "red"
    assert status["position_faults"] == ["live-bot"]
    assert "position ledger fault" in status["summary"]


def test_trade_history_paginates_until_epoch_boundary(monkeypatch):
    epoch = 10_000
    pages = {
        0: [{"trade_id": 3, "close_timestamp": 13_000, "is_open": False},
            {"trade_id": 2, "close_timestamp": 12_000, "is_open": False}],
        2: [{"trade_id": 1, "close_timestamp": 11_000, "is_open": False},
            {"trade_id": 0, "close_timestamp": 9_000, "is_open": False}],
    }

    async def fake_get(_client, _url, path):
        query = parse_qs(urlsplit(path).query)
        assert query["order_by_id"] == ["false"]
        offset = int(query["offset"][0])
        return {
            "trades": pages[offset],
            "trades_count": len(pages[offset]),
            "total_trades": 4,
        }, None

    monkeypatch.setattr(app, "_get", fake_get)
    trades, complete, err = asyncio.run(app._fetch_epoch_trades(
        object(), {"url": "http://bot"}, epoch, page_size=2
    ))

    assert [trade["trade_id"] for trade in trades] == [3, 2, 1]
    assert complete is True
    assert err is None


def test_trade_history_uses_total_trades_not_page_count(monkeypatch):
    calls = []

    async def fake_get(_client, _url, path):
        query = parse_qs(urlsplit(path).query)
        offset = int(query["offset"][0])
        calls.append(offset)
        remaining = max(0, 250 - offset)
        size = min(100, remaining)
        rows = [
            {"trade_id": offset + index + 1, "close_timestamp": 20_000 - offset - index}
            for index in range(size)
        ]
        return {"trades": rows, "trades_count": size, "total_trades": 250}, None

    monkeypatch.setattr(app, "_get", fake_get)
    trades, complete, err = asyncio.run(app._fetch_epoch_trades(
        object(), {"url": "http://bot"}, 0, page_size=100
    ))

    assert calls == [0, 100, 200]
    assert len(trades) == 250
    assert complete is True
    assert err is None


def test_partial_history_never_replaces_last_complete_cache(monkeypatch):
    monkeypatch.setattr(app, "_trade_cache", {"bot": [{"trade_id": 7}]})

    retained, using_cache = app._retain_complete_history(
        "bot", [{"trade_id": 8}], complete=False
    )

    assert retained == [{"trade_id": 7}]
    assert using_cache is True
    assert app._trade_cache["bot"] == [{"trade_id": 7}]


def test_native_stop_requires_order_evidence_and_has_first_fill_state():
    bot = {"key": "hl-test", "venue": "hyperliquid"}
    assert app._native_stop_verification(bot, [], [])["status"] == "awaiting-first-fill"

    resting = [{"trade_id": 1, "open_timestamp": int((time.time() - 600) * 1000),
                "nr_of_successful_entries": 0, "orders": []}]
    assert app._native_stop_verification(bot, resting, [])["status"] == "awaiting-fill"

    old_fill = [{"trade_id": 2, "open_fill_timestamp": int((time.time() - 180) * 1000),
                 "nr_of_successful_entries": 1, "orders": []}]
    assert app._native_stop_verification(bot, old_fill, [])["status"] == "missing"

    with_stop = [{
        "trade_id": 3, "open_fill_timestamp": int((time.time() - 180) * 1000),
        "nr_of_successful_entries": 1,
        "orders": [{"ft_order_side": "stoploss", "status": "open", "is_open": True}],
    }]
    assert app._native_stop_verification(bot, with_stop, [])["status"] == "verified"

    cancelled = [{
        "trade_id": 4, "open_fill_timestamp": int((time.time() - 180) * 1000),
        "nr_of_successful_entries": 1,
        "orders": [{"ft_order_side": "stoploss", "status": "canceled", "is_open": False}],
    }]
    assert app._native_stop_verification(bot, cancelled, [])["status"] == "missing"


def test_native_stop_is_evaluated_for_every_filled_open_position():
    now_ms = int(time.time() * 1000)
    bot = {"key": "hl-multi", "venue": "hyperliquid"}
    protected = {
        "trade_id": 1, "pair": "BTC/USDC:USDC", "open_fill_timestamp": now_ms - 180_000,
        "nr_of_successful_entries": 1,
        "orders": [{"ft_order_side": "stoploss", "status": "open", "is_open": True}],
    }
    naked = {
        "trade_id": 2, "pair": "ETH/USDC:USDC", "open_fill_timestamp": now_ms - 180_000,
        "nr_of_successful_entries": 1, "orders": [],
    }

    result = app._native_stop_verification(bot, [protected, naked], [])

    assert result["status"] == "missing"
    assert result["counts"] == {
        "verified": 1, "awaiting-fill": 0, "awaiting-stop": 0, "missing": 1,
    }


def test_oi_readiness_exposes_dominant_gate_and_feed_age():
    now_ms = int(time.time() * 1000)
    payload = {
        "pair": "ETH/USDT",
        "last_analyzed_ts": now_ms // 1000,
        "data_stop_ts": now_ms,
        "columns": ["date", "oi_growth", "btc_trend", "enter_long", "oi_min_growth"],
        "data": [[now_ms, -0.013, 1, 0, 0.0]],
    }
    bot = {
        "key": "oi-trend",
        "entry_gate_label": "EMA20 reclaim + fresh OI ≥ 2% + BTC trend",
    }

    readiness = app._candle_readiness(bot, payload, "1h")

    assert readiness["healthy"] is True
    assert readiness["status"] == "blocked"
    assert readiness["label"] == "entry gate blocked"
    assert "needs 0.00%" in readiness["detail"]
    assert readiness["metrics"]["oi_growth"] == -0.013


def test_readiness_aggregates_every_watched_pair():
    now_ms = int(time.time() * 1000)
    bot = {"key": "oi-trend", "entry_gate_label": "OI gate"}

    def payload(pair, growth):
        return {
            "pair": pair, "last_analyzed_ts": now_ms // 1000, "data_stop_ts": now_ms,
            "columns": ["date", "oi_growth", "btc_trend", "enter_long", "oi_min_growth"],
            "data": [[now_ms, growth, 1, 0, 0.0]],
        }

    readiness = app._fleet_candle_readiness(
        bot, [payload("BTC/USDT", -0.01), payload("ETH/USDT", 0.03)], "1h"
    )

    assert readiness["pair_count"] == 2
    assert len(readiness["pairs"]) == 2
    assert readiness["label"] == "1/2 pairs clear OI/BTC gates"
    assert readiness["metrics"] == {"oi_growth_min": -0.01, "oi_growth_max": 0.03}


def test_receiver_counts_only_actionable_signal_kinds():
    now = time.time()
    ingress = {"ingress": [
        {"received_at": now, "kind": "chat", "final_action": "ignored"},
        {"received_at": now - 10, "kind": "open", "final_action": "skipped"},
        {"received_at": now - 20, "kind": "signal_update", "final_action": "updated"},
    ]}

    result = app._receiver_readiness(
        {"entry_gate_label": "external signal"}, {"ok": True}, ingress, None
    )

    assert result["signals_24h"] == 2
    assert result["last_action"] == "skipped"
    assert result["last_event_ts_ms"] > result["last_signal_ts_ms"]


def test_gate2_uses_epoch_metrics_only():
    baseline = {"annual_return_pct": 10, "profit_factor": 1.5, "max_dd_pct": 10}
    gate = app._gate2(
        {"all_pct": 1.0}, {"profit_factor": 1.4, "max_drawdown": 0.05}, 36.5, baseline
    )

    assert gate["profit"]["actual_pct"] == 1.0
    assert gate["pf"]["actual"] == 1.4
    assert gate["dd"]["actual_pct"] == 5.0


def test_every_bot_declares_epoch_version_and_gate_contract():
    for bot in app.BOTS:
        assert bot["epoch_start_ts_ms"] > 0
        assert bot["epoch_label"]
        assert bot["strategy_version"]
        assert bot["entry_gate_label"]


def test_oi_readiness_uses_reported_threshold_and_does_not_guess():
    now_ms = int(time.time() * 1000)
    payload = {
        'pair': 'BTC/USDT', 'last_analyzed_ts': now_ms,
        'columns': ['oi_growth', 'oi_min_growth', 'btc_trend'],
        'data': [[0.005, 0.0, 1]],
    }
    bot = {'key': 'oi-trend'}
    assert app._candle_readiness(bot, payload, '1h')['status'] == 'ready'
    payload['data'][0][1] = 0.02
    assert app._candle_readiness(bot, payload, '1h')['status'] == 'blocked'
    payload['data'][0][1] = None
    assert app._candle_readiness(bot, payload, '1h')['label'] == 'OI threshold unavailable'


def test_entry_window_reports_vetoes_only_for_complete_fresh_coverage():
    bot = {"key": "keltner"}
    payload = {"columns": ["entry_candidate", "enter_long"],
               "last_analyzed_ts": int(time.time() * 1000), "data": [[1, None], [0, None]]}
    def read(other):
        return app._fleet_candle_readiness(bot, [payload, other], "1h")

    assert "2 blocked at BTC gate" in read(payload)["detail"]
    assert read(dict(payload, data=[[1, 1]]))["entry_window"] == {
        "bars": 3, "candidates": 2, "signals": 1}
    for other in (None, dict(payload, data=[]), dict(payload, data=[[None, None]]),
                  dict(payload, last_analyzed_ts=1), dict(payload, columns=["enter_long"])):
        assert read(other)["entry_window"] is None


def test_execution_days_keep_utc_boundaries_and_unknown_profit():
    day = 86_400_000
    now = 100 * day + 500
    trades = [{"close_timestamp": ts, "profit_abs": pnl} for ts, pnl in
              [(10 * day, 20), (11 * day, 2), (now - 501, -3), (now, -1), (now, 4)]]
    daily = app._execution_days(trades, now)
    assert set(daily) == {"11", "99", "100"}
    assert daily["100"] == {"count": 2, "wins": 1, "profit": 4, "loss": 1}
    assert app._execution_days([], now) == {}
    assert app._execution_days([{"close_timestamp": now, "profit_abs": None}], now) is None


def test_prospective_paper_heartbeat_is_distinct_from_market_poll(tmp_path, monkeypatch):
    import json

    path = tmp_path / "status.json"
    assert app._krw_paper(path) is None
    now = 1_800_000_000_000
    monkeypatch.setattr(app.time, "time", lambda: now / 1000)
    def read(**changes):
        state = dict(mode="paper", at=now, epoch=now-86400000, market_at=now-5000,
                     equity=1, pending=1, closed=0, unavailable=0, skipped=0, private="excluded")
        path.write_text(json.dumps({**state, **changes}))
        return app._krw_paper(path)
    assert read()["return_pct"] is None
    assert "private" not in read()
    assert read(mode="live") is None
    assert read(equity=float("nan")) is None
    assert read(at=now-130000, market_at=now-140000)["status"] == "engine stale"
    assert read(market_at=now-610000)["status"] == "market feed stale"
    assert read(equity=1.034, closed=2)["return_pct"] == 3.4
