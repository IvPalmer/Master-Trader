# BTC veto event study (#299)

From the VPS home directory, use a new private directory outside the checkout.
The collector only reads local Freqtrade REST (spot, 1h), a BTC funding file and
public Binance spot candles. It uses no exchange credentials. Keep snapshots
private. No service installation, strategy mutation or trading endpoints.

```sh
cd ~
python3 master-trader/research/btc_veto/collect.py btc-snapshot
python3 master-trader/research/btc_veto/audit.py btc-snapshot
```

The second command is offline. The first two JSON files (ff, k) map symbols
to chronological analyzed candles. rates.json contains BTC funding events in
milliseconds and paths.jsonl contains [symbol, next open time, minutes] with
[open time in ms, open, low, close, high] per minute. Freeze one snapshot per analysis.
Missing or incomplete minute paths stay out of the numerator. Inspect coverage
before interpreting any group. The hourly sample is a reconstructed cache and
can differ from what was available live, especially after a funding backfill.

- Start after 720 hours for FundingFade and 200 for Keltner. Match the deployed
  gate and entry on every candidate. Reject disagreement. Count simultaneous
  vetoes separately. The last 50 candles mirror the execution desk.
- Compare current signals with additional vetoed events if removing only the
  regime condition, keeping only SMA50, or ignoring all BTC filters on valid
  inputs. Additional groups overlap. Keltner has only the SMA50 filter.
- For each group print horizon hours, assumed one-way cost in basis points,
  usable paths / events, distinct entry hours, winners, mean percentage return
  and mean with equal weight per starting hour. Zero events have no expectancy.
- Enter at the next hourly open. Mark after 6 or 24 hours, applying a 4.5%
  FundingFade or 6% Keltner stop on each minute, including worse gaps. Charge
  15 or 30 bps per side for fees and impact combined. These are sensitivities.
  No credit for intrabar highs. No live fill, trailing, tiered ROI, custom
  exit, slot, lock or order book model. Outcomes overlap across pairs and time.
  These exploratory comparisons cannot establish portfolio expectancy or
  justify promotion. A strategy backtest must use --timeframe-detail 1m with
  the actual pair list, fees, capital constraints and protections plus separate
  prospective evaluation before changing the live regime.

The Keltner capacity sensitivity reserves two slots through each fixed horizon
(even after an early stop), then applies a two-hour pair cooldown. Two observed
stops inside 72 hours block further entries for 24 hours from the second stop.
Compare alphabetical and reverse-alphabetical tie order at 15 bps per side.
Only complete paths are eligible. This approximation is deliberately separate
from the all-event groups and does not reproduce Freqtrade order execution.

The separate tiered sensitivity uses the same reserved slots for 24 hours.
The original stop takes precedence, then ROI of 10%, 7% from hour 6 or 4%
from hour 12, then a 3% trail above 5% net gain. Assume a newly activated
trail can hit inside its activation minute. The full-horizon low still counts
toward the conservative stop cluster stress even if an earlier target hit.
This is a sensitivity check, not a matching engine. ex_best% drops the largest
single return after selection.
