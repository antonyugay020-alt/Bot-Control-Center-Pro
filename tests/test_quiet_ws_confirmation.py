"""Quiet coins stay available while the same Bybit socket is alive.

Bybit public WS pushes a ticker delta only for fields that changed and a
kline row only when the candle changed. Before this fix every quiet coin
expired two seconds after its own last frame, the stream re-requested
snapshots for hundreds of coins and the Hub fell back to REST, which then
starved candle history. These tests pin the new contract and simulate a large
fleet offline (the exchange is not reachable from CI).
"""
import json

import pytest

from bcc.ws_klines import BybitKlineWS
from bcc.ws_quotes import (BybitQuoteStream, StreamUnavailable,
                           QUIET_MAX_SILENCE, QUIET_REFRESH_AFTER)


class Socket:
    def __init__(self):
        self.sent = []

    def send(self, data):
        self.sent.append(json.loads(data))

    def close(self):
        pass


class Clock:
    def __init__(self):
        self.wall = 1763000000.
        self.mono = 500.

    def tick(self, seconds):
        self.wall += seconds
        self.mono += seconds


def ticker(stream, clock, gen, symbol, kind='delta', **fields):
    return stream.ingest({'type': kind, 'topic': f'tickers.{symbol}',
                          'ts': int(clock.wall * 1000),
                          'data': {'symbol': symbol, **fields}}, generation=gen)


def snapshot(stream, clock, gen, symbol, price='1'):
    p = float(price)
    return ticker(stream, clock, gen, symbol, 'snapshot', bid1Price=str(p),
                  ask1Price=str(p * 1.001), markPrice=str(p * 1.0005))


def quote_stream(symbols, **kw):
    clock = Clock()
    socket = Socket()
    updates = []
    stream = BybitQuoteStream(wall=lambda: clock.wall, monotonic=lambda: clock.mono,
                              on_update=lambda kind, s: updates.append(s), **kw)
    stream.subscribe_many(symbols)
    gen = stream.connect(socket)
    for s in symbols:
        assert snapshot(stream, clock, gen, s)
    return clock, socket, stream, gen, updates


def test_quiet_coin_stays_available_while_other_topics_flow():
    clock, _, stream, gen, _ = quote_stream(['BTCUSDT', 'QUIETUSDT'])
    for step in range(100):           # 10 s of BTC deltas, QUIET silent
        clock.tick(.1)
        assert ticker(stream, clock, gen, 'BTCUSDT', bid1Price=str(1 + step / 1e4),
                      markPrice=str(1 + step / 1e4))
        bid, ask, at = stream.quote('QUIETUSDT')
        assert (bid, ask) == (1., 1.001)
        assert clock.wall - at <= .4      # proven by the socket, 300 ms margin
        assert stream.mark('QUIETUSDT')[0] == pytest.approx(1.0005)


def test_whole_socket_silence_still_expires_everything():
    clock, _, stream, gen, _ = quote_stream(['BTCUSDT', 'QUIETUSDT'])
    clock.tick(1)
    assert ticker(stream, clock, gen, 'BTCUSDT', bid1Price='1.0001')
    clock.tick(2.1)
    for symbol in ('BTCUSDT', 'QUIETUSDT'):
        with pytest.raises(StreamUnavailable):
            stream.quote(symbol)
        with pytest.raises(StreamUnavailable):
            stream.mark(symbol)


def test_confirmation_never_crosses_a_reconnect():
    clock, socket, stream, gen, _ = quote_stream(['BTCUSDT', 'QUIETUSDT'])
    stream.disconnect()
    new = stream.connect(socket)
    clock.tick(.1)
    assert snapshot(stream, clock, new, 'BTCUSDT')
    with pytest.raises(StreamUnavailable):
        stream.quote('QUIETUSDT')
    # A frame from the old socket can neither be ingested nor confirm.
    assert not ticker(stream, clock, gen, 'QUIETUSDT', bid1Price='2')


def test_long_silent_coin_gets_resnapshot_and_confirmation_ends():
    clock, socket, stream, gen, _ = quote_stream(['BTCUSDT', 'QUIETUSDT'])
    socket.sent.clear()
    requested_at = None
    while clock.mono < 500 + QUIET_MAX_SILENCE + 1:
        clock.tick(.5)
        assert ticker(stream, clock, gen, 'BTCUSDT', markPrice=str(clock.mono))
        if stream.refresh_stale_marks(['QUIETUSDT']) and requested_at is None:
            requested_at = clock.mono - 500
    # The resnapshot is asked for once own silence passes the refresh horizon.
    assert QUIET_REFRESH_AFTER <= requested_at < QUIET_REFRESH_AFTER + 1.5
    assert socket.sent[:2] == [{'op': 'unsubscribe', 'args': ['tickers.QUIETUSDT']},
                               {'op': 'subscribe', 'args': ['tickers.QUIETUSDT']}]
    # No answer arrived: during the resubscribe nothing is confirmed.
    with pytest.raises(StreamUnavailable):
        stream.quote('QUIETUSDT')
    assert snapshot(stream, clock, gen, 'QUIETUSDT', '1.2')
    assert stream.quote('QUIETUSDT')[:2] == (1.2, pytest.approx(1.2012))


def test_quiet_coins_are_republished_for_the_shared_cache():
    symbols = ['BTCUSDT'] + [f'Q{i}USDT' for i in range(30)]
    clock, _, stream, gen, updates = quote_stream(symbols)
    updates.clear()
    for _ in range(40):               # 4 s
        clock.tick(.1)
        ticker(stream, clock, gen, 'BTCUSDT', markPrice=str(clock.mono))
    quiet = [u for u in updates if u != 'BTCUSDT']
    # Every quiet coin re-notified at least every QUIET_NOTIFY_INTERVAL (.75 s)
    # plus one sweep, and never more often than the interval.
    for s in symbols[1:]:
        assert 4 <= quiet.count(s) <= 6


def test_recovery_lane_keeps_strict_own_frame_rule():
    clock, _, stream, gen, _ = quote_stream(['BTCUSDT', 'QUIETUSDT'],
                                            mark_only_recovery=True)
    for _ in range(25):
        clock.tick(.1)
        ticker(stream, clock, gen, 'BTCUSDT', markPrice=str(clock.mono))
    with pytest.raises(StreamUnavailable):
        stream.mark('QUIETUSDT')


def simulate_quote_fleet(stream_cls=BybitQuoteStream, *, coins=800, seconds=60.,
                         scan=.5, answer_delay=.2):
    """One liquid coin and many quiet ones on one socket, with an exchange
    that answers every snapshot request after ``answer_delay`` seconds.

    Returns (worst availability share after warm-up, snapshot topics asked).
    Works with the pre-fix class too, so both can be compared.
    """
    symbols = ['BTCUSDT'] + [f'C{i:04d}USDT' for i in range(coins - 1)]
    clock = Clock()
    socket = Socket()
    stream = stream_cls(wall=lambda: clock.wall, monotonic=lambda: clock.mono)
    stream.subscribe_many(symbols)
    gen = stream.connect(socket)
    for s in symbols:
        snapshot(stream, clock, gen, s)
    pending, answered, worst, asked = [], 0, 1., 0
    next_scan = clock.mono
    start = clock.mono
    while clock.mono - start < seconds:
        clock.tick(.1)
        ticker(stream, clock, gen, 'BTCUSDT', bid1Price=str(.99 + (clock.mono % 1) / 100))
        for item in socket.sent[answered:]:
            if item['op'] == 'subscribe':
                pending += [(clock.mono + answer_delay, t.split('.', 1)[1]) for t in item['args']]
                asked += len(item['args'])
        answered = len(socket.sent)
        due = [s for at, s in pending if at <= clock.mono]
        pending = [(at, s) for at, s in pending if at > clock.mono]
        for s in due:
            snapshot(stream, clock, gen, s)
        if clock.mono >= next_scan:
            next_scan = clock.mono + scan
            try:
                stream.refresh_stale_marks(symbols)
            except StreamUnavailable:
                pass
        if clock.mono - start > 3:
            ok = 0
            for s in symbols:
                try:
                    stream.quote(s)
                    stream.mark(s)
                    ok += 1
                except StreamUnavailable:
                    pass
            worst = min(worst, ok / len(symbols))
    return worst, asked


def test_fleet_of_quiet_coins_stays_available_with_few_snapshot_requests():
    worst, asked = simulate_quote_fleet(coins=800, seconds=60.)
    assert worst == 1.0
    # Each quiet coin needs about one resnapshot per QUIET_REFRESH_AFTER
    # seconds, not one per second as before.
    assert asked <= 800 * (60 / QUIET_REFRESH_AFTER + 1)


# --- one-minute klines -------------------------------------------------------

def kline(stream, clock, gen, symbol, start, close='1', confirm=False):
    return stream.ingest({'type': 'snapshot', 'topic': f'kline.1.{symbol}',
                          'ts': int(clock.wall * 1000), 'data': [{
                              'start': start, 'end': start + 59999, 'interval': '1',
                              'open': '1', 'high': max('1', close), 'low': min('1', close),
                              'close': close, 'volume': '1', 'confirm': confirm}]},
                         generation=gen)


def kline_stream(symbols):
    clock = Clock()
    clock.wall = 1763000080.          # 40 s into a minute
    updates = []
    stream = BybitKlineWS(wall=lambda: clock.wall, monotonic=lambda: clock.mono,
                          on_update=lambda kind, s: updates.append(s))
    stream.subscribe(symbols)
    gen = stream.connect(Socket())
    start = int(clock.wall // 60 * 60 * 1000)
    for s in symbols:
        assert kline(stream, clock, gen, s, start)
    return clock, stream, gen, start, updates


def test_quiet_forming_candle_stays_available_within_its_minute():
    clock, stream, gen, start, updates = kline_stream(['BTCUSDT', 'QUIETUSDT'])
    updates.clear()
    for _ in range(18):               # 18 s: still inside the minute
        clock.tick(1)
        assert kline(stream, clock, gen, 'BTCUSDT', start, close='1.01')
        candle = stream.get_candle('QUIETUSDT')
        assert candle.start_ms == start and candle.close == 1.
        assert clock.wall - candle.message_ms / 1000 <= .6
    assert updates.count('QUIETUSDT') >= 8


def test_candle_is_not_carried_past_its_minute_without_a_real_row():
    clock, stream, gen, start, _ = kline_stream(['BTCUSDT', 'QUIETUSDT'])
    for _ in range(31):               # cross the minute boundary by 11 s
        clock.tick(1)
        nxt = int(clock.wall // 60 * 60 * 1000)
        kline(stream, clock, gen, 'BTCUSDT', nxt, close='1.01')
    with pytest.raises(StreamUnavailable):
        stream.get_candle('QUIETUSDT')


def test_kline_socket_silence_expires_quiet_candles():
    clock, stream, gen, start, _ = kline_stream(['BTCUSDT', 'QUIETUSDT'])
    clock.tick(5)
    assert kline(stream, clock, gen, 'BTCUSDT', start, close='1.01')
    clock.tick(10.5)
    with pytest.raises(StreamUnavailable):
        stream.get_candle('QUIETUSDT')


# --- orderbook.50 ------------------------------------------------------------

def book(stream, clock, gen, symbol, seq, kind='snapshot', bid='1', ask='1.001'):
    return stream.ingest({'type': kind, 'topic': f'orderbook.50.{symbol}',
                          'ts': int(clock.wall * 1000),
                          'data': {'s': symbol, 'b': [[bid, '5']], 'a': [[ask, '5']],
                                   'u': seq, 'seq': seq}}, generation=gen)


def book_stream(symbols):
    from bcc.ws_orderbooks import BybitOrderbookWS
    clock = Clock()
    socket = Socket()
    updates = []
    stream = BybitOrderbookWS(wall=lambda: clock.wall, monotonic=lambda: clock.mono,
                              on_update=lambda kind, s: updates.append(s))
    stream.subscribe(symbols)
    gen = stream.connect(socket)
    for s in symbols:
        assert book(stream, clock, gen, s, 1)
    return clock, socket, stream, gen, updates


def test_quiet_book_stays_available_and_is_republished():
    clock, _, stream, gen, updates = book_stream(['BTCUSDT', 'QUIETUSDT'])
    updates.clear()
    for seq in range(2, 102):         # 10 s of BTC depth deltas
        clock.tick(.1)
        assert book(stream, clock, gen, 'BTCUSDT', seq, 'delta', bid='1', ask='1.002')
        quiet = stream.get_orderbook('QUIETUSDT')
        assert quiet['bids'] == [[1., 5.]] and quiet['asks'] == [[1.001, 5.]]
        assert clock.wall - quiet['ts'] <= .4
    assert updates.count('QUIETUSDT') >= 10


def test_book_socket_silence_and_resubscribe_still_expire():
    clock, socket, stream, gen, _ = book_stream(['BTCUSDT', 'QUIETUSDT'])
    clock.tick(3.1)
    with pytest.raises(StreamUnavailable):
        stream.get_orderbook('QUIETUSDT')
    seq = 2
    while clock.mono < 500 + QUIET_REFRESH_AFTER + 1:
        clock.tick(.5)
        seq += 1
        book(stream, clock, gen, 'BTCUSDT', seq, 'delta')
        stream.refresh_stale_books(['QUIETUSDT'])
    assert {'op': 'subscribe', 'args': ['orderbook.50.QUIETUSDT']} in socket.sent
    # While the resubscribe is unanswered, confirmation stops at its start.
    for _ in range(8):
        clock.tick(.5)
        seq += 1
        book(stream, clock, gen, 'BTCUSDT', seq, 'delta')
    with pytest.raises(StreamUnavailable):
        stream.get_orderbook('QUIETUSDT')
    assert book(stream, clock, gen, 'QUIETUSDT', 50)
    assert stream.get_orderbook('QUIETUSDT')['ts'] == pytest.approx(clock.wall, abs=.002)
