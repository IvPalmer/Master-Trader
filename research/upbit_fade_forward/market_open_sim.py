"""#292. KRW market-open short, isolated historical simulation. Public GETs only."""
import json
import math
import re
import time
from statistics import median
from collections import Counter

import uff_common as uc
import uff_ledger as ul
import uff_venues as uv
import nes_classify as nc
import nes_util as nu

MIN = 60_000
DAY = 1440 * MIN
FEE = .0005


def candidates(markets, notices):
    """A title is a lead. Only the later KRW snapshot starts this separate clock."""
    used = set()
    for market in sorted(markets, key=lambda m: (m["first_seen_ms"], m["token"])):
        token, seen = market["token"], market["first_seen_ms"]
        if (token in used or not re.fullmatch("[A-Z0-9]{1,15}", token)
                or market["market"] != "KRW-" + token
                or not 0 < seen - market["prev_obs_ms"] <= 10 * MIN):
            continue
        for notice in notices:
            observed = max(uc.ms(notice["received_at"]), notice["detected_ms"])
            title = notice["title"]
            if (seen - 6 * 60 * MIN <= observed < seen
                    and any(m in title for m in nc.ADDITION_MARKERS)
                    and not any(w in title for w in nc.EXCLUDE_WORDS)
                    and ("마켓" not in title or nc._has_krw(title))
                    and token in (nc._upbit_tokens(title) or ())
                    and notice["class"].get("krw", {}).get(token) is not False):
                used.add(token)
                yield token, (seen // MIN + 2) * MIN
                break


def public_data(token, start):
    def read(endpoint, end):
        url = ("https://fapi.binance.com/fapi/v1/" + endpoint +
               "&symbol=" + token + "USDT&startTime=%d&endTime=%d" % (start, end))
        time.sleep(.25)
        resp = uv.bounded_fetch(nu.Req("GET", url))
        if resp.status == 400 and json.loads(resp.body).get("code") == -1121:
            return None
        if resp.status != 200:
            raise RuntimeError("public data HTTP %s" % resp.status)
        return json.loads(resp.body)

    candles = read("klines?interval=1m&limit=1500", start + DAY)
    if not candles:
        return None
    return {int(c[0]): (float(c[1]), float(c[2])) for c in candles}, read(
        "fundingRate?limit=100", start + DAY)


def short(start, bars, rates, slip):
    """Fill at next scheduled open; on a stop use the worse of gap open and stop."""
    if start not in bars or not rates:
        return None
    entry = bars[start][0] * (1 - slip)
    stop = entry * 1.06
    for stamp in range(start, start + DAY + 1, MIN):
        if stamp not in bars:
            return None
        opening, high = bars[stamp]
        if not (0 < opening <= high and math.isfinite(high)):
            return None
        if stamp == start + DAY:
            price, reason = opening, "time"
            break
        if high >= stop:
            price, reason = max(stop, opening), "stop"
            break
    exit_price = price * (1 + slip)
    # Positive funding is paid to shorts. Do not credit a settlement at admission.
    funding = 0.
    times = [int(r["fundingTime"]) for r in rates]
    if times != sorted(set(times)) or any(b - a > 8 * 60 * MIN + MIN
                                          for a, b in zip([start] + times, times + [start + DAY])):
        return None
    for r in rates:
        if start < int(r["fundingTime"]) <= stamp:
            mark, rate = float(r["markPrice"]), float(r["fundingRate"])
            if not (mark > 0 and math.isfinite(mark) and math.isfinite(rate)):
                return None
            funding += mark * rate
    net = (entry - exit_price + funding - FEE * (entry + exit_price)) / entry
    return stamp, net, reason


def replay(events, slip, compound):
    equity = peak = 1.
    drawdown = 0.
    positions = []
    outcomes = Counter()
    returns = []

    def settle(before):
        nonlocal equity, drawdown, peak
        while positions and positions[0][0] < before:
            stamp = positions[0][0]
            while positions and positions[0][0] == stamp:
                equity += positions.pop(0)[1]
            peak = max(peak, equity)
            drawdown = max(drawdown, 1 - equity / peak)

    for start, data in events:
        settle(start)
        if data is None:
            outcomes["no_contract_data"] += 1
            continue
        stake = .25 * (equity if compound else 1.)
        if len(positions) >= 2 or stake + sum(p[2] for p in positions) > equity:
            outcomes["capacity"] += 1
            continue
        result = short(start, *data, slip)
        if result is None:
            raise ValueError("incomplete candle or funding evidence; cannot settle portfolio")
        end, net, reason = result
        positions.append((end, stake * net, stake))
        positions.sort()
        returns.append(net)
        outcomes[reason] += 1
    settle(math.inf)
    return dict(median_trade_pct=round(100 * median(returns), 3) if returns else None,
                best_pct=round(100 * max(returns), 3) if returns else None,
                worst_pct=round(100 * min(returns), 3) if returns else None,
                closed=len(returns), wins=sum(v > 0 for v in returns), outcomes=dict(outcomes),
                net_pct=round(100 * (equity - 1), 3) if returns else None,
                realized_dd_pct=round(100 * drawdown, 3) if returns else None)


def inputs():
    markets = ul.Ledger(uc.DATA_DIR / "upbit_markets.jsonl")
    notices = ul.Ledger(uc.DATA_DIR / "ledger.jsonl")
    if markets.skipped or notices.skipped or not markets.kind("market_poll") or not notices.kind("seen"):
        raise ValueError("incomplete input ledgers")
    return markets, notices


def main():
    markets, notices = inputs()
    now = int(time.time() * 1000)
    signals = list(candidates(markets.kind("new_market"), notices.kind("seen")))
    events = [(t, public_data(token, t)) for token, t in signals if t + DAY + MIN <= now]
    compound = replay(events, .0015, True)
    resolved = [i for i, (_, data) in enumerate(events) if data is not None]
    # Remove one contract event at a time, recalculating admission and sizing.
    leave_one_out = [replay(events[:i] + events[i+1:], .0015, True)["net_pct"]
                     for i in resolved] if len(resolved) > 1 else []
    print(json.dumps({"mode": "historical simulation", "observations": len(markets.kind("new_market")),
                      "signals": len(signals), "pending": len(signals) - len(events),
                      "fixed": replay(events, .0015, False),
                      "compound": compound,
                      "worst_leave_one_out_pct": min(leave_one_out, default=None),
                      "stress": replay(events, .005, True)}, indent=2))


if __name__ == "__main__":
    main()
