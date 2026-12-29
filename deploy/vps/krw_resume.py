"""Resume only a previously running KRW process once after a Docker restart."""
import json
import re
import subprocess
import time
from pathlib import Path

BOT = "ft-krw-open"
MARK = Path.home() / ".local/state/master-trader/krw-open-hl/checked-boot"
RPC = """
import os, requests, sys, json
auth = tuple(os.environ['FREQTRADE__API_SERVER__'+k] for k in ('USERNAME','PASSWORD'))
base = 'http://localhost:8080/api/v1/'
r = requests.get(base+'show_config',auth=auth,timeout=5)
r.raise_for_status()
c = r.json()
if (c['strategy'] != 'KRWMarketOpenV1' or c['dry_run'] is not False
        or not c['order_types']['stoploss_on_exchange'] or float(c['stake_amount']) != 50
        or c['max_open_trades'] != 2 or c['stoploss'] != -0.06):
    sys.exit('unexpected KRW configuration')
if sys.argv[1]=='resume' and c['state']=='stopped':
    requests.post(base+'start',auth=auth,timeout=5).raise_for_status()
print(c['state'])
"""


def docker(*args, logs=False):
    return subprocess.check_output(['docker', *args], text=True, timeout=15,
                                   stderr=subprocess.STDOUT if logs else None).strip()


def transitions(log):
    return re.findall(r'freqtrade\.worker - INFO - Changing state(?: from [A-Z_]+)? to: ([A-Z_]+)$',
                      log, re.MULTILINE)


def healthy(health, peak, now):
    return (0 <= now - health['observed_at'] < 150 and health['complete'] is True
            and health['breaker_complete'] is True and health['breaker_triggered'] is False
            and peak['triggered'] is False and not peak['pending_halts'])


def main():
    boot = docker('inspect', '-f', '{{.Id}} {{.State.StartedAt}}', BOT)
    if not MARK.exists():
        MARK.write_text(boot)
        return
    previous = MARK.read_text().split()
    if previous == boot.split():
        return
    cid, start = boot.split()
    if len(previous) != 2 or previous[0] != cid:
        MARK.write_text(boot)
        return
    if docker('exec', cid, 'python', '-c', RPC, 'read') != 'stopped':
        MARK.write_text(boot)
        return
    old = transitions(docker('logs', '--since', previous[1], '--until', start, cid, logs=True))
    if old[-1:] != ['RUNNING']:
        MARK.write_text(boot)
        return
    def state(name):
        return json.loads(docker('exec', 'ft-metrics-exporter', 'cat', '/state/'+name+'.json'))
    if not healthy(state('account_health'), state('portfolio_peak'), time.time()):
        raise SystemExit('KRW waiting for healthy breaker')
    current = transitions(docker('logs', '--since', start, cid, logs=True))
    if docker('inspect', '-f', '{{.Id}} {{.State.StartedAt}}', BOT) != boot:
        return
    MARK.write_text(boot)
    if current == ['STOPPED']:
        print('KRW restart recovery, prior state', docker('exec', cid, 'python', '-c', RPC, 'resume'))


if __name__ == '__main__':
    main()
