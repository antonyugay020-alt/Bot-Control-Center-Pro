"""Many PAPER bots on live public Bybit data: watch prices and candles, zip a report.

This is a soak run for the owner's own Windows PC, not a release acceptance.
It never trades for real: every bot is PAPER, created in a NEW folder that this
run owns, and every bot plus its private Market Data Hub is stopped on exit.

What it does:
1. Picks coins from Bybit's public ticker list: liquid coins, the quietest
   coins (few trades, the case where prices used to go missing) and a wider
   pool for multi-coin scanner bots.
2. Creates Veles-style DCA bots (they enter at once, so positions need a
   live mark), Veles-style GRID bots and VELES RSI scanner bots.
3. Every ``--every`` seconds reads each bot's saved PAPER state and records,
   per coin: age of the last price, lag of the last closed candle, and the
   diagnostics the bot shows in the UI.
4. Stops everything, then writes ``BCC_FLEET_SOAK_<time>.zip`` with
   ``soak_summary.json``, ``samples.jsonl`` and the Hub, runtime and bot logs.

Ctrl+C ends the watch early and still stops the bots and writes the ZIP.
"""
import argparse
import json
import random
import sys
import time
import traceback
import zipfile
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from bcc.config import defaults, range_section, valid_symbol, validate
from bcc.storage import Store, atomic_json, paper_account_present
from bcc.veles_dca import veles_dca, veles_grid

LIQUID = ('BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'XRPUSDT', 'DOGEUSDT', 'ADAUSDT',
          'LINKUSDT', 'AVAXUSDT', 'LTCUSDT', 'DOTUSDT', 'BNBUSDT', 'TRXUSDT')
# AUSDT and 4USDT were the two coins without ticker frames in the V39 run.
KNOWN_QUIET = ('AUSDT', '4USDT')
FALLBACK_POOL = ('ATOMUSDT', 'NEARUSDT', 'APTUSDT', 'ARBUSDT', 'OPUSDT', 'FILUSDT',
                 'ETCUSDT', 'UNIUSDT', 'AAVEUSDT', 'INJUSDT', 'SUIUSDT', 'SEIUSDT',
                 'TIAUSDT', 'WLDUSDT', 'ORDIUSDT', 'GALAUSDT', 'SANDUSDT', 'MANAUSDT',
                 'AXSUSDT', 'CRVUSDT')

SCALES = {
    # liquid DCA, quiet DCA, GRID, scanners, coins per scanner
    'small': dict(liquid=4, quiet=4, grid=2, scanners=1, scanner_coins=30),
    'normal': dict(liquid=6, quiet=6, grid=3, scanners=2, scanner_coins=60),
    'large': dict(liquid=10, quiet=10, grid=5, scanners=3, scanner_coins=150),
}

WARMUP = 120          # seconds after start that are recorded but not judged
HELD_STALE = 5.0      # an open position's price older than this is a miss
CANDLE_LAG = 180.0    # last closed 1m candle older than this is a miss
TICKERS_URL = 'https://api.bybit.com/v5/market/tickers'
INSTRUMENTS_URL = 'https://api.bybit.com/v5/market/instruments-info'


def fetch_tickers(get=None, timeout=10):
    """Public Bybit linear tickers as {symbol: turnover24h}; empty on failure."""
    if get is None:
        import requests
        get = requests.get
    response = get(TICKERS_URL, params={'category': 'linear'}, timeout=timeout)
    response.raise_for_status()
    body = response.json()
    if body.get('retCode') != 0:
        raise ValueError('Bybit tickers retCode %r' % body.get('retCode'))
    result = {}
    for row in body['result']['list']:
        symbol = row.get('symbol')
        try:
            turnover = float(row.get('turnover24h') or 0)
            price = float(row.get('lastPrice') or 0)
        except (TypeError, ValueError):
            continue
        if valid_symbol(symbol, 'VELES') and price > 0 and turnover > 0:
            result[symbol] = turnover
    # Tickers also list dated futures and pre-market rows. The app (rightly)
    # refuses them, so a soak bot on such a coin measures nothing.
    perpetual = perpetual_symbols(get, timeout)
    return {symbol: turnover for symbol, turnover in result.items() if symbol in perpetual}


def perpetual_symbols(get, timeout=10):
    """Linear USDT perpetuals that Bybit reports as Trading."""
    symbols, cursor = set(), None
    for _ in range(20):
        params = {'category': 'linear', 'limit': 1000}
        if cursor:
            params['cursor'] = cursor
        response = get(INSTRUMENTS_URL, params=params, timeout=timeout)
        response.raise_for_status()
        body = response.json()
        if body.get('retCode') != 0:
            raise ValueError('Bybit instruments retCode %r' % body.get('retCode'))
        for row in body['result']['list']:
            if (row.get('contractType') == 'LinearPerpetual' and row.get('status') == 'Trading'
                    and row.get('quoteCoin') == 'USDT'):
                symbols.add(row.get('symbol'))
        cursor = body['result'].get('nextPageCursor')
        if not cursor:
            return symbols
    raise ValueError('Bybit instruments list did not end')


def pick_symbols(tickers, scale, seed=17):
    """Split coins into liquid, quiet and scanner pools without overlap."""
    plan = SCALES[scale]
    rng = random.Random(seed)
    if tickers:
        liquid = [s for s in LIQUID if s in tickers][:plan['liquid']]
        rest = sorted((s for s in tickers if s not in liquid), key=lambda s: tickers[s])
        quiet = [s for s in KNOWN_QUIET if s in tickers]
        quiet += [s for s in rest if s not in quiet][:max(0, plan['quiet'] - len(quiet))]
        quiet = quiet[:plan['quiet']]
        # Scanners take the lower-middle of the market: real but thin trading.
        need = plan['scanners'] * plan['scanner_coins']
        candidates = [s for s in rest if s not in quiet]
        band = candidates[:max(need, len(candidates) * 2 // 3)]
        pool = rng.sample(band, min(need, len(band)))
        source = 'bybit_tickers'
    else:
        liquid = list(LIQUID[:plan['liquid']])
        quiet = list(KNOWN_QUIET[:plan['quiet']])
        pool = list(FALLBACK_POOL)
        source = 'fallback_list'
    scanners = []
    size = plan['scanner_coins']
    for index in range(plan['scanners']):
        chunk = pool[index * size:(index + 1) * size]
        if chunk:
            scanners.append(chunk)
    grid = liquid[:plan['grid']]
    return dict(source=source, liquid=liquid, quiet=quiet, grid=grid, scanners=scanners)


DCA_DEPOSIT = 2000.0       # PAPER money: covers BTC's minimum order
DCA_ALLOCATION_PCT = 95.0  # headroom for fees and the mark-price spread
# Fifth soak: 100 USDT over 11 levels left BTC and ETH grid orders below the
# exchange minimum ("Объём ниже биржевого минимума"). PAPER money.
GRID_DEPOSIT = 2000.0


def fleet(symbols):
    """Return [(kind, config)] for the run. Every config is validated PAPER."""
    bots = []
    for kind in ('liquid', 'quiet'):
        for symbol in symbols[kind]:
            # No entry conditions: the deal opens at once, so the bot must
            # keep a live mark for an open position for the whole run.
            cfg = veles_dca(name=f'SOAK DCA {kind} {symbol}', pairs=[symbol], deposit=DCA_DEPOSIT,
                            orders=5, coverage_pct=3.0, take_profit_pct=0.3)
            # Fourth soak: with 100% of a 100 USDT deposit at 1x, the margin
            # check (orders + fees + mark spread) exceeded the capital, so
            # most DCA bots never opened a deal and the run did not exercise
            # marks for open positions. BTC also missed its minimum order.
            # Soak only: leave headroom for fees and a large enough deposit.
            cfg['settings']['allocation_pct'] = DCA_ALLOCATION_PCT
            bots.append(('dca_' + kind, cfg))
    for symbol in symbols['grid']:
        cfg = veles_grid(name=f'SOAK GRID {symbol}', pair=symbol, side='NEUTRAL',
                         deposit=GRID_DEPOSIT, lower_pct=1.0, upper_pct=1.0, orders=10)
        bots.append(('grid', cfg))
    for index, chunk in enumerate(symbols['scanners'], 1):
        cfg = defaults('VELES')
        cfg.update(name=f'SOAK scanner {index} ({len(chunk)} coins)', symbols=list(chunk),
                   capital=1000.0)
        cfg['settings']['orders']['count'] = 1
        cfg['sections'] = [range_section(30, 40)]
        validate(cfg)
        bots.append(('scanner', cfg))
    for _, cfg in bots:
        if cfg['mode'] != 'PAPER':
            raise AssertionError('Soak bots must be PAPER')
    return bots


def sample_bot(store, symbols, now):
    """One row per configured coin from one committed PAPER snapshot."""
    state = store.read(include_charts=True)
    held = {p['symbol'] for p in state.get('positions', {}).values()}
    charts = state.get('charts', {})
    marks = state.get('marks', {})
    diagnostics = state.get('diagnostics', {})
    rows = []
    for symbol in symbols:
        mark = marks.get(symbol)
        mark_age = None
        if isinstance(mark, dict) and isinstance(mark.get('at'), (int, float)):
            mark_age = round(now - mark['at'], 2)
        bars = charts.get(symbol) or []
        candle_lag = None
        if bars and isinstance(bars[-1], dict) and isinstance(bars[-1].get('t'), (int, float)):
            # A bar is stamped by its opening minute; it closes 60 s later.
            candle_lag = round(now - bars[-1]['t'] / 1000 - 60, 1)
        reasons = [str(d.get('reason', ''))[:160] for d in diagnostics.get(symbol, [])
                   if isinstance(d, dict)]
        rows.append(dict(sym=symbol, held=symbol in held, mark_age=mark_age,
                         candle_lag=candle_lag, diag=reasons))
    return rows, dict(positions=len(state.get('positions', {})))


def analyze(samples, *, warmup=WARMUP):
    """Summarize samples.jsonl rows into per-coin misses and overall findings."""
    start = min((s['t'] for s in samples), default=0)
    coins = defaultdict(lambda: dict(samples=0, held_samples=0, held_stale=0, max_held_age=None,
                                     no_price=0, max_mark_age=None, candle_lagging=0,
                                     no_candles=0, max_candle_lag=None, bots=set(),
                                     kinds=set(), diag=Counter()))
    read_errors = Counter()
    for s in samples:
        if s.get('error'):
            read_errors[s['bot']] += 1
            continue
        if s['t'] - start < warmup:
            continue
        c = coins[s['sym']]
        c['samples'] += 1
        c['bots'].add(s['bot'])
        c['kinds'].add(s.get('kind'))
        age, lag = s.get('mark_age'), s.get('candle_lag')
        if age is None:
            c['no_price'] += 1
        else:
            c['max_mark_age'] = age if c['max_mark_age'] is None else max(c['max_mark_age'], age)
        if s.get('held'):
            c['held_samples'] += 1
            if age is None or age > HELD_STALE:
                c['held_stale'] += 1
            if age is not None:
                c['max_held_age'] = age if c['max_held_age'] is None else max(c['max_held_age'], age)
        if lag is None:
            c['no_candles'] += 1
        else:
            c['max_candle_lag'] = lag if c['max_candle_lag'] is None else max(c['max_candle_lag'], lag)
            if lag > CANDLE_LAG:
                c['candle_lagging'] += 1
        for reason in s.get('diag') or ():
            c['diag'][reason] += 1
    per_coin = {}
    for symbol, c in sorted(coins.items()):
        per_coin[symbol] = dict(c, bots=sorted(c['bots']), kinds=sorted(k for k in c['kinds'] if k),
                                diag=dict(c['diag'].most_common(5)))
    def worst(key, limit=25):
        rows = [(v[key], k) for k, v in per_coin.items() if v[key]]
        return [dict(sym=k, count=n, samples=per_coin[k]['samples']) for n, k in sorted(rows, reverse=True)[:limit]]
    reasons = Counter()
    for c in per_coin.values():
        reasons.update(c['diag'])
    findings = dict(
        coins=len(per_coin),
        held_stale=worst('held_stale'),
        never_priced=sorted(k for k, v in per_coin.items() if v['samples'] and v['no_price'] == v['samples']),
        candles_lagging=worst('candle_lagging'),
        never_candles=sorted(k for k, v in per_coin.items() if v['samples'] and v['no_candles'] == v['samples']),
        top_diagnostics=dict(reasons.most_common(15)),
        read_errors=dict(read_errors),
    )
    clean = not (findings['held_stale'] or findings['never_priced'] or findings['candles_lagging']
                 or findings['never_candles'])
    if not per_coin:
        verdict = 'NO_DATA'
    else:
        verdict = 'NO_MISSES_SEEN' if clean else 'MISSES_FOUND'
    return dict(verdict=verdict, findings=findings,
                thresholds=dict(warmup_s=warmup, held_stale_s=HELD_STALE, candle_lag_s=CANDLE_LAG),
                per_coin=per_coin)


def hub_health(log_path, limit=3):
    """Last few 'Market Hub WS health' JSON records from market_hub.log."""
    records = []
    try:
        text = Path(log_path).read_text(encoding='utf-8', errors='replace')
    except OSError:
        return records
    marker = 'Market Hub WS health: '
    for line in text.splitlines():
        if marker in line:
            try:
                records.append(json.loads(line.split(marker, 1)[1]))
            except ValueError:
                continue
    return records[-limit:]


def _tail(path, limit=2_000_000):
    data = Path(path).read_bytes()
    return data[-limit:]


def bundle(run_dir, workspace, archive):
    """Zip reports and logs; bot databases stay out except the app's own export."""
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as z:
        for name in ('soak_summary.json', 'samples.jsonl', 'fleet.json', 'paper_snapshot.zip'):
            if (run_dir / name).is_file():
                z.write(run_dir / name, name)
        session = run_dir / 'session'
        if session.is_dir():
            for path in sorted(session.iterdir()):
                if path.is_file():
                    z.writestr('session/' + path.name, _tail(path))
        for name in ('market_hub.log', 'runtime_service.log'):
            if (workspace / name).is_file():
                z.writestr('logs/' + name, _tail(workspace / name, 20_000_000))
        bots = workspace / 'MY_BOTS'
        if bots.is_dir():
            # Bots live in MY_BOTS/<STRATEGY>/<key>/.
            for name in ('console.log', 'engine.log'):
                for path in sorted(bots.rglob(name)):
                    if path.is_file() and not path.is_symlink():
                        rel = path.relative_to(bots).as_posix()
                        z.writestr('logs/bots/' + rel, _tail(path))


def run(output_root, *, minutes=40, scale='normal', every=15, get=None, session_cls=None,
        clock=time.time, sleep=time.sleep):
    if not 5 <= minutes <= 240:
        raise ValueError('minutes must be between 5 and 240')
    if not 5 <= every <= 120:
        raise ValueError('every must be between 5 and 120 seconds')
    if scale not in SCALES:
        raise ValueError('scale must be one of ' + ', '.join(SCALES))
    if session_cls is None:
        from tools.acceptance_session import AcceptanceSession as session_cls
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    run_dir = Path(output_root).resolve() / ('soak_' + stamp)
    run_dir.mkdir(parents=True, exist_ok=False)
    workspace = run_dir / 'workspace'
    summary = dict(kind='BCC PAPER fleet soak', mode='PAPER', real_orders=False,
                   release_ready=False, scale=scale, minutes=minutes, every_s=every,
                   started=datetime.now().isoformat(timespec='seconds'))
    try:
        tickers = fetch_tickers(get)
    except Exception as exc:
        tickers = {}
        summary['tickers_error'] = f'{type(exc).__name__}: {exc}'
    symbols = pick_symbols(tickers, scale)
    bots = fleet(symbols)
    summary['symbols'] = symbols
    atomic_json(run_dir / 'fleet.json', [dict(kind=k, name=c['name'], strategy=c['strategy'],
                                              symbols=c['symbols']) for k, c in bots])
    print(f'BCC soak: {len(bots)} PAPER bots, '
          f'{len({s for _, c in bots for s in c["symbols"]})} coins, {minutes} min. '
          f'Folder: {run_dir}', flush=True)
    samples = []
    created = []
    interrupted = False
    try:
        with session_cls(workspace, run_dir / 'session', timeout=60) as session:
            try:
                for kind, cfg in bots:
                    folder = session.owner.create_bot(cfg)
                    session.owner.request_start(folder)
                    created.append((kind, cfg, Path(folder)))
                print('All bots started. Watching prices and candles; Ctrl+C stops early.', flush=True)
                begin = clock()
                deadline = begin + minutes * 60
                samples_path = run_dir / 'samples.jsonl'
                with samples_path.open('w', encoding='utf-8') as out:
                    while clock() < deadline:
                        now = clock()
                        for kind, cfg, folder in created:
                            row_base = dict(t=round(now, 1), bot=folder.name, kind=kind)
                            try:
                                if not paper_account_present(folder):
                                    rows = [dict(row_base, error='account not ready yet')]
                                else:
                                    coin_rows, _ = sample_bot(Store(folder), cfg['symbols'], now)
                                    rows = [dict(row_base, **r) for r in coin_rows]
                            except Exception as exc:
                                rows = [dict(row_base, error=f'{type(exc).__name__}: {exc}'[:300])]
                            for row in rows:
                                samples.append(row)
                                out.write(json.dumps(row, ensure_ascii=False) + '\n')
                        out.flush()
                        done = int((clock() - begin) // 60)
                        print(f'  {done}/{minutes} min, {len(samples)} records', flush=True)
                        sleep(every)
            except KeyboardInterrupt:
                interrupted = True
                print('Stopped early by Ctrl+C. Stopping bots...', flush=True)
            finally:
                try:
                    from bcc.support import export_current_report
                    export_current_report(workspace, run_dir / 'paper_snapshot.zip', allow_empty=True,
                                          session_info={'fleet_soak': True, 'read_only': True})
                except Exception as exc:
                    summary['snapshot_error'] = f'{type(exc).__name__}: {exc}'
                print('Stopping bots and the private Market Data Hub...', flush=True)
    except Exception as exc:
        summary['error'] = f'{type(exc).__name__}: {exc}'
        summary['traceback'] = traceback.format_exc()[-12000:]
    summary['interrupted'] = interrupted
    summary['bots'] = len(created)
    summary['finished'] = datetime.now().isoformat(timespec='seconds')
    summary.update(analyze(samples))
    summary['hub_ws_health'] = hub_health(workspace / 'market_hub.log')
    session_file = run_dir / 'session' / 'session.json'
    if session_file.is_file():
        cleanup = json.loads(session_file.read_text(encoding='utf-8'))
        summary['cleanup'] = {k: cleanup.get(k) for k in ('status', 'services_retired', 'bots_stopped', 'errors')}
    atomic_json(run_dir / 'soak_summary.json', summary)
    archive = Path(output_root).resolve() / f'BCC_FLEET_SOAK_{stamp}.zip'
    bundle(run_dir, workspace, archive)
    summary['archive'] = str(archive)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--output-root', type=Path, required=False,
                        help='Folder for soak runs and the report ZIP')
    parser.add_argument('--minutes', type=int, default=40)
    parser.add_argument('--scale', choices=sorted(SCALES), default='normal')
    parser.add_argument('--every', type=int, default=15, help='Seconds between samples')
    parser.add_argument('--analyze', type=Path, help='Only summarize an existing samples.jsonl')
    args = parser.parse_args(argv)
    if args.analyze:
        rows = [json.loads(line) for line in args.analyze.read_text(encoding='utf-8').splitlines() if line]
        print(json.dumps(analyze(rows)['findings'], ensure_ascii=False, indent=1))
        return 0
    if args.output_root is None:
        parser.error('--output-root is required')
    summary = run(args.output_root, minutes=args.minutes, scale=args.scale, every=args.every)
    print(json.dumps({k: summary.get(k) for k in ('verdict', 'bots', 'interrupted', 'error')},
                     ensure_ascii=False), flush=True)
    findings = summary.get('findings', {})
    print('Verdict:', summary.get('verdict'), flush=True)
    if findings.get('read_errors'):
        print('Bots whose PAPER state could not be read at some samples:',
              len(findings['read_errors']), flush=True)
    print('Open positions with stale prices:', len(findings.get('held_stale', [])), flush=True)
    print('Coins never priced:', len(findings.get('never_priced', [])), flush=True)
    print('Coins with lagging candles:', len(findings.get('candles_lagging', [])), flush=True)
    print('REPORT ZIP:', summary['archive'], flush=True)
    return 0 if not summary.get('error') else 1


if __name__ == '__main__':
    sys.exit(main())
