"""Problem coins stay isolated (Anton's fleet, 2026-12-19).

Two coins Bybit no longer trades kept a 107-coin bot in "ошибки рыночных
данных" for hours, and failing coins kept re-entering the fast scanner
retry lane. A coin that keeps failing is now parked with a growing pause,
the rest keep their scan slots, and a few failing coins show as a warning,
not as a bot-wide error. Synthetic data only, no network.
"""
import time

from bcc.config import defaults, range_section
from bcc.market import DataUnavailable
from bcc.market_health import display_market_status, record_market_outcome
from bcc.scheduler import MarketScheduler
from bcc.storage import Repository, Store
from test_core import book

NOT_TRADING = "Метаданные не подтверждают доступный бессрочный USDT-контракт "


def _scheduler(tmp_path, bad, *, error="Market Data Hub: нет свежего снимка"):
    cfg = defaults('VELES')
    cfg['name'] = 'isolation'
    cfg['symbols'] = [f'G{i}USDT' for i in range(12)] + list(bad)
    cfg['sections'] = [range_section(30, 40)]
    store = Store(Repository(tmp_path).create(cfg), 10000)
    attempts = {}

    class Source:
        def candles(self, symbol, required):
            attempts[symbol] = attempts.get(symbol, 0) + 1
            if symbol in bad:
                raise DataUnavailable(error + (symbol if error == NOT_TRADING else ''))
            return [{'t': (int(time.time()) // 60 - 1) * 60000, 'open': 100, 'high': 101,
                     'low': 99, 'close': 100, 'volume': 1}]

        def orderbook(self, symbol):
            if symbol in bad:
                raise DataUnavailable(error + (symbol if error == NOT_TRADING else ''))
            return book()

    scheduler = MarketScheduler(Source(), cfg, lambda *_: 100, workers=4, period=.01)
    return scheduler, store, attempts


def _run(scheduler, store, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        scheduler.collect(store.read(False), timeout=.02)


def test_repeatedly_failing_coin_is_parked_and_others_keep_scanning(tmp_path):
    bad = ('BADAUSDT', 'BADBUSDT', 'BADCUSDT')
    scheduler, store, attempts = _scheduler(tmp_path, bad)
    try:
        _run(scheduler, store, 2.5)
        assert scheduler.quarantined_symbols() == sorted(bad)
        assert scheduler.last_pressure['quarantined_symbols'] == 3
        # Three quick retries, then a 30 s pause: no more attempts.
        assert all(attempts[symbol] <= MarketScheduler.QUARANTINE_AFTER + 1 for symbol in bad)
        good = [count for symbol, count in attempts.items() if symbol not in bad]
        assert len(good) == 12 and min(good) >= 10
    finally:
        scheduler.close()


def test_coin_the_exchange_does_not_trade_is_parked_after_one_failure(tmp_path):
    scheduler, store, attempts = _scheduler(tmp_path, ('AEONUSDT',), error=NOT_TRADING)
    try:
        _run(scheduler, store, 1.5)
        assert attempts['AEONUSDT'] == 1
        assert scheduler.quarantined_symbols() == ['AEONUSDT']
    finally:
        scheduler.close()


def test_a_parked_coin_that_recovers_is_scanned_normally_again(tmp_path):
    scheduler, store, attempts = _scheduler(tmp_path, ('FLAKYUSDT',))
    try:
        for _ in range(3):
            scheduler._scan_failed('FLAKYUSDT', 'Market Data Hub: нет свежего снимка')
        assert scheduler.quarantined_symbols() == ['FLAKYUSDT']
        scheduler._scan_failures.pop('FLAKYUSDT')  # a later tick succeeded
        assert scheduler.quarantined_symbols() == []
    finally:
        scheduler.close()


def _health(failing, configured):
    health = {'last_completed_utc': 100,
              'scheduler_pressure': {'configured_symbols': configured}}
    for index in range(failing):
        record_market_outcome(health, f'F{index}USDT', quote='Market Data Hub: нет свежего снимка')
    return health


def test_a_few_coins_without_data_are_a_warning_not_a_bot_error():
    health = _health(3, 107)
    record_market_outcome(health, 'AEONUSDT', quote=NOT_TRADING + 'AEONUSDT')

    status = display_market_status('Работает', {'market_health': health}, now=100)

    assert status == 'Работает · пропущено монет без данных: 3, не торгуются на Bybit: 1'
    assert 'ошибки' not in status


def test_most_coins_failing_is_still_a_bot_wide_market_data_error():
    health = _health(60, 107)
    assert display_market_status('Работает', {'market_health': health}, now=100) == \
        'Работает · ошибки рыночных данных'
    # No completed tick for over 15 s stays the strongest warning.
    assert display_market_status('Работает', {'market_health': health}, now=200) == \
        'Работает · нет свежих рыночных данных'


def _held_state(age):
    from bcc.market_clock import observed_quote
    store_state = {'positions': {'HELDUSDT:s': {'symbol': 'HELDUSDT', 'opened': 0}},
                   'pending': {}, 'funding_archive': {}, 'strategy': {},
                   'marks': {'HELDUSDT': observed_quote(
                       {'bid': 1.0, 'ask': 1.0, 'at': time.time() - age})}}
    return store_state


def test_a_held_quote_a_few_seconds_old_does_not_pause_the_whole_bot(tmp_path):
    # Anton, 2026-12-19: "нет свежих цен открытых позиций" kept appearing
    # with 19 positions. A 3 s jitter on one held quote paused discovery and
    # the status for the whole bot, while entries are fenced only at 15 s.
    scheduler, store, attempts = _scheduler(tmp_path, ())
    try:
        scheduler.collect(_held_state(5), timeout=.02)
        pressure = scheduler.last_pressure
        assert pressure['entry_admission_paused'] is False
        assert pressure['unmarked_priority'] == 0
        assert display_market_status('Работает', {'market_health': {
            'last_completed_utc': 100, 'scheduler_pressure': pressure}}, now=100) == 'Работает'

        scheduler.collect(_held_state(20), timeout=.02)
        pressure = scheduler.last_pressure
        assert pressure['entry_admission_paused'] is True
        assert pressure['unmarked_symbols'] == ['HELDUSDT']
        assert display_market_status('Работает', {'market_health': {
            'last_completed_utc': 100, 'scheduler_pressure': pressure}}, now=100) == \
            'Работает · нет свежих цен открытых позиций (HELDUSDT); новые входы приостановлены'
    finally:
        scheduler.close()
