"""PAPER fleet soak: coin choice, sampling, findings and the report ZIP."""
import json
import zipfile
from pathlib import Path

import pytest

from tools import paper_fleet_soak as soak


def _tickers():
    rows = {s: 1e9 for s in soak.LIQUID}
    rows.update({'AUSDT': 10.0, '4USDT': 20.0})
    rows.update({f'Q{i}USDT': 100.0 + i for i in range(20)})
    rows.update({f'M{i}USDT': 1e5 + i for i in range(700)})
    return rows


def test_fetch_tickers_keeps_only_traded_valid_linear_usdt_perpetuals():
    tickers = {'retCode': 0, 'result': {'list': [
        {'symbol': 'BTCUSDT', 'turnover24h': '5', 'lastPrice': '1'},
        {'symbol': 'ETHUSDT', 'turnover24h': '7', 'lastPrice': '1'},
        {'symbol': 'MOONSHOTUSDT', 'turnover24h': '9', 'lastPrice': '1'},
        {'symbol': 'DEADUSDT', 'turnover24h': '0', 'lastPrice': '1'},
        {'symbol': 'BTCPERP', 'turnover24h': '5', 'lastPrice': '1'},
        {'symbol': 'BADUSDT', 'turnover24h': 'x', 'lastPrice': '1'},
    ]}}
    pages = [
        {'retCode': 0, 'result': {'nextPageCursor': 'p2', 'list': [
            {'symbol': 'BTCUSDT', 'contractType': 'LinearPerpetual',
             'status': 'Trading', 'quoteCoin': 'USDT'},
            {'symbol': 'MOONSHOTUSDT', 'contractType': 'LinearFutures',
             'status': 'Trading', 'quoteCoin': 'USDT'},
        ]}},
        {'retCode': 0, 'result': {'nextPageCursor': '', 'list': [
            {'symbol': 'ETHUSDT', 'contractType': 'LinearPerpetual',
             'status': 'Trading', 'quoteCoin': 'USDT'},
        ]}},
    ]

    class Response:
        def __init__(self, body):
            self.body = body

        def raise_for_status(self):
            pass

        def json(self):
            return self.body
    calls = []

    def get(url, params=None, timeout=None):
        calls.append((url, dict(params)))
        return Response(tickers if url == soak.TICKERS_URL else pages.pop(0))
    assert soak.fetch_tickers(get) == {'BTCUSDT': 5.0, 'ETHUSDT': 7.0}
    assert calls == [
        (soak.TICKERS_URL, {'category': 'linear'}),
        (soak.INSTRUMENTS_URL, {'category': 'linear', 'limit': 1000}),
        (soak.INSTRUMENTS_URL, {'category': 'linear', 'limit': 1000, 'cursor': 'p2'}),
    ]


def test_fetch_tickers_fails_when_perpetual_list_is_refused():
    class Response:
        def __init__(self, body):
            self.body = body

        def raise_for_status(self):
            pass

        def json(self):
            return self.body

    def get(url, params=None, timeout=None):
        if url == soak.TICKERS_URL:
            return Response({'retCode': 0, 'result': {'list': []}})
        return Response({'retCode': 10006})
    with pytest.raises(ValueError):
        soak.fetch_tickers(get)


@pytest.mark.parametrize('scale', sorted(soak.SCALES))
def test_coin_pools_include_known_quiet_coins_and_do_not_overlap(scale):
    picked = soak.pick_symbols(_tickers(), scale)
    plan = soak.SCALES[scale]
    assert picked['source'] == 'bybit_tickers'
    assert picked['quiet'][:2] == ['AUSDT', '4USDT'] and len(picked['quiet']) == plan['quiet']
    assert len(picked['liquid']) == plan['liquid'] and set(picked['liquid']) <= set(soak.LIQUID)
    scanned = [s for chunk in picked['scanners'] for s in chunk]
    assert len(picked['scanners']) == plan['scanners']
    assert all(len(chunk) == plan['scanner_coins'] for chunk in picked['scanners'])
    groups = [set(picked['liquid']), set(picked['quiet']), set(scanned)]
    assert sum(map(len, groups)) == len(set().union(*groups))
    assert set(picked['grid']) <= set(picked['liquid'])


def test_fallback_without_ticker_list_still_builds_a_paper_fleet():
    picked = soak.pick_symbols({}, 'normal')
    assert picked['source'] == 'fallback_list' and 'AUSDT' in picked['quiet']
    bots = soak.fleet(picked)
    assert bots and all(cfg['mode'] == 'PAPER' for _, cfg in bots)


def test_normal_fleet_is_paper_with_immediate_dca_grid_and_scanners():
    bots = soak.fleet(soak.pick_symbols(_tickers(), 'normal'))
    kinds = [k for k, _ in bots]
    assert kinds.count('dca_liquid') == 6 and kinds.count('dca_quiet') == 6
    assert kinds.count('grid') == 3 and kinds.count('scanner') == 2
    for kind, cfg in bots:
        assert cfg['mode'] == 'PAPER' and cfg['exchange'] == 'BYBIT_LINEAR'
        if kind.startswith('dca'):
            assert cfg['sections'][0]['entry_mode'] == 'immediate'
        if kind == 'grid':
            assert cfg['grid']['mode'] == 'veles'


class FakeStore:
    def __init__(self, state):
        self.state = state

    def read(self, include_charts=True):
        assert include_charts
        return self.state


def test_sample_rows_report_mark_age_candle_lag_holding_and_diagnostics():
    now = 10_000.0
    state = {
        'positions': {'p': {'symbol': 'AUSDT'}},
        'marks': {'AUSDT': {'at': now - 7.5}, 'BTCUSDT': {'at': now - 1}},
        'charts': {'BTCUSDT': [{'t': (now - 120) * 1000}]},
        'diagnostics': {'AUSDT': [{'section': 'Свечи', 'reason': 'Нет истории'}]},
    }
    rows, meta = soak.sample_bot(FakeStore(state), ['AUSDT', 'BTCUSDT', '4USDT'], now)
    by = {r['sym']: r for r in rows}
    assert meta == {'positions': 1}
    assert by['AUSDT'] == dict(sym='AUSDT', held=True, mark_age=7.5, candle_lag=None, diag=['Нет истории'])
    assert by['BTCUSDT']['mark_age'] == 1 and by['BTCUSDT']['candle_lag'] == 60
    assert by['4USDT']['mark_age'] is None and by['4USDT']['held'] is False


def test_analysis_skips_warmup_and_names_every_kind_of_miss():
    rows = []
    for t in (0, 60, 200, 215):
        rows.append(dict(t=t, bot='b1', kind='dca_quiet', sym='AUSDT', held=True,
                         mark_age=30.0 if t >= 200 else 1, candle_lag=10, diag=[]))
        rows.append(dict(t=t, bot='b1', kind='dca_quiet', sym='4USDT', held=False,
                         mark_age=None, candle_lag=None, diag=['Нет стакана']))
        rows.append(dict(t=t, bot='b2', kind='dca_liquid', sym='BTCUSDT', held=True,
                         mark_age=0.5, candle_lag=400 if t == 215 else 20, diag=[]))
    rows.append(dict(t=200, bot='b3', kind='grid', error='OperationalError: locked'))
    result = soak.analyze(rows)
    f = result['findings']
    assert result['verdict'] == 'MISSES_FOUND'
    assert f['held_stale'] == [dict(sym='AUSDT', count=2, samples=2)]
    assert f['never_priced'] == ['4USDT'] and f['never_candles'] == ['4USDT']
    assert f['candles_lagging'] == [dict(sym='BTCUSDT', count=1, samples=2)]
    assert f['top_diagnostics'] == {'Нет стакана': 2}
    assert f['read_errors'] == {'b3': 1}
    assert result['per_coin']['AUSDT']['max_held_age'] == 30.0


def test_analysis_without_judged_samples_is_no_data_not_a_pass():
    assert soak.analyze([])['verdict'] == 'NO_DATA'
    rows = [dict(t=0, bot='b', kind='scanner', sym='X', held=False, mark_age=1, candle_lag=1, diag=[])]
    assert soak.analyze(rows)['verdict'] == 'NO_DATA'
    rows.append(dict(t=500, bot='b', kind='scanner', sym='X', held=False, mark_age=1, candle_lag=1, diag=[]))
    assert soak.analyze(rows)['verdict'] == 'NO_MISSES_SEEN'


def test_hub_health_reads_last_json_records(tmp_path):
    log = tmp_path / 'market_hub.log'
    log.write_text('start\nMarket Hub WS health: {"a": 1}\nMarket Hub WS health: {bad\n'
                   'Market Hub WS health: {"a": 2}\n', encoding='utf-8')
    assert soak.hub_health(log) == [{'a': 1}, {'a': 2}]
    assert soak.hub_health(tmp_path / 'missing.log') == []


def _fake_session(created, stop_after=None):
    class Owner:
        def __init__(self, root):
            self.root = root

        def create_bot(self, cfg):
            folder = self.root / 'MY_BOTS' / cfg['strategy'] / f'bot{len(created)}'
            folder.mkdir(parents=True)
            (folder / 'console.log').write_text('worker log', encoding='utf-8')
            created.append(cfg)
            return folder

        def request_start(self, folder):
            pass

    class Session:
        def __init__(self, root, output, timeout=30):
            self.root, self.output = Path(root), Path(output)

        def __enter__(self):
            self.root.mkdir(parents=True)
            self.output.mkdir(parents=True)
            (self.root / 'market_hub.log').write_text('Market Hub WS health: {"q": 1}\n', encoding='utf-8')
            self.owner = Owner(self.root)
            return self

        def __exit__(self, *exc):
            (self.output / 'session.json').write_text(json.dumps(
                {'status': 'STOPPED_STATE_PRESERVED', 'services_retired': True,
                 'bots_stopped': len(created), 'errors': []}), encoding='utf-8')
            (self.output / 'runtime.log').write_text('runtime', encoding='utf-8')
            return False
    return Session


def test_run_samples_every_bot_stops_the_session_and_zips_the_report(tmp_path, monkeypatch):
    created = []
    now = [1_000_000.0]
    monkeypatch.setattr(soak, 'paper_account_present', lambda folder: True)

    def store(folder):
        return FakeStore({'positions': {}, 'marks': {}, 'charts': {}, 'diagnostics': {}})
    monkeypatch.setattr(soak, 'Store', store)
    monkeypatch.setattr('bcc.support.export_current_report',
                        lambda root, target, **k: Path(target).write_bytes(b'zip'))

    def sleep(seconds):
        now[0] += seconds

    summary = soak.run(tmp_path / 'out', minutes=5, scale='small', every=60,
                       get=lambda *a, **k: (_ for _ in ()).throw(OSError('offline')),
                       session_cls=_fake_session(created), clock=lambda: now[0], sleep=sleep)
    assert summary['mode'] == 'PAPER' and summary['real_orders'] is False
    assert summary['tickers_error'].startswith('OSError') and summary['symbols']['source'] == 'fallback_list'
    assert summary['bots'] == len(created) == len(soak.fleet(soak.pick_symbols({}, 'small')))
    assert summary['cleanup']['status'] == 'STOPPED_STATE_PRESERVED'
    assert summary['verdict'] == 'MISSES_FOUND'  # nothing was ever priced
    assert summary['hub_ws_health'] == [{'q': 1}]
    with zipfile.ZipFile(summary['archive']) as z:
        names = set(z.namelist())
        assert {'soak_summary.json', 'samples.jsonl', 'fleet.json', 'paper_snapshot.zip',
                'session/session.json', 'session/runtime.log', 'logs/market_hub.log',
                'logs/bots/VELES/bot0/console.log'} <= names
        lines = z.read('samples.jsonl').decode('utf-8').splitlines()
        assert len(lines) == 5 * sum(len(cfg['symbols']) for cfg in created)


def test_ctrl_c_still_stops_bots_and_writes_the_zip(tmp_path, monkeypatch):
    created = []
    monkeypatch.setattr(soak, 'paper_account_present', lambda folder: False)
    monkeypatch.setattr('bcc.support.export_current_report', lambda *a, **k: None)

    def sleep(seconds):
        raise KeyboardInterrupt
    summary = soak.run(tmp_path / 'out', minutes=5, scale='small', every=15,
                       get=lambda *a, **k: (_ for _ in ()).throw(OSError('offline')),
                       session_cls=_fake_session(created), sleep=sleep)
    assert summary['interrupted'] is True and summary['cleanup']['bots_stopped'] == len(created)
    assert Path(summary['archive']).is_file()


def test_bounds_and_fresh_folder_are_enforced(tmp_path):
    with pytest.raises(ValueError):
        soak.run(tmp_path, minutes=1)
    with pytest.raises(ValueError):
        soak.run(tmp_path, every=1)
    with pytest.raises(ValueError):
        soak.run(tmp_path, scale='huge')


def test_soak_dca_bots_can_afford_their_first_deal_with_fees():
    # Fourth soak: 100% of a 100 USDT deposit at 1x left no room for fees,
    # so DCA bots stayed out of the market and never exercised marks.
    symbols = dict(source='bybit', liquid=['BTCUSDT'], quiet=['QUSDT'], grid=[], scanners=[])
    dca = [cfg for kind, cfg in soak.fleet(symbols) if kind.startswith('dca_')]
    assert len(dca) == 2
    for cfg in dca:
        assert cfg['capital'] >= 1000
        assert cfg['settings']['allocation_pct'] < 100
        assert cfg['settings']['leverage'] == 1.0


def test_soak_grid_levels_clear_the_exchange_minimum():
    # Fifth soak: 100 USDT over 11 levels put BTC and ETH grid orders below
    # the exchange minimum, so those grids never opened a level.
    symbols = dict(source='bybit', liquid=[], quiet=[], grid=['BTCUSDT'], scanners=[])
    grids = [cfg for kind, cfg in soak.fleet(symbols) if kind == 'grid']
    assert grids and all(cfg['capital'] >= 1000 for cfg in grids)
