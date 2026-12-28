"""Prospective #292 paper engine. Its journal is never an input to the live pilot."""
import json
import time
from pathlib import Path

import market_open_sim as sim
from upbit_fade_forward import writer_lock

ROOT = Path.home() / ".local/state/master-trader/krw-open-paper"


def clock():
    return time.time_ns() // 1_000_000


def tick(book, signals, now=clock, fetch=sim.public_data):
    """Commit before the simulated open. Capital stays reserved until 24h evidence settles."""
    if book.skipped:
        raise ValueError("unreadable paper journal")
    book.append({"rid": "epoch", "kind": "epoch", "at": now()})
    epoch = book.get("epoch")["at"]
    for entry in book.kind("commit"):
        start, token = entry["start"], entry["token"]
        rid = "settle:" + token
        if rid in book or now() < start + sim.DAY + sim.MIN:
            continue
        data = fetch(token, start)
        if data is None:
            book.append(dict(rid=rid, kind="unavailable", token=token, at=now()))
            continue
        outcome = sim.short(start, *data, .0015)
        if outcome is None:
            raise ValueError("unresolved minute or funding gap for " + token)
        end, net, reason = outcome
        book.append(dict(rid=rid, kind="closed", token=token, at=now(), end=end,
                         reason=reason, net=net, pnl=entry["stake"] * net))

    equity = 1 + sum(r["pnl"] for r in book.kind("closed"))
    pending = [r for r in book.kind("commit") if "settle:" + r["token"] not in book]
    for token, start in signals:
        rid = "decision:" + token
        if rid in book or start <= epoch:
            continue
        observed = now()
        stake = .25 * equity
        reason = None
        if observed >= start:
            reason = "late"
        elif len(pending) >= 2 or stake <= 0 or stake + sum(r["stake"] for r in pending) > equity:
            reason = "capacity"
        row = dict(rid=rid, token=token, start=start, at=observed)
        if reason:
            book.append(dict(row, kind="skip", reason=reason))
        else:
            row.update(kind="commit", stake=stake)
            book.append(row)
            pending.append(row)
    return dict(mode="paper", equity=equity, pending=len(pending), closed=len(book.kind("closed")),
                unavailable=len(book.kind("unavailable")), skipped=len(book.kind("skip")))


def run():
    ROOT.mkdir(parents=True, exist_ok=True)
    with writer_lock(ROOT):
        book = sim.ul.Ledger(ROOT / "paper.jsonl")
        last = version = None
        sources = [sim.uc.DATA_DIR / name for name in ("ledger.jsonl", "upbit_markets.jsonl")]
        while True:
            current = tuple(path.stat().st_mtime_ns for path in sources)
            if current != version:
                markets, notices = sim.inputs()
                signals = list(sim.candidates(markets.kind("new_market"), notices.kind("seen")))
                version = current
            state = tick(book, signals)
            snapshot = dict(state, at=clock(), epoch=book.get("epoch")["at"],
                            market_at=markets.kind("market_poll")[-1]["obs_ms"])
            sim.nu.write_atomic(ROOT / "public/status.json", json.dumps(snapshot, allow_nan=False).encode())
            if state != last:
                print(json.dumps(state), flush=True)
                last = state
            time.sleep(15)


if __name__ == "__main__":
    run()
