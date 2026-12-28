"""Offline sizing attribution on one complete, flat, single-entry bot epoch.

Pipe a Freqtrade /trades JSON page to stdin. Returns use close_profit as reported
(including its costs). Both arms start at 1 with identical initial exposure.
No exchange rounding, slippage change, MTM or external flows are modeled.
"""
import json
import math
import sys
from collections import defaultdict


def compare(page, fraction):
    trades = page["trades"]
    if not trades or len(trades) != page["total_trades"] or not 0 < fraction <= 1:
        raise ValueError("need one complete nonempty page and fraction in (0, 1]")
    opens, closes, returns = defaultdict(list), defaultdict(list), {}
    for trade in trades:
        key = trade["trade_id"]
        start, end = trade["open_timestamp"], trade["close_timestamp"]
        if (trade["is_open"] or not start or not end or start >= end or key in returns
                or trade["nr_of_successful_entries"] != 1 or trade["nr_of_successful_exits"] > 1):
            raise ValueError("need unique closed trades without scale-ins or partial exits")
        change = trade["close_profit"]
        if not isinstance(change, (float, int)) or not math.isfinite(change) or change < -1:
            raise ValueError("invalid return")
        returns[key] = change
        opens[start].append(key)
        closes[end].append(key)

    def replay(compound):
        equity = peak = 1.0
        drawdown = 0.0
        locked = {}
        for stamp in sorted(opens.keys() | closes.keys()):
            # Freeze stake at entry. Only settlements strictly before this instant
            # are available for sizing or funding a new batch of positions.
            stake = fraction * (equity if compound else 1)
            if opens[stamp] and sum(locked.values()) + stake * len(opens[stamp]) > equity + 1e-12:
                raise ValueError("overlapping stakes exceed available equity")
            locked.update(dict.fromkeys(opens[stamp], stake))
            equity += sum(locked.pop(k) * returns[k] for k in closes[stamp])
            peak = max(peak, equity)
            drawdown = max(drawdown, 1 - equity / peak)
        return {"return": equity - 1, "realized_max_drawdown": drawdown}

    return {"trades": len(trades), "fraction": fraction,
            "fixed": replay(False), "proportional": replay(True)}


if __name__ == "__main__":
    print(json.dumps(compare(json.load(sys.stdin), float(sys.argv[1])), indent=2))
