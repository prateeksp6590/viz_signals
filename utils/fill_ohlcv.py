#!/usr/bin/env python3
"""Fill missing 1-minute candles in ohlcv_data for one day: SENSEX + its options.

    python utils/fill_ohlcv.py --dry-run          # today: what is missing, write nothing
    python utils/fill_ohlcv.py                    # today: write the missing minutes
    python utils/fill_ohlcv.py --date 20270101    # another day

WHY
---
poll_ohlc.py normally writes these live. Two holes it cannot fix by itself:
  - the SENSEX index was not polled at all before 2027-01-01
  - until that date the poller read its instrument list before prep rewrote it, so it
    polled the PREVIOUS day's strikes. The day after an expiry that means no candles
    at all for the contracts actually traded.
Also use it after any day the poller was down.

WHAT IT WRITES
--------------
Only minutes that are not already stored, tagged source=backfill, with the same fields
and the same right-edge timestamps as the poller (including ohlc_mean and the causal
SavGol, computed by the poller's own function). Existing candles are never touched, so
re-running is safe.

Which options: every SENSEX contract the feeder stored ticks for on that day. Contracts
that have since expired are not in the instrument master; they are listed, not skipped
quietly.

Upstox needs a valid token. Tokens die overnight, so for today's data run it today.
"""

import argparse
import sys
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap                                            # noqa: E402,F401

from src.config import settings                              # noqa: E402
import backfill_ohlc as bf                                   # noqa: E402
import poll_ohlc as po                                       # noqa: E402

IST = po.IST
INDEX_MEASUREMENT = 'BSE_SENSEX'


def default_date() -> str:
    d = datetime.now(IST).date()
    while d.weekday() >= 5:                                  # Sat/Sun -> Friday
        d -= timedelta(days=1)
    return d.strftime('%Y%m%d')


def stored_minutes(date_str: str, bucket: str) -> dict:
    """measurement -> {candle end, epoch ms} already in ohlcv_data that day."""
    from influxdb_client import InfluxDBClient
    d, _ = bf.day_bounds(date_str)
    q = (f'from(bucket: "{bucket}")\n'
         f'  |> range(start: {d}T00:00:00+05:30, '
         f'stop: {d + timedelta(days=1)}T00:00:00+05:30)\n'
         f'  |> filter(fn: (r) => r.segment == "BSE_FO" or r.segment == "BSE_INDEX")\n'
         f'  |> filter(fn: (r) => r._field == "close")\n'
         f'  |> keep(columns: ["_measurement", "_time"])')
    out = {}
    with InfluxDBClient(url=settings.INFLUX_URL, token=settings.INFLUX_TOKEN,
                        org=settings.INFLUX_ORG, timeout=180_000) as c:
        for t in c.query_api().query(q):
            for r in t.records:
                out.setdefault(r.values['_measurement'], set()).add(
                    int(r.get_time().timestamp() * 1000))
    return out


def build_rows(candles: list, measurement: str, key: str, have: set) -> list:
    """Upstox candles -> poller-shaped rows, for minutes not in `have`.

    The SavGol history runs over ALL the day's candles, stored or not, so a filled
    minute gets the value the poller would have written."""
    hist, out = deque(maxlen=po.SG_WINDOW), []
    for (start, o, h, low, cl, vol, _oi) in candles:
        ts = int(start.timestamp() * 1000)
        mean = (o + h + low + cl) / 4.0
        hist.append((ts, mean))
        if ts + 60_000 in have:
            continue
        row = {'instrument_key': key, 'measurement': measurement, 'source': 'backfill',
               'ts_start': ts, 'time_ns': (ts + 60_000) * 1_000_000,
               'open': o, 'high': h, 'low': low, 'close': cl, 'volume': vol,
               'ohlc_mean': mean}
        sg, span = po.OhlcPoller.sg_causal(hist)
        if sg is not None:
            row['mean_sg_causal'], row['sg_span_min'] = sg, span
        out.append(row)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--date', default=default_date(), help='YYYYMMDD (default: today)')
    ap.add_argument('--bucket', default='ohlcv_data')
    ap.add_argument('--dry-run', action='store_true', help='report only')
    a = ap.parse_args()

    traded = sorted(m for m in bf.existing_coverage(a.date)
                    if m and m.startswith(INDEX_MEASUREMENT + ' '))
    by_meas = bf.master_map(bf.find_master_dir(None)) if traded else {}
    todo = [(INDEX_MEASUREMENT, po.SENSEX_KEY)]
    todo += [(m, by_meas[m]) for m in traded if m in by_meas]
    expired = [m for m in traded if m not in by_meas]
    print(f'{a.date}: SENSEX index + {len(traded)} option(s) with ticks that day'
          + ('' if traded else '  (no ticks stored: holiday, or the feeder was down)'))

    have = stored_minutes(a.date, a.bucket)
    token, sess = po.load_token(0), requests.Session()
    rows, failed = [], []
    print(f"  {'instrument':<32}{'Upstox':>8}{'stored':>8}{'missing':>9}")
    for meas, key in todo:
        try:
            candles = bf.fetch_candles(key, a.date, token, sess)
        except Exception as e:                               # noqa: BLE001
            failed.append(f'{meas}: {str(e)[:120]}')
            continue
        finally:
            time.sleep(bf.RATE_SLEEP)
        new = build_rows(candles, meas, key, have.get(meas, set()))
        print(f"  {meas:<32}{len(candles):>8}{len(have.get(meas, ())):>8}{len(new):>9}")
        rows += new

    if expired:
        print(f'  {len(expired)} expired contract(s) Upstox no longer lists: '
              + ', '.join(expired[:4]) + (' ...' if len(expired) > 4 else ''))
    for f in failed:
        print(f'  FAILED {f}', file=sys.stderr)
    if a.dry_run:
        print(f'  dry run: {len(rows)} candle(s) would be written')
    else:
        print(f'  wrote {po.write_influx(rows, a.bucket)} candle(s) -> {a.bucket}')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
