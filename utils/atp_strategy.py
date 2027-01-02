#!/usr/bin/env python3
"""Backtest: buy an option when its price turns up relative to its ATP (day average).

    python utils/atp_strategy.py --days 20261231 20270101 --export ~/atp_ticks
    python utils/atp_strategy.py --from 20261201 --to 20270101        # many sessions
    python utils/atp_strategy.py --from 20260820 --to 20270101 --grid ~/atp_grid
                                      # also saves each day's 1-second prices (small)

THE IDEA (Prateek, 2027-01-02)
------------------------------
  RECLAIM  price is below ATP and starts rising towards it, so the gap shrinks
  BREAKUP  price has been hovering around ATP and starts climbing away from it
  Long only, and only when the PRICE is rising. A gap that shrinks because ATP is
  falling towards a flat price is not a trigger, and neither is price falling to ATP.
  Cross-check: the slope-angle detector on the smoothed price must agree (+angle).

HOW IT IS TESTED
----------------
Everything runs on a 1-second grid holding the last trade at or before each second, and
every indicator looks backwards only. A signal at second t is bought at the price of
second t+1 plus slippage. Stops fill at the price actually seen, not at the stop level.
Charges are the FY2026-27 rates (STT 0.15% on the sell, BSE 0.0375%, Rs 20 an order).

WHAT IT IS COMPARED WITH - a result means nothing without these:
  random      entries at random times in the same options on the same days
  rising      the same "price is rising" condition with ATP ignored. If this does as
              well, ATP adds nothing.

Strikes on one index move together, so 22 options firing at once is ONE event. The
"one at a time" rows hold a single position and skip every signal until it is closed.
The "day plan" rows do the same but stop for the day after the first trade that hits its
target, or once the day is down Rs 75,000 - "one good trade and done".
"""

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

IST = timezone(timedelta(hours=5, minutes=30))
OPEN_S, CLOSE_S = 9 * 3600 + 15 * 60, 15 * 3600 + 30 * 60     # grid, seconds of the day

P = dict(
    smooth=15,            # seconds, EMA span: takes out bid-ask bounce
    look=300,             # seconds: "recent" low and widest gap
    rise_min=0.015,       # price must be at least 1.5% off its recent low
    gap_min=0.02,         # RECLAIM: still at least 2% below ATP (room to run)
    gap_closed=0.25,      # RECLAIM: at least a quarter of the widest gap is gone
    near=0.012,           # BREAKUP: "near ATP" = within 1.2%
    near_win=180,         # BREAKUP: measured over 3 minutes ...
    near_frac=0.80,       # ... at least 80% of them
    brk=0.015,            # BREAKUP: now at least 1.5% above ATP, and a new 3-min high
    cooldown=300,         # seconds between signals of one kind in one option
    first=9 * 3600 + 25 * 60, last=15 * 3600,                  # entry window
    min_price=100.0,      # skip cheap far strikes
    slip=0.5,             # points per side
    qty=1000,
    angle_recent=60,      # slope-angle agreed within the last minute
    day_stop=75_000,      # day plan: stop trading at this loss
)

# name -> target, stop, trail-after, trail (points), max hold (seconds)
EXITS = {
    'target85 stop25 60m': (85, 25, None, None, 3600),
    'target85 stop15 60m': (85, 15, None, None, 3600),
    'target40 stop20 15m': (40, 20, None, None, 900),
    'stop20 trail25 60m':  (None, 20, 25, 25, 3600),
    'stop20 exit at 5m':   (None, 20, None, None, 300),
}


# ------------------------------------------------------------------ one option, one day
def grid(ltp: pd.Series, atp: pd.Series) -> dict | None:
    """Ticks -> 1-second arrays. Series are indexed by IST timestamps."""
    if len(ltp) < 500:
        return None
    day = ltp.index[0].normalize()
    g = np.arange(OPEN_S, CLOSE_S + 1)

    def at(s):
        t = (s.index - day).total_seconds().to_numpy()
        i = np.searchsorted(t, g, side='right') - 1
        v = np.where(i >= 0, s.to_numpy(float)[np.clip(i, 0, None)], np.nan)
        return v, np.where(i >= 0, g - t[np.clip(i, 0, None)], 1e9)

    p, age = at(ltp)
    a, _ = at(atp)
    return {'t': g, 'p': p, 'atp': a, 'age': age, 'n': len(ltp), 'day': day}


def angle_ok(sm: np.ndarray) -> np.ndarray:
    """Production slope-angle settings (50/80, pct, 95th percentile of the last 2000,
    convex, upward) applied to the smoothed 1-second price."""
    from src.strategies.angle_math import adaptive_threshold, angle_series, is_upward_bend
    r = angle_series(sm, 50, 80, 'pct')
    out = np.zeros(len(sm), bool)
    if r['index'].size:
        th = adaptive_threshold(r['angle_deg'], 'percentile', 2000, 0.95, min_periods=600)
        up = is_upward_bend(r['slope_base'], r['slope_full'], r['slope_recent'], True)
        with np.errstate(invalid='ignore'):
            out[r['index']] = np.isfinite(th) & (r['angle_deg'] >= th) & up
    return out


def signals(g: dict, k: dict = P) -> dict:
    """name -> indices into the grid at which a signal is known."""
    p, atp, t = pd.Series(g['p']), g['atp'], g['t']
    sm = p.ewm(span=k['smooth'], min_periods=k['smooth']).mean()
    s = sm.to_numpy()
    low = sm.rolling(k['look'], min_periods=120).min().to_numpy()
    rising = ((s > sm.shift(30).to_numpy()) & (s > sm.shift(60).to_numpy())
              & (s >= low * (1 + k['rise_min'])))
    gap = atp / s - 1                                       # > 0 when price is below ATP
    widest = pd.Series(gap).rolling(k['look'], min_periods=120).max().to_numpy()
    usable = ((t >= k['first']) & (t <= k['last']) & (g['age'] <= 10)
              & (g['p'] >= k['min_price']) & np.isfinite(gap))

    reclaim = (rising & (gap >= k['gap_min']) & (widest > 0)
               & (gap <= widest * (1 - k['gap_closed'])))

    w = k['near_win']
    close_to = pd.Series((np.abs(gap) <= k['near']).astype(float))
    was_near = close_to.rolling(w).mean().shift(20).to_numpy() >= k['near_frac']
    prior_high = sm.rolling(w, min_periods=60).max().shift(5).to_numpy()
    was_near_recent = pd.Series(was_near.astype(float)).rolling(60, min_periods=1).max().to_numpy() > 0
    breakup = rising & was_near_recent & (s >= atp * (1 + k['brk'])) & (s > prior_high)

    ang = pd.Series(angle_ok(np.nan_to_num(s, nan=np.nanmedian(s))).astype(float)) \
        .rolling(k['angle_recent'], min_periods=1).max().to_numpy() > 0
    new_high = rising & (s > prior_high)                    # the no-ATP baseline

    def pick(mask):
        out, free = [], -1
        for i in np.flatnonzero(mask & usable):
            if i >= free and i + 1 < len(s):
                out.append(int(i)); free = i + k['cooldown']
        return out

    return {'RECLAIM': pick(reclaim), 'RECLAIM +angle': pick(reclaim & ang),
            'BREAKUP': pick(breakup), 'BREAKUP +angle': pick(breakup & ang),
            'rising (no ATP)': pick(new_high)}


def charges(buy: float, sell: float, qty: int) -> float:
    b, s = buy * qty, sell * qty
    fee = lambda x: 20 + 0.000375 * x + 0.000001 * x        # brokerage + BSE + SEBI
    return 1.18 * (fee(b) + fee(s)) + 0.00003 * b + 0.0015 * s


def trade(g: dict, i: int, rule: tuple, k: dict = P) -> dict:
    """Buy one second after signal i, then apply one exit rule."""
    target, stop, after, trail, hold = rule
    p, e = g['p'], i + 1
    buy = p[e] + k['slip']
    path = p[e + 1:min(e + 1 + hold, len(p))]
    if len(path) == 0:
        return None
    hit = np.full(len(path), False)
    level = np.full(len(path), buy - stop)
    if trail:
        peak = np.maximum.accumulate(path)
        level = np.where(peak >= buy + after, np.maximum(level, peak - trail), level)
        level = np.concatenate([[buy - stop], level[:-1]])   # known one second earlier
    hit = path <= level
    si = int(np.argmax(hit)) if hit.any() else len(path)
    ti = len(path)
    if target:
        th = path >= buy + target
        ti = int(np.argmax(th)) if th.any() else len(path)
    if ti < si:
        x, sell, why = ti, buy + target, 'target'
    elif si < len(path):
        x, sell, why = si, path[si] - k['slip'], 'stop' if path[si] <= buy - stop else 'trail'
    else:
        x, sell, why = len(path) - 1, path[-1] - k['slip'], 'time'
    pts = sell - buy
    return dict(t=int(g['t'][e]), buy=buy, sell=sell, pts=pts, why=why, held=x + 1, end=e + 1 + x,
                net=pts * k['qty'] - charges(buy, sell, k['qty']))


def excursion(g: dict, i: int, hold: int = 3600) -> tuple:
    """Best gain within `hold`, and the worst loss suffered BEFORE that best price."""
    p, e = g['p'], i + 1
    path = p[e + 1:e + 1 + hold]
    if len(path) == 0:
        return np.nan, np.nan
    b = int(np.argmax(path))
    return path[b] - p[e], path[:b + 1].min() - p[e]


# ---------------------------------------------------------------------------- reporting
def summarise(tr: list, label: str) -> str:
    if not tr:
        return f'  {label:<24}{0:>6}'
    n = np.array([x['net'] for x in tr]); pt = np.array([x['pts'] for x in tr])
    tot = n.sum()
    top = f'{100 * n.max() / tot:.0f}%' if tot > 0 else '-'
    return (f"  {label:<24}{len(n):>6}{100 * (n > 0).mean():>6.0f}%{pt.mean():>+9.1f}{np.median(pt):>+9.1f}"
            f"{pt.max():>+8.0f}{sum(x['why'] == 'target' for x in tr):>7}{tot:>+13,.0f}{top:>7}")


HEAD = (f"  {'':<24}{'trades':>6}{'win':>7}{'avg pts':>9}{'median':>9}{'best':>8}{'target':>7}"
        f"{'net Rs':>13}{'top1':>7}")


def one_at_a_time(book: list, rule: tuple, k: dict = P, plan: bool = False) -> list:
    """book: (seconds, -liquidity, grid, index, name) for ONE day. Single position."""
    out, free = [], -1
    for t, _, g, i, name in sorted(book, key=lambda x: (x[0], x[1])):
        if t < free:
            continue
        r = trade(g, i, rule, k)
        if r:
            r['name'] = name
            out.append(r)
            free = r['t'] + r['held'] + 60
            if plan and (r['why'] == 'target' or sum(x['net'] for x in out) <= -k['day_stop']):
                break
    return out


BANDS = [-1e9, -10, -5, -2, 2, 5, 10, 15, 1e9]                # price vs ATP at entry, %
BAND_NAMES = ['< -10%', '-10..-5', '-5..-2', '-2..+2', '+2..+5', '+5..+10', '+10..+15', '> +15%']


def is_expiry(name: str, day: str) -> bool:
    """'BSE_SENSEX 82100 PE 07 JAN 27' on 20270107 -> True"""
    return datetime.strptime(' '.join(name.split()[-3:]).title(), '%d %b %y').strftime('%Y%m%d') == day


KINDS = ['RECLAIM', 'RECLAIM +angle', 'BREAKUP', 'BREAKUP +angle', 'rising (no ATP)']


class Gaps:
    def report_gaps(self, line: str) -> None:
        """Is an entry far above ATP worse? Same +85/-25 exit for every row."""
        g = pd.DataFrame(self.gaps, columns=['day', 'expiry', 'kind', 'gap', 'pts', 'hit'])
        if g.empty:
            return
        g['band'] = pd.cut(g['gap'], BANDS, labels=BAND_NAMES)
        print(f"\n{line}\nPRICE vs ATP AT ENTRY (target 85, stop 25, 60 min; avg points after slippage)\n{line}")
        print(f"  {'':<12}" + ''.join(f'{x:>26}' for x in ('random entry', 'rising (no ATP)', 'RECLAIM')))
        print(f"  {'band':<12}" + ''.join(f"{'n':>9}{'+85':>7}{'avg':>10}" for _ in range(3)))
        for b in BAND_NAMES:
            row = f'  {b:<12}'
            for kind in ('random', 'rising (no ATP)', 'RECLAIM'):
                x = g[(g.kind == kind) & (g.band == b)]
                row += (f'{len(x):>9}{100 * x.hit.mean():>6.0f}%{x.pts.mean():>+10.1f}' if len(x) else f"{'-':>26}")
            print(row)
        for kind in ('random', 'rising (no ATP)'):
            x = g[g.kind == kind].assign(far=lambda d: d.gap > 10)
            a = x.pivot_table(index='day', columns='far', values='pts').dropna()
            if len(a):
                print(f"  {kind}: entries more than 10% above ATP did worse than the rest on "
                      f"{int((a[True] < a[False]).sum())} of {len(a)} days")
        print('  RECLAIM by type of day:')
        for flag, text in ((True, 'expiry day'), (False, 'other days')):
            for kind in ('RECLAIM', 'random'):
                x = g[(g.kind == kind) & (g.expiry == flag)]
                if len(x):
                    print(f'    {text:<12}{kind:<10}{x.day.nunique():>4} days {len(x):>7} entries'
                          f'{100 * x.hit.mean():>6.0f}% reached +85 {x.pts.mean():>+7.1f} avg pts')


class Tally(Gaps):
    """Adds one day at a time and keeps only the trades, not the ticks."""

    def __init__(self, k: dict = P, seed: int = 7):
        self.k, self.rng, self.days = k, np.random.default_rng(seed), []
        self.best = {x: [] for x in KINDS + ['random']}      # (best points, clean +85)
        self.tr = {}                                         # (exit, kind, how) -> trades
        self.gaps = []                                       # (day, expiry, kind, gap %, pts, hit)

    def add(self, day: str, opts: dict) -> None:
        k = self.k
        self.days.append(day)
        sig = {n: signals(g, k) for n, g in opts.items()}
        for n, g in opts.items():
            ok = np.flatnonzero((g['t'] >= k['first']) & (g['t'] <= k['last']) & (g['age'] <= 10)
                                & (g['p'] >= k['min_price']))
            sig[n]['random'] = (sorted(self.rng.choice(ok, 60, replace=False).tolist())
                                if len(ok) > 600 else [])
        for kind in KINDS + ['random']:
            for n, g in opts.items():
                for i in sig[n][kind]:
                    up, _ = excursion(g, i)
                    r = trade(g, i, (85, 25, None, None, 3600), dict(k, slip=0))
                    if np.isfinite(up) and r:
                        self.best[kind].append((up, r['why'] == 'target'))
                    r = trade(g, i, (85, 25, None, None, 3600), k)
                    if r and kind in ('RECLAIM', 'rising (no ATP)', 'random'):
                        self.gaps.append((day, is_expiry(n, day), kind, 100 * (g['p'][i] / g['atp'][i] - 1),
                                          r['pts'], r['why'] == 'target'))
            for ename, rule in EXITS.items():
                def put(how, rows):
                    for r in rows:
                        r['day'] = day
                    self.tr.setdefault((ename, kind, how), []).extend(rows)
                put('all', [dict(r, name=n) for n, g in opts.items() for i in sig[n][kind]
                            if (r := trade(g, i, rule, k))])
                if kind != 'random':
                    book = [(g['t'][i], -g['n'], g, i, n) for n, g in opts.items() for i in sig[n][kind]]
                    put('one', one_at_a_time(book, rule, k))
                    if rule[0]:
                        put('plan', one_at_a_time(book, rule, k, plan=True))

    def report(self) -> None:
        k, line = self.k, '=' * 92
        print(f"\n{line}\nHOW FAR PRICE RUNS AFTER A SIGNAL (next 60 min, points, before costs)\n{line}")
        print(f"  {'':<24}{'signals':>8}{'median best':>13}{'reach +40':>11}{'reach +85':>11}"
              f"{'+85 before -25':>16}")
        for kind, rows in self.best.items():
            if not rows:
                print(f'  {kind:<24}{0:>8}')
                continue
            mx, clean = np.array([r[0] for r in rows]), np.array([r[1] for r in rows])
            print(f'  {kind:<24}{len(mx):>8}{np.median(mx):>+13.1f}{100 * (mx >= 40).mean():>10.1f}%'
                  f'{100 * (mx >= 85).mean():>10.1f}%{100 * clean.mean():>15.1f}%')
        for ename, rule in EXITS.items():
            print(f"\n{line}\nEXIT: {ename}   ({k['qty']} qty, after charges and {k['slip']} pt slippage "
                  f"a side)\n{line}\n{HEAD}")
            for how, text, kinds in (
                    ('all', 'every signal on every strike (overlapping, NOT tradeable):', KINDS + ['random']),
                    ('one', 'one position at a time (tradeable):', KINDS),
                    ('plan', f"day plan: one at a time, done after a target or -{k['day_stop']:,}:", KINDS)):
                if how == 'plan' and not rule[0]:
                    continue
                print(f'  {text}')
                for kind in kinds:
                    print(summarise(self.tr.get((ename, kind, how), []), kind))
        self.report_gaps(line)
        ename = next(iter(EXITS))
        for kind in KINDS[:4]:
            tr, by = self.tr.get((ename, kind, 'plan'), []), {}
            for r in tr:
                by.setdefault(r['day'], []).append(r)
            tot = [sum(r['net'] for r in v) for v in by.values()]
            print(f"\n{kind}, day plan, {ename}: {len(self.days)} day(s), {len(by)} with a trade, "
                  f"{sum(any(r['why'] == 'target' for r in v) for v in by.values())} caught +85, "
                  f"{sum(x > 0 for x in tot)} ended positive, net {sum(tot):+,.0f}")
            if len(self.days) <= 3:
                for r in tr:
                    print(f"    {r['day']} {r['t'] // 3600:02d}:{r['t'] // 60 % 60:02d}:{r['t'] % 60:02d}  "
                          f"{r['name']:<32} buy {r['buy']:>7.1f}  sell {r['sell']:>7.1f}  {r['pts']:>+7.1f}  "
                          f"{r['why']:<6} {r['held'] // 60:>3}m{r['held'] % 60:02d}s  {r['net']:>+10,.0f}")
            else:
                print('    ' + '  '.join(f"{d[4:]} {sum(r['net'] for r in v):+,.0f}" for d, v in sorted(by.items())))


def save_grid(folder: str, day: str, opts: dict) -> Path:
    out = Path(folder).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    names = sorted(opts)
    col = lambda f, t: np.stack([opts[n][f] for n in names]).astype(t)
    np.savez_compressed(out / f'{day}.npz', names=np.array(names), n=[opts[n]['n'] for n in names],
                        p=col('p', np.float32), atp=col('atp', np.float32),
                        age=np.minimum(np.stack([opts[n]['age'] for n in names]), 65000).astype(np.uint16))
    return out / f'{day}.npz'


def load_grid(path) -> dict:
    z, t = np.load(path), np.arange(OPEN_S, CLOSE_S + 1)
    return {str(n): {'t': t, 'p': z['p'][j].astype(float), 'atp': z['atp'][j].astype(float),
                     'age': z['age'][j].astype(float), 'n': int(z['n'][j])} for j, n in enumerate(z['names'])}


# -------------------------------------------------------------------------------- data
def load_day(client, settings, date_str: str) -> dict:
    """{option: (ltp, atp)} for every SENSEX option stored that day."""
    d = datetime.strptime(date_str, '%Y%m%d').date()
    rng = f'|> range(start: {d}T09:00:00+05:30, stop: {d}T15:45:00+05:30)'
    qa, src = client.query_api(), f'from(bucket: "{settings.INFLUX_BUCKET}") {rng} '
    names = [r.values['_measurement'] for t in qa.query(
        src + '|> filter(fn: (r) => r.segment == "BSE_FO" and r._measurement =~ /^BSE_SENSEX /'
        ' and r._field == "ltp") |> last() |> group() |> keep(columns: ["_measurement"])')
        for r in t.records]
    out = {}
    for n in sorted(names):
        s = {}
        for f in ('ltp', 'atp'):
            df = qa.query_data_frame(
                src + f'|> filter(fn: (r) => r.segment == "BSE_FO" and r._measurement == "{n}" '
                f'and r._field == "{f}") |> group() |> keep(columns: ["_time", "_value"])')
            df = pd.concat(df) if isinstance(df, list) else df
            if len(df):
                s[f] = pd.Series(df['_value'].to_numpy(float),
                                 index=pd.DatetimeIndex(df['_time']).tz_convert(IST)).sort_index()
        if len(s) == 2:
            out[n] = (s['ltp'], s['atp'])
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--days', nargs='*', default=[], help='YYYYMMDD ...')
    ap.add_argument('--from', dest='d0', help='YYYYMMDD')
    ap.add_argument('--to', dest='d1', help='YYYYMMDD')
    ap.add_argument('--grid', help='also save 1-second prices here, one small .npz per day')
    ap.add_argument('--export', help='also save the ticks here, one .csv.gz per day')
    a = ap.parse_args()
    import _bootstrap                                        # noqa: F401
    import warnings
    from influxdb_client import InfluxDBClient
    from influxdb_client.client.warnings import MissingPivotFunction
    from src.config import settings
    warnings.simplefilter('ignore', MissingPivotFunction)    # one column, nothing to pivot
    days = list(a.days)
    if a.d0 and a.d1:
        d, end = (datetime.strptime(x, '%Y%m%d') for x in (a.d0, a.d1))
        while d <= end:
            if d.weekday() < 5:
                days.append(d.strftime('%Y%m%d'))
            d += timedelta(days=1)
    if not days:
        ap.error('give --days, or --from and --to')
    tally = Tally()
    with InfluxDBClient(url=settings.INFLUX_URL, token=settings.INFLUX_TOKEN,
                        org=settings.INFLUX_ORG, timeout=300_000) as c:
        for d in sorted(set(days)):
            raw = load_day(c, settings, d)
            g = {n: x for n, (l, v) in raw.items() if (x := grid(l, v))}
            print(f'{d}: {len(raw)} options, {sum(len(l) for l, _ in raw.values()):,} ticks', flush=True)
            if g:
                tally.add(d, g)
                if a.grid:
                    save_grid(a.grid, d, g)
            if a.export and raw:
                out = Path(a.export).expanduser()
                out.mkdir(parents=True, exist_ok=True)
                pd.concat([pd.DataFrame({'option': n, 'ms': s.index.as_unit('ms').asi8, 'field': f,
                                         'value': s.to_numpy()})
                           for n, pair in raw.items() for f, s in zip(('ltp', 'atp'), pair)]
                          ).to_csv(out / f'{d}.csv.gz', index=False)
                print(f'  saved {out / (d + ".csv.gz")}', flush=True)
    if not tally.days:
        print('no data for those days')
        return 1
    tally.report()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
