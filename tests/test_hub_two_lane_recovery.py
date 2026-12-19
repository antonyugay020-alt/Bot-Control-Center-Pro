"""The Hub must advance REST candle discovery despite urgent position work.

Synthetic provider calls, isolated SQLite, no network or account state.
"""
import threading
import time

from bcc.market_hub import HubRegistry, MarketDataHub


BOOK = "https://api.bybit.com/v5/market/orderbook"
KLINE = "https://api.bybit.com/v5/market/kline"


def test_two_background_history_lanes_progress_under_continuous_position_marks(tmp_path):
    path = tmp_path / "public-hub.sqlite"
    registry = HubRegistry(path)
    # Keep urgent requests continuously due; a small batch drains before the
    # assertion and lets the old one-background-lane scheduler pass by luck.
    for i in range(100):
        registry.subscribe(
            BOOK, {"category": "linear", "symbol": f"OPEN{i}USDT", "limit": 50},
            priority=True,
        )
    scan_names = [f"SCAN{i}USDT" for i in range(2)]
    for symbol in scan_names:
        registry.subscribe(KLINE, {
            "category": "linear", "symbol": symbol, "interval": "1", "limit": 100
        })
    release = threading.Event()
    calls_lock = threading.Lock()
    started_history = set()
    urgent_completed = set()

    class Source:
        shared = object()

        def get(self, url, params=None):
            symbol = params["symbol"]
            if url == KLINE:
                with calls_lock:
                    started_history.add(symbol)
                assert release.wait(15), "Synthetic background request was not released"
            else:
                time.sleep(.02)  # The incoming urgent work exceeds four lanes.
                with calls_lock:
                    urgent_completed.add(symbol)

        def close(self):
            pass

    hub = MarketDataHub(path, Source(), max_workers=6)
    try:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            hub.poll_nonblocking()
            with calls_lock:
                if started_history == set(scan_names) and len(urgent_completed) >= 8:
                    break
            time.sleep(.01)
        with calls_lock:
            assert started_history == set(scan_names), (
                "Both scanner candle lanes must be admitted without waiting for "
                "the urgent queue to become empty"
            )
            assert len(urgent_completed) >= 8, (
                "Two candle lanes must not block position mark progress"
            )
        assert len(hub._inflight) <= hub.max_workers
    finally:
        release.set()
        hub.close()


def test_held_candles_take_at_most_two_lanes_while_regular_work_waits(tmp_path):
    # Anton's fleet, 2026-12-19: held-position candle tails kept three of six
    # lanes and capped scanner candles and instrument rows at two.
    path = tmp_path / "public-hub.sqlite"
    registry = HubRegistry(path)
    for i in range(10):
        registry.subscribe(KLINE, {"category": "linear", "symbol": f"HELD{i}USDT",
                                   "interval": "1", "limit": 10}, priority=True)
    for i in range(10):
        registry.subscribe(KLINE, {"category": "linear", "symbol": f"SCAN{i}USDT",
                                   "interval": "1", "limit": 10})
    release = threading.Event()

    class Source:
        shared = object()

        def get(self, url, params=None):
            assert release.wait(15), "Synthetic request was not released"

        def close(self):
            pass

    hub = MarketDataHub(path, Source(), max_workers=6)
    try:
        for _ in range(5):
            hub.poll_nonblocking()
            time.sleep(.01)
        inflight = list(hub._inflight.values())
        held = sum(1 for item in inflight if item[2])
        regular = len(inflight) - held
        assert held == 2
        assert regular == 3
        assert len(inflight) == 5  # one lane stays free for a new mark or tier
    finally:
        release.set()
        hub.close()


def test_held_candles_still_use_every_lane_when_nothing_else_waits(tmp_path):
    path = tmp_path / "public-hub.sqlite"
    registry = HubRegistry(path)
    for i in range(10):
        registry.subscribe(KLINE, {"category": "linear", "symbol": f"HELD{i}USDT",
                                   "interval": "1", "limit": 10}, priority=True)
    release = threading.Event()

    class Source:
        shared = object()

        def get(self, url, params=None):
            assert release.wait(15), "Synthetic request was not released"

        def close(self):
            pass

    hub = MarketDataHub(path, Source(), max_workers=6)
    try:
        for _ in range(5):
            hub.poll_nonblocking()
            time.sleep(.01)
        # One slot stays free for financial urgent work, as before.
        assert sum(1 for item in hub._inflight.values() if item[2]) == 5
    finally:
        release.set()
        hub.close()
