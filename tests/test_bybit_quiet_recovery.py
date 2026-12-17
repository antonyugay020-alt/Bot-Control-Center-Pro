"""Independent clocks and quiet-symbol recovery through genuine WS events."""
import json

import pytest

from bcc.ws_quotes import BybitQuoteStream, StreamUnavailable


class Socket:
    def __init__(self):
        self.sent = []
        self.closed = False

    def send(self, data):
        self.sent.append(json.loads(data))

    def close(self):
        self.closed = True


def setup():
    clock = [1763000000., 100.]
    socket = Socket()
    stream = BybitQuoteStream(wall=lambda: clock[0], monotonic=lambda: clock[1])
    stream.subscribe('ADAUSDT')
    generation = stream.connect(socket)
    return clock, socket, stream, generation


def feed(stream, generation, stamp, kind='delta', **fields):
    return stream.ingest({'type': kind, 'topic': 'tickers.ADAUSDT',
                          'ts': int(stamp * 1000), 'data': fields}, generation=generation)


def advance(clock, seconds):
    clock[0] += seconds
    clock[1] += seconds


def test_quiet_mark_recovery_requests_new_snapshot_without_renewing_old_evidence():
    c, socket, stream, gen = setup()
    assert feed(stream, gen, c[0], 'snapshot', bid1Price='.4', ask1Price='.41', markPrice='.405')
    advance(c, 3)
    assert stream.refresh_stale_marks(['ADAUSDT']) == 1
    assert socket.sent == [
        {'op': 'unsubscribe', 'args': ['tickers.ADAUSDT']},
        {'op': 'subscribe', 'args': ['tickers.ADAUSDT']}]
    with pytest.raises(StreamUnavailable):
        stream.mark('ADAUSDT')
    assert stream.refresh_stale_marks(['ADAUSDT']) == 0
    # Only a real response restores the collateral observation.
    assert feed(stream, gen, c[0], 'snapshot', bid1Price='.4', ask1Price='.41', markPrice='.405')
    for _ in range(24):
        advance(c, 1)
        assert stream.refresh_stale_marks(['ADAUSDT']) == 1
        # Proactive recovery: previous observation is still genuinely fresh.
        assert stream.mark('ADAUSDT')[1] == pytest.approx(c[0] - 1)
        assert feed(stream, gen, c[0], 'snapshot', bid1Price='.4', ask1Price='.41', markPrice='.405')
        assert stream.mark('ADAUSDT')[1] == pytest.approx(c[0])


def test_partial_delta_confirms_untouched_side_while_socket_is_live():
    c, _, stream, gen = setup()
    assert feed(stream, gen, c[0], 'snapshot', bid1Price='.4', ask1Price='.41')
    advance(c, 2.1)
    # Bybit sends only changed fields, so the omitted ask is unchanged.
    assert feed(stream, gen, c[0], bid1Price='.401')
    assert stream.quote('ADAUSDT')[:2] == (.401, .41)
    advance(c, 2.1)
    # Socket silence expires everything; nothing is carried forward.
    with pytest.raises(StreamUnavailable):
        stream.quote('ADAUSDT')
    advance(c, .1)
    assert feed(stream, gen, c[0], ask1Price='.411')
    assert stream.quote('ADAUSDT')[:2] == (.401, .411)


def test_newer_quote_does_not_discard_independently_ordered_mark():
    c, _, stream, gen = setup()
    assert feed(stream, gen, c[0], 'snapshot', bid1Price='.4', ask1Price='.41', markPrice='.405')
    advance(c, 1)
    assert feed(stream, gen, c[0], bid1Price='.401')
    assert feed(stream, gen, c[0] - .5, markPrice='.406')
    assert stream.mark('ADAUSDT')[0] == .406
    # Replayed marks cannot refresh their independent receipt clock.
    advance(c, 1.1)
    assert not feed(stream, gen, c[0] - 1.6, markPrice='.406')


def test_mark_delta_keeps_quote_while_socket_is_live():
    c, _, stream, gen = setup()
    assert feed(stream, gen, c[0], 'snapshot', bid1Price='.4', ask1Price='.41')
    advance(c, 2.1)
    assert feed(stream, gen, c[0], bid1Price='.401', markPrice='.405')
    assert stream.mark('ADAUSDT')[0] == .405
    assert stream.quote('ADAUSDT')[:2] == (.401, .41)


def test_failed_recovery_closes_owned_socket_and_revokes_generation():
    c, socket, stream, gen = setup()
    advance(c, 3)
    def broken(data):
        raise OSError('socket closed')
    socket.send = broken
    with pytest.raises(StreamUnavailable, match='refresh'):
        stream.refresh_stale_marks(['ADAUSDT'])
    assert socket.closed
    assert not feed(stream, gen, c[0], markPrice='.405')


def test_fresh_mark_does_not_hide_long_silent_bid_ask_from_snapshot_recovery():
    c, socket, stream, gen = setup()
    advance(c, 3)
    assert feed(stream, gen, c[0], 'snapshot', bid1Price='.4', ask1Price='.41', markPrice='.405')
    for step in range(20):
        advance(c, 1.01)
        assert feed(stream, gen, c[0], markPrice=f'.4{step:02d}')
    # bid/ask are confirmed by the live socket but their own evidence is
    # now older than the refresh horizon: a real snapshot is requested.
    assert stream.refresh_stale_marks(['ADAUSDT']) == 1
    assert len(socket.sent) == 2
    assert stream.mark('ADAUSDT')[0] == .419
    # During the resubscribe nothing is confirmed by other frames.
    advance(c, 2.1)
    assert feed(stream, gen, c[0], markPrice='.42')
    with pytest.raises(StreamUnavailable):
        stream.quote('ADAUSDT')
    assert feed(stream, gen, c[0], 'snapshot', bid1Price='.4', ask1Price='.41', markPrice='.42')
    assert stream.quote('ADAUSDT')[:2] == (.4, .41)


def test_initial_grace_and_recovery_batching_remain_bounded_for_fleet():
    c, socket, stream, _ = setup()
    symbols = [f'COIN{i}USDT' for i in range(120)]
    stream.subscribe_many(symbols)
    socket.sent.clear()
    assert stream.refresh_stale_marks(symbols) == 0
    advance(c, 3)
    # Scan demand must be drained fairly in bounded batches, not 120
    # simultaneous unsubscribe/subscribe requests on one control socket.
    for batch in range(6):
        assert stream.refresh_stale_marks(symbols) == 20
        assert len(socket.sent) == 4 * (batch + 1)
    assert len(socket.sent) == 24
    assert all(len(row['args']) == 10 for row in socket.sent)
    refreshed = [
        topic for item in socket.sent if item['op'] == 'subscribe'
        for topic in item['args']
    ]
    assert len(refreshed) == len(set(refreshed)) == 120
    assert stream.refresh_stale_marks(symbols) == 0


def test_first_exchange_snapshot_ends_handshake_grace_before_mark_expires():
    c, socket, stream, gen = setup()
    assert feed(stream, gen, c[0], 'snapshot', bid1Price='.4', ask1Price='.41', markPrice='.405')
    advance(c, 1.1)
    assert stream.refresh_stale_marks(['ADAUSDT']) == 1
    assert len(socket.sent) == 2
    assert stream.mark('ADAUSDT')[0] == .405


def test_independent_quiet_mark_recovers_through_real_hub_sqlite(tmp_path, monkeypatch):
    from bcc import market_clock
    from bcc.market import PublicData, DataUnavailable
    from bcc.market_hub import MarketDataHub
    c, _, stream, gen = setup()
    monkeypatch.setattr(market_clock, 'utc_bounds', lambda: (c[0], c[0]))
    path = tmp_path / 'isolated_cache.sqlite'
    url = 'https://api.bybit.com/v5/market/tickers'
    params = {'category': 'linear', 'symbol': 'ADAUSDT'}
    producer = PublicData(quote_stream=stream)
    hub = MarketDataHub(path, source=producer)
    reader = None
    try:
        hub.registry.subscribe(url, params)
        assert hub.acquire_leadership()
        assert feed(stream, gen, c[0], 'snapshot', bid1Price='.4', ask1Price='.41', markPrice='.405')
        assert hub.publish_ws_event('tickers', 'ADAUSDT')
        monkeypatch.setenv('BCC_PUBLIC_CACHE', str(path))
        monkeypatch.setenv('BCC_MARKET_HUB_MODE', 'client')
        monkeypatch.setenv('BCC_BYBIT_WS_QUOTES', '1')
        reader = PublicData()
        def forbidden(*args, **kwargs):
            raise AssertionError('REST must never replace an independent WS observation')
        monkeypatch.setattr(reader.session, 'get', forbidden)
        assert reader._ws_position_mark('ADAUSDT')['bid'] == .405
        advance(c, 2.1)
        # Updated bid plus real mark; the untouched ask is unchanged on the
        # same live socket and stays served from WS, never from REST.
        assert feed(stream, gen, c[0], bid1Price='.401', markPrice='.406')
        assert hub.publish_ws_event('tickers', 'ADAUSDT')
        assert reader._ws_position_mark('ADAUSDT')['bid'] == .406
        row = reader.get(url, params)['result']['list'][0]
        assert (float(row['bid1Price']), float(row['ask1Price'])) == (.401, .41)
        advance(c, 2.5)
        # Socket silence: the producer refuses to publish the old evidence.
        assert not hub.publish_ws_event('tickers', 'ADAUSDT')
        stream.disconnect()
        assert not hub.publish_ws_event('tickers', 'ADAUSDT')
        gen = stream.connect()
        assert feed(stream, gen, c[0], 'snapshot', bid1Price='.401', ask1Price='.411', markPrice='.407')
        assert hub.publish_ws_event('tickers', 'ADAUSDT')
        assert reader._ws_position_mark('ADAUSDT')['bid'] == .407
        assert reader.get(url, params)['_bcc_ws_quote'] is True
    finally:
        if reader is not None:
            reader.close()
        hub.close()
        producer.close()


def test_hub_recovers_between_registry_scans_without_extra_sqlite_fanout(tmp_path, monkeypatch):
    from bcc.market import PublicData
    from bcc.market_hub import MarketDataHub
    c, socket, stream, gen = setup()
    source = PublicData(quote_stream=stream)
    hub = MarketDataHub(tmp_path / 'isolated.sqlite', source=source)
    calls = []
    original_scan = hub.registry.active_bybit_symbols
    def scan():
        calls.append(c[1])
        return original_scan()
    monkeypatch.setattr(hub.registry, 'active_bybit_symbols', scan)
    try:
        hub.registry.subscribe('https://api.bybit.com/v5/market/tickers',
                               {'category': 'linear', 'symbol': 'ADAUSDT'})
        assert hub.acquire_leadership()
        monkeypatch.setattr('bcc.market_hub.time.monotonic', lambda: c[1])
        assert feed(stream, gen, c[0], 'snapshot', bid1Price='.4', ask1Price='.41', markPrice='.405')
        hub.subscribe_active_websockets()
        advance(c, .8)
        assert feed(stream, gen, c[0], 'snapshot', bid1Price='.4', ask1Price='.41', markPrice='.405')
        advance(c, .2)
        hub.subscribe_active_websockets()
        before = len(socket.sent)
        advance(c, .81)
        hub.subscribe_active_websockets()
        assert len(socket.sent) == before + 2
        assert len(calls) == 2  # SQLite discovery stays at one-second cadence.
        assert stream.mark('ADAUSDT')[1] == pytest.approx(c[0] - 1.01)
        advance(c, .1)
        hub.subscribe_active_websockets()
        assert len(socket.sent) == before + 2
    finally:
        hub.close()
        source.close()
