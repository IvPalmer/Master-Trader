import pytest
from research.btc_veto.audit import HOUR, audit, outcome, reasons


def snapshot():
    rows = [dict(__date_ts=i * HOUR, btc_usdt_close_1h=100, btc_usdt_sma50_1h=90,
                 btc_usdt_sma200_1h=80, entry_candidate=0, enter_long=None,
                 btc_gate=0) for i in range(721)]
    rows[0]["btc_usdt_close_1h"] = 110
    rows[-1].update(btc_usdt_sma50_1h=95, entry_candidate=1)
    return rows, [(i * HOUR, .001) for i in range(8, 721, 8)]


def test_regime_uses_no_future_rates_and_ignores_old_events():
    rows, rates = snapshot()
    assert reasons("ff", rows, 720, [(0, -1)] + rates + [(721 * HOUR, -1)]) == {"regime"}
    assert reasons("ff", rows, 720, rates[:-4]) == {"missing"}
    assert reasons("ff", rows, 719, rates) == {"missing"}
    assert reasons("k", rows, 720, []) == set()


def test_veto_overlap_and_reconstruction_guard(capsys):
    rows, rates = snapshot()
    rows[-1]["btc_usdt_close_1h"] = 80
    assert reasons("ff", rows, 720, rates) == {"sma50", "sma200", "regime"}
    audit("ff", {"X": rows}, rates, {})
    output = capsys.readouterr().out
    assert "extra_remove_regime 0" in output
    assert "extra_no_gate 6 15 0 / 1" in output
    rows[-1]["btc_gate"] = 1
    with pytest.raises(ValueError, match="disagrees"):
        audit("ff", {"X": rows}, rates, {})


def test_minute_stop_gap_cost_and_censoring():
    path = [[i * 60_000, 100, 99, 101] for i in range(60)]
    assert outcome(path, 0, 1, .045, 15) == pytest.approx(100 * (1.01 * .9985 / 1.0015 - 1))
    path[3][2] = 94
    assert outcome(path, 0, 1, .045, 0) == pytest.approx(-4.5)
    path[3][1] = 94
    assert outcome(path, 0, 1, .045, 0) == pytest.approx(-6)
    assert outcome(path, 0, 2, .045, 0) is None
    assert outcome(path, 60_000, 1, .045, 0) is None
    path[-1][0] += 60_000
    assert outcome(path, 0, 1, .045, 0) is None


def test_no_missing_values_or_time_gaps_treated_as_market_veto():
    rows, rates = snapshot()
    rows[-1]["btc_usdt_close_1h"] = None
    assert reasons("ff", rows, 720, rates) == {"missing"}
    rows[-1]["__date_ts"] += HOUR
    with pytest.raises(ValueError, match="discontinuous"):
        audit("ff", {"X": rows}, rates, {})


def test_collection_deduplicates_and_excludes_warmup(tmp_path, monkeypatch):
    import json
    from research.btc_veto import collect
    rows, rates = snapshot()
    rows[12]["entry_candidate"] = 1
    monkeypatch.setattr(collect.time, "time", lambda: 721 * 3600)
    monkeypatch.setattr(collect, "capture", lambda _, code: rates if code == collect.RATES
                        else {"XUSDT": rows})
    monkeypatch.setattr(collect, "minutes", lambda *args: [])
    folder = tmp_path / "snapshot"
    collect.collect(folder)
    assert json.loads((folder / "paths.jsonl").read_text()) == ["XUSDT", 721 * HOUR, []]
    with pytest.raises(FileExistsError):
        collect.collect(folder)


def test_disagreeing_gate_across_pairs():
    rows, rates = snapshot()
    with pytest.raises(ValueError, match="across pairs"):
        audit("ff", {"A": rows, "B": rows[:-1] + [dict(rows[-1], btc_gate=1)]}, rates, {})


def test_capacity_ties_cooldown_and_guard():
    from research.btc_veto.audit import capacity

    def event(hour, symbol, price):
        return (hour * HOUR, symbol, [
            [hour * HOUR + i * 60000, 100, min(99, price), price] for i in range(60)])

    initial = [event(0, "A", 93), event(0, "B", 93), event(0, "C", 104)]
    results = capacity(initial + [event(4, "D", 102), event(25, "E", 101)], 1, 0)
    assert results == pytest.approx([-6, -6, 1])
    assert capacity(initial, 1, 0, True) == pytest.approx([4, -6])
    assert capacity([event(t, "X", 102) for t in (0, 1, 2, 3)], 1, 0) == pytest.approx([2, 2])


def test_tiered_stop_precedence_trail_and_roi():
    from research.btc_veto.audit import tiered
    path = [[i * 60000, 100, 99, 100, 101] for i in range(1440)]
    path[720][-1] = 105
    assert tiered(path, 0, 24, 15) == pytest.approx(4)
    path[0][-1] = 106
    assert tiered(path, 0, 24, 0) == pytest.approx(2.82)
    path[0][-1] = 111
    assert tiered(path, 0, 24, 0) == pytest.approx(10)
    path[0][2] = 93
    assert tiered(path, 0, 24, 0) == pytest.approx(-6)
