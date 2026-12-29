"""Prospective KRW event feed. Never consume hypothetical fills or wallet results."""
import json
import time
from pathlib import Path

import market_open_sim as sim
from upbit_fade_forward import writer_lock

ROOT = Path.home() / ".local/state/master-trader/krw-open-hl"


def snapshot(book, signals, now, market_at):
    if book.skipped:
        raise ValueError("invalid event journal")
    book.append(dict(kind="epoch", rid="epoch", at=now))
    epoch = book.get("epoch")["at"]
    starts, observed = {}, {}
    if 0 <= now - market_at <= 10 * sim.MIN:
        for token, start in signals:
            if start - 2 * sim.MIN < epoch or now >= start + 30_000:
                continue
            pair = f"{token}/USDC:USDC"
            rid = "first:" + token
            if start - 2 * sim.MIN <= now < start:
                book.append(dict(kind="first", rid=rid, at=now, start=start))
            row = book.get(rid)
            if row and row["start"] == start:
                starts[pair], observed[pair] = start, row["at"]
    # An idle pair keeps RemotePairList nonempty and never signals without a start.
    return dict(epoch=epoch, at=now, starts=starts, observed=observed,
                pairs=sorted(set(starts) | {"BTC/USDC:USDC"}), refresh_period=10)


def run():
    ROOT.mkdir(parents=True, exist_ok=True)
    with writer_lock(ROOT):
        book = sim.ul.Ledger(ROOT / "events.jsonl")
        sources = [sim.uc.DATA_DIR / name for name in ("ledger.jsonl", "upbit_markets.jsonl")]
        previous = None
        while True:
            version = tuple(p.stat().st_mtime_ns for p in sources)
            if version != previous:
                markets, notices = sim.inputs()
                signals = list(sim.candidates(markets.kind("new_market"), notices.kind("seen")))
                market_at = markets.kind("market_poll")[-1]["obs_ms"]
                previous = version
            data = snapshot(book, signals, time.time_ns() // 1_000_000, market_at)
            sim.nu.write_atomic(ROOT / "public/entries.json", json.dumps(data).encode())
            time.sleep(5)


if __name__ == "__main__":
    run()
