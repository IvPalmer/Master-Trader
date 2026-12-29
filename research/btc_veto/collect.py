"""Run from the VPS home directory. Read-only local REST + public spot candles."""
import json
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

HOUR = 3_600_000

# Credentials remain inside the corresponding bot. Only market fields leave it.
SNAPSHOT = """
import base64, json, os, time, urllib.request, urllib.parse
user, password = [os.environ["FREQTRADE__API_SERVER__" + k] for k in ("USERNAME", "PASSWORD")]
token = base64.b64encode((user + ":" + password).encode()).decode()

def get(endpoint):
    req = urllib.request.Request("http://127.0.0.1:8080/api/v1/" + endpoint,
                                 headers={"Authorization": "Basic " + token})
    with urllib.request.urlopen(req, timeout=12) as response:
        return json.load(response)

config = get("show_config")
if config["trading_mode"] != "spot" or config["exchange"] != "binance" or config["timeframe"] != "1h":
    raise ValueError("expected Binance spot 1h")
keys = set("__date_ts btc_usdt_close_1h btc_usdt_sma50_1h btc_usdt_sma200_1h entry_candidate btc_gate enter_long open".split())
out = {}
for pair in get("whitelist")["whitelist"]:
    query = urllib.parse.urlencode(dict(pair=pair, timeframe="1h", limit=1500))
    result = get("pair_candles?" + query)
    out[pair.replace("/", "")] = [
        {k: v for k, v in zip(result["columns"], row) if k in keys} for row in result["data"]
    ]
    time.sleep(.08)
print(json.dumps(out))
"""

RATES = """
import pandas as pd
f = pd.read_feather('/freqtrade/user_data/data/binance/funding/BTC_USDT-funding.feather')
print(f[['date','funding_rate']].sort_values('date').tail(400).to_json(orient='values', double_precision=15))
"""


def capture(container, script):
    return json.loads(subprocess.check_output(
        ["docker", "exec", "-i", container, "python", "-"], input=script, text=True, timeout=180))


def minutes(symbol, start, cutoff):
    if not re.fullmatch(r"[A-Z0-9]+USDT", symbol):
        raise ValueError("unexpected spot pair")
    end = min(start + 24 * HOUR, cutoff)
    rows = []
    for ts in range(start, end, 1000 * 60000):
        params = urllib.parse.urlencode(dict(symbol=symbol, interval="1m", startTime=ts,
                                             endTime=end - 1, limit=1000))
        with urllib.request.urlopen("https://data-api.binance.vision/api/v3/klines?" + params,
                                   timeout=15) as response:
            rows.extend([x[0], float(x[1]), float(x[3]), float(x[4]), float(x[2])] for x in json.load(response))
        time.sleep(.12)
    return rows


def collect(folder):
    folder.mkdir(mode=0o700)
    events = set()
    cutoff = int(time.time() // 60) * 60000
    for bot, container, warmup in (("ff", "ft-funding-fade", 720), ("k", "ft-keltner-bounce", 200)):
        data = capture(container, SNAPSHOT)
        if not data or any(rows[-1]["__date_ts"] != cutoff // HOUR * HOUR - HOUR
                           for rows in data.values()):
            raise ValueError("snapshot stale or crossed hourly boundary")
        (folder / (bot + ".json")).write_text(json.dumps(data))
        for symbol, rows in data.items():
            events.update((symbol, row["__date_ts"] + HOUR)
                          for row in rows[warmup:] if row["entry_candidate"] == 1)
    (folder / "rates.json").write_text(json.dumps(capture("ft-funding-fade", RATES)))
    with (folder / "paths.jsonl").open("x") as dest:
        for symbol, start in sorted(events):
            print(json.dumps([symbol, start, minutes(symbol, start, cutoff)]), file=dest, flush=True)


if __name__ == "__main__":
    collect(Path(sys.argv[1]))
