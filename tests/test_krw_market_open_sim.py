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
