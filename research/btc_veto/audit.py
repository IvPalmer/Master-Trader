"""Offline BTC gate audit. Event returns are not fills or a portfolio backtest."""
from collections import Counter, defaultdict
import json
from math import isfinite
from pathlib import Path
from statistics import mean
import sys

HOUR = 3_600_000


def reasons(bot, rows, i, rates):
    """Reconstruct the decision with information available at the candle only."""
    row = rows[i]
    t = row["__date_ts"]
    close = row["btc_usdt_close_1h"]
    sma = row["btc_usdt_sma50_1h"]
    if not all(x and isfinite(x) and x > 0 for x in (close, sma)):
        return {"missing"}
    blocked = set()
    if close <= sma:
        blocked.add("sma50")
    if bot == "k":
        return blocked
    history = [v for ts, v in rates if ts <= t]
    if (i < 720 or len(history) < 10 or
            t - max(ts for ts, _ in rates if ts <= t) > 24 * HOUR):
        return {"missing"}
    old = rows[i - 720]["btc_usdt_close_1h"]
    prior = rows[i - 24]["btc_usdt_sma50_1h"]
    slow = row["btc_usdt_sma200_1h"]
    if not all(x and isfinite(x) and x > 0 for x in (old, prior, slow)):
        return {"missing"}
    if close <= slow:
        blocked.add("sma200")
    if sma <= prior:
        blocked.add("slope")
    if close < old and mean(history[-90:]) > 0:
        blocked.add("regime")
    return blocked


def outcome(path, start, hours, stop, side_bps):
    """Next minute open to fixed horizon, with a stop and adverse opening gaps."""
    count = hours * 60
    if len(path) < count:
        return None
    entry = path[0][1]
    if not isfinite(entry) or entry <= 0:
        raise ValueError("invalid open")
    floor = entry * (1 - stop)
    exit_price = None
    for j, (ts, op, low, close, *_) in enumerate(path[:count]):
        if ts != start + j * 60000:
            return None
        if not all(isfinite(x) and x > 0 for x in (op, low, close)) or low > min(op, close):
            raise ValueError("invalid minute")
        if exit_price is None and low <= floor:
            exit_price = min(op, floor)
    fee = side_bps / 10000
    return 100 * ((exit_price or close) / entry * (1 - fee) / (1 + fee) - 1)


def tiered(path, start, hours, bps):
    """Keltner sensitivity through 24h. Old stop, ROI, then new trailing floor."""
    if hours > 24:
        raise ValueError("unsupported horizon")
    raw = outcome(path, start, hours, .06, bps)
    if raw is None:
        return None
    entry = path[0][1]
    net = (1 - bps / 10000) / (1 + bps / 10000)
    floor = .94 * entry
    for j, (_, op, low, close, high) in enumerate(path[:hours * 60]):
        if not isfinite(high) or high < max(op, close):
            raise ValueError("invalid high")
        roi = .10 if j < 360 else .07 if j < 720 else .04
        if low <= floor:
            return (min(op, floor) / entry * net - 1) * 100
        if high * net >= entry * (1 + roi):
            return roi * 100
        if high * net > entry * 1.05:
            floor = max(floor, high * .97)
            if low <= floor:
                return (floor / entry * net - 1) * 100
    return raw


def capacity(events, hours, bps, reverse=False, use_tiers=False):
    """Keltner sensitivity. Reserve a slot to horizon even after an early stop."""
    reserved = {}
    stops = []
    accepted = []
    # Sort symbol ties before sorting by timestamp. No outcome-based priority.
    ordered = sorted(events, key=lambda e: e[1], reverse=reverse)
    for start, symbol, path in sorted(ordered, key=lambda e: e[0]):
        if sum(t > start for t in reserved.values()) >= 2:
            continue
        if symbol in reserved and reserved[symbol] + 2 * HOUR > start:
            continue
        if any(t <= start < t + 24 * HOUR and
               any(t - 72 * HOUR < prev <= t for prev in stops[:i])
               for i, t in enumerate(stops)):
            continue
        result = (tiered(path, start, hours, bps) if use_tiers else
                  outcome(path, start, hours, .06, bps))
        if result is None:
            continue
        reserved[symbol] = start + hours * HOUR
        accepted.append(result)
        for ts, _, low, *_ in path[:hours * 60]:
            if low <= path[0][1] * .94:
                stops.append(ts + 60000)
                stops.sort()
                break
    return accepted


def audit(bot, pairs, rates, paths):
    warmup = 720 if bot == "ff" else 200
    rates = sorted(rates)
    if any(t1 >= t2 for (t1, _), (t2, _) in zip(rates, rates[1:])) or any(
            not isfinite(rate) for _, rate in rates):
        raise ValueError("invalid funding series")
    vetoes = Counter()
    recent = Counter()
    recent_events = []
    gate_hours = {}
    policies = {"current": [], "no_gate": []}
    if not pairs or len({rows[-1]["__date_ts"] for rows in pairs.values() if rows}) != 1:
        raise ValueError("inconsistent snapshot")
    groups = defaultdict(list)
    for symbol, rows in pairs.items():
        if len(rows) <= warmup or any(b["__date_ts"] - a["__date_ts"] != HOUR
                                      for a, b in zip(rows, rows[1:])):
            raise ValueError("insufficient or discontinuous hourly history")
        for i, row in enumerate(rows):
            if i < warmup:
                continue
            if row["btc_gate"] not in (0, 1) or row["entry_candidate"] not in (0, 1):
                raise ValueError("invalid decision")
            if gate_hours.setdefault(row["__date_ts"], row["btc_gate"]) != row["btc_gate"]:
                raise ValueError("inconsistent BTC gate across pairs")
            if row["entry_candidate"] != 1:
                continue
            why = reasons(bot, rows, i, rates)
            if row["btc_gate"] != int(not why) or bool(row["enter_long"]) != (not why):
                raise ValueError("reconstruction disagrees with strategy")
            vetoes.update(why)
            if i >= len(rows) - 50:
                recent.update(why)
            if "missing" in why:
                continue
            start = row["__date_ts"] + HOUR
            path = paths.get((symbol, start), [])
            if path and i + 1 < len(rows) and path[0][1] != rows[i+1]["open"]:
                raise ValueError("minute and hourly open disagree")
            event = (start, path)
            if bot == "k":
                policies["no_gate"].append((start, symbol, path))
                if not why:
                    policies["current"].append((start, symbol, path))
            if i >= len(rows) - 50 and why:
                recent_events.append(event)
            if not why:
                groups["current"].append(event)
            else:
                groups["extra_no_gate"].append(event)
                if "sma50" not in why:
                    groups["extra_sma50_only"].append(event)
                if why == {"regime"}:
                    groups["extra_remove_regime"].append(event)
    if bot == "k":
        for policy, events in policies.items():
            for cost in (15, 30):
                for reverse in (False, True):
                    vals = capacity(events, 24, cost, reverse, use_tiers=True)
                    print("tiered", policy, cost, "reverse", reverse, "n", len(vals),
                          "mean%", round(mean(vals), 3) if vals else None,
                          "ex_best%", round(mean(sorted(vals)[:-1]), 3) if len(vals) > 1 else None)
            for hours in (6, 24):
                for reverse in (False, True):
                    results = capacity(events, hours, 15, reverse)
                    print("slots", policy, hours, "reverse", reverse, "n", len(results),
                          "mean%", round(mean(results), 3) if results else None,
                          "ex_best%", round(mean(sorted(results)[:-1]), 3) if len(results) > 1 else None)
    print(bot, "gate open hours", sum(gate_hours.values()), "/", len(gate_hours))
    print(bot, "last 50 vetoes", dict(recent))
    groups["recent_veto"] = recent_events
    print(bot, "overlapping vetoes", dict(vetoes))
    for name in ("recent_veto", "current", "extra_remove_regime", "extra_sma50_only", "extra_no_gate"):
        events = groups[name]
        if not events:
            print(name, 0)
            continue
        for hours in (6, 24):
            for bps in (15, 30):
                by_hour = defaultdict(list)
                for start, path in events:
                    result = outcome(path, start, hours, .045 if bot == "ff" else .06, bps)
                    if result is not None:
                        by_hour[start].append(result)
                values = [v for group in by_hour.values() for v in group]
                print(name, hours, bps, len(values), "/", len(events), "hours", len(by_hour),
                      "wins", sum(v > 0 for v in values), "mean%", round(mean(values), 3) if values else None,
                      "hour-weighted%", round(mean(map(mean, by_hour.values())), 3) if values else None)


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    rates = json.loads((folder / "rates.json").read_text())
    paths = {}
    with (folder / "paths.jsonl").open() as f:
        for line in f:
            symbol, start, path = json.loads(line)
            paths[symbol, start] = path
    for bot in ("ff", "k"):
        audit(bot, json.loads((folder / (bot + ".json")).read_text()), rates, paths)
