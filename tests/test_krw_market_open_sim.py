import pytest

import uff_fakes as f
import market_open_sim as sim


def sample(start, closing=100):
    bars = {t: (100, 101) for t in range(start, start + sim.DAY, sim.MIN)}
    bars[start + sim.DAY] = (closing, closing)
    rates = [{"fundingTime": start + h * f.H, "markPrice": "100", "fundingRate": ".001"}
             for h in (4, 12, 20)]
    return bars, rates


def test_snapshot_clock_no_backdating_or_duplicate():
    t = f.T0
    market = dict(market="KRW-X", token="X", first_seen_ms=t, prev_obs_ms=t - 5 * sim.MIN)
    item = {"title": "토큰(X), 코인(Y) 신규 거래지원 안내", "received_at": sim.uc.iso(t - f.H),
            "detected_ms": t - sim.MIN, "class": {"kind": "unclassified"}}
    assert list(sim.candidates([market, market], [item, item])) == [
        ("X", (t // sim.MIN + 2) * sim.MIN)]
    other = dict(item, title=item["title"] + " (BTC, USDT 마켓)")
    assert not list(sim.candidates([market], [other]))
    excluded = {**item, "class": {"krw": {"X": False, "Y": True}}}
    assert not list(sim.candidates([market], [excluded, dict(item, detected_ms=t)]))
    assert not list(sim.candidates([dict(market, prev_obs_ms=t-f.H)], [item]))


def test_short_settlement_gap_stop_and_incomplete_data():
    bars, rates = sample(0, 90)
    end, net, reason = sim.short(0, bars, rates, 0)
    assert (end, reason) == (sim.DAY, "time")
    assert net == pytest.approx((10 + .3 - .095) / 100)
    assert sim.short(0, bars, rates[1:], 0) is None
    bars[sim.MIN] = (110, 112)
    assert sim.short(0, bars, rates, 0) == (sim.MIN, pytest.approx(-.10105), "stop")
    del bars[0]
    with pytest.raises(ValueError, match="incomplete"):
        sim.replay([(0, (bars, rates))], 0, True)


def test_capacity_and_settled_compounding():
    events = [(0, sample(0, 90))] * 3 + [(2*sim.DAY, sample(2*sim.DAY, 90))]
    fixed = sim.replay(events, 0, False)
    dynamic = sim.replay(events, 0, True)
    assert fixed["closed"] == 3 and fixed["outcomes"]["capacity"] == 1
    assert dynamic["net_pct"] > fixed["net_pct"]
    assert sim.replay([(0, None)], 0, True)["net_pct"] is None


def test_paper_persists_admission_and_reinvests_only_after_settlement(tmp_path):
    import market_open_paper as paper

    path = tmp_path / "paper.jsonl"
    ledger = sim.ul.Ledger(path)
    signals = [("AAA", 1000), ("BBB", 1000), ("CCC", 1000)]
    assert paper.tick(ledger, signals, lambda: 500)["pending"] == 2
    restarted = sim.ul.Ledger(path)
    assert paper.tick(restarted, signals, lambda: 2000)["pending"] == 2
    later = sim.DAY + 2 * sim.MIN
    status = paper.tick(restarted, signals + [("DDD", later + 2000), ("EEE", later)],
                        lambda: later, lambda token, t: sample(t, 90))
    assert status["closed"] == 2 and status["pending"] == 1
    assert restarted.get("decision:DDD")["stake"] == .25 * status["equity"] > .25
    assert restarted.get("decision:EEE")["reason"] == "late"
    assert restarted.get("decision:CCC")["reason"] == "capacity"


def test_hl_feed_replays_prospectively_and_survives_restart(tmp_path):
    from market_open_feed import snapshot

    path = tmp_path / "events.jsonl"
    ledger = sim.ul.Ledger(path)
    start = 20 * sim.MIN
    pair = "AAA/USDC:USDC"
    events = [("AAA", start)]
    assert not snapshot(ledger, events, 1, 1)["starts"]
    early = snapshot(ledger, events, start-20000, start-30000)
    assert early["starts"] == {pair: start}
    reopened = sim.ul.Ledger(path)
    assert snapshot(reopened, events, start, start)["observed"] == {pair: start-20000}
    assert not snapshot(reopened, events, start+30000, start)["starts"]
    assert not snapshot(reopened, events, start, 1)["starts"]
    assert not snapshot(sim.ul.Ledger(tmp_path / "fresh"), events, start, start)["starts"]


def test_hl_candidate_emits_only_the_preceding_closed_candle(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    import pandas as pd
    from test_upbit_fade_live_bot import _stubs, FT
    import importlib.util

    config = json.loads((FT / "user_data/configs/KRWMarketOpenV1.json").read_text())
    with _stubs():
        spec = importlib.util.spec_from_file_location(
            "krw_test", FT / "user_data/strategies/KRWMarketOpenV1.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    # The pinned RemotePairList removes the entire file:/// prefix.
    assert config["pairlists"][0]["pairlist_url"].removeprefix("file:///") == str(mod.FEED)
    assert config["dry_run"] and not config["force_entry_enable"]
    assert ".dryrun." in config["db_url"]
    obj = mod.KRWMarketOpenV1()
    obj.config = config
    obj.order_types = config["order_types"]
    obj.bot_start()
    assert obj.stoploss == -.06 and obj.minimal_roi["1440"] == -1
    pair = "XYZ/USDC:USDC"
    feed = tmp_path / "entries.json"
    monkeypatch.setattr(mod, "FEED", feed)
    start = 1_800_000_000_000
    snapshot = dict(epoch=start-300000, at=start, pairs=[pair],
                    starts={pair: start}, observed={pair: start-60000})
    feed.write_text(json.dumps(snapshot))
    t = pd.Timestamp(start, unit="ms", tz="UTC")
    frame = pd.DataFrame({"date": pd.date_range(end=t, periods=3, freq="min"), "volume": 1})
    data = obj.populate_entry_trend(frame, {"pair": pair})
    assert data.enter_short.tolist() == [0, 1, 0]
    tag = data.enter_tag.iloc[1]
    prior = []
    mod.Trade = SimpleNamespace(get_trades_proxy=lambda **_: prior)

    def accept(now=t, side="short"):
        return obj.confirm_trade_entry(pair, "market", 1, 1, "GTC", now, tag, side)

    assert accept() and not accept(side="long")
    assert not accept(t - pd.Timedelta(seconds=1))
    assert not accept(t + pd.Timedelta(seconds=30))
    prior.append(object())
    assert not accept()
    prior.clear()
    feed.write_text(json.dumps(dict(snapshot, at=start-31000)))
    assert not accept()
    feed.write_text("invalid")
    assert not accept()
    assert not obj.populate_entry_trend(data, {"pair": pair}).enter_short.any()
    obj.config["dry_run"] = False
    with pytest.raises(RuntimeError):
        obj.bot_start()
    assert not obj._ready
    config.update(initial_state="stopped", runmode="live", cancel_open_orders_on_exit=False,
                  db_url=config["db_url"].replace(".dryrun.", ".live."))
    config["order_types"]["stoploss_on_exchange"] = True
    api = dict.fromkeys(("public", "private"), "http://hl-gateway:8080/killers")
    config["exchange"]["ccxt_config"]["urls"] = {"api": api}
    feed.write_text(json.dumps(snapshot))
    obj.bot_start()
    assert accept()
    for amount in (51, 0, float("nan"), float("inf")):
        assert not obj.confirm_trade_entry(pair, "market", amount, 1, "GTC", t, tag, "short")
    for field, value in dict(initial_state="running", runmode="dry_run", stake_amount=51,
                             force_entry_enable=True, max_open_trades=3,
                             cancel_open_orders_on_exit=True).items():
        obj.config = dict(config, **{field: value})
        with pytest.raises(RuntimeError):
            obj.bot_start()
        assert not accept()
    obj.config = config
    api["private"] = "https://example.invalid"
    with pytest.raises(RuntimeError):
        obj.bot_start()


def test_krw_overlay_preflight(tmp_path):
    import subprocess
    import yaml
    from test_upbit_fade_live_bot import FT
    services = yaml.safe_load((FT / "docker-compose.krw.yml").read_text())["services"]
    bot = services["ft-krw-open"]
    assert bot["environment"]["FREQTRADE__DRY_RUN"] == "${KRW_OPEN_DRY_RUN:-true}"
    assert bot["environment"]["FREQTRADE__INITIAL_STATE"] == "stopped"
    assert "ports" not in bot
    for name in ("ft-dashboard", "metrics-exporter"):
        assert services[name]["environment"]["KRW_OPEN_ENABLED"] == "true"
    script = bot["entrypoint"][-1].replace("$$", "$").replace("/var/lib/krw-open", str(tmp_path))
    script = script.split("python /freqtrade")[0] + 'echo "$FREQTRADE__DB_URL $FREQTRADE__ORDER_TYPES__STOPLOSS_ON_EXCHANGE"'
    def run(stage, dry):
        return subprocess.run(["/bin/sh", "-ec", script], capture_output=True, text=True,
                              env={"PAPER_ARCHIVE_STAGE": stage, "FREQTRADE__DRY_RUN": dry})
    assert run("all", "false").returncode == 66
    (tmp_path / "entries.json").write_text("{}")
    assert run("quant", "false").returncode == 64
    assert run("all", "maybe").returncode == 64
    assert ".dryrun.KRWMarketOpenV1.sqlite false" in run("all", "true").stdout
    assert ".live.KRWMarketOpenV1.sqlite true" in run("all", "false").stdout


def test_krw_feed_readable_across_container_uids(tmp_path, monkeypatch):
    import market_open_feed as feed
    monkeypatch.setattr(feed, "ROOT", tmp_path)
    feed.publish({"at": 1})
    feed.publish({"at": 2})
    target = tmp_path / "public/entries.json"
    assert target.read_text() == '{"at": 2}'
    assert target.stat().st_mode & 0o777 == 0o644
    assert target.parent.stat().st_mode & 0o777 == 0o755
