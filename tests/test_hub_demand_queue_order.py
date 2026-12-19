"""Fourth field soak 2026-12-18: one queue order for every request kind.

Earlier fixes ranked whole request kinds (quotes, books, instruments) ahead
of others in the regular Hub queue, and each time a different kind starved
scanner candles. Under the remaining order every re-armed request had
next_due=0, so ties fell to the hash key and the same coins never got a
candle for forty minutes. Waiting client demand is now stamped with its
arrival time and served first-come; scheduled re-polls follow. These
tests check that contract for every pair of request kinds. SQLite only.
"""
from __future__ import annotations

import itertools
import sqlite3
import time

import pytest

from bcc.market import PublicData
from bcc.market_hub import DEMAND_EPOCH, HubRegistry, MarketDataHub, queue_wait

BASE = "https://api.bybit.com/v5/market/"
KLINE = BASE + "kline"
RISK = BASE + "risk-limit"

KINDS = {
    "kline": (KLINE, lambda s: {"category": "linear", "symbol": s, "interval": "1", "limit": 10}),
    "history": (KLINE, lambda s: {"category": "linear", "symbol": s, "interval": "5", "limit": 200}),
    "tickers": (BASE + "tickers", lambda s: {"category": "linear", "symbol": s}),
    "orderbook": (BASE + "orderbook", lambda s: {"category": "linear", "symbol": s, "limit": 200}),
    "instruments-info": (BASE + "instruments-info", lambda s: {"category": "linear", "symbol": s}),
    "funding": (BASE + "funding/history", lambda s: {"category": "linear", "symbol": s, "limit": 50}),
}


def _arm(registry, kind, symbol, **kwargs):
    url, params = KINDS[kind]
    return registry.subscribe(url, params(symbol), **kwargs)


def _symbols(rows):
    return [params["symbol"] for _, _, params in rows]


@pytest.mark.parametrize("older,newer", list(itertools.permutations(KINDS, 2)))
def test_older_waiting_demand_of_any_kind_precedes_newer_demand_of_any_kind(tmp_path, older, newer):
    registry = HubRegistry(tmp_path / "market.sqlite")
    _arm(registry, older, "OLDUSDT")
    time.sleep(.002)
    for index in range(8):
        _arm(registry, newer, f"NEW{index}USDT")

    assert _symbols(registry.due(1)) == ["OLDUSDT"]


@pytest.mark.parametrize("kind", list(KINDS))
def test_waiting_demand_precedes_a_scheduled_repoll_of_any_kind(tmp_path, kind):
    path = tmp_path / "market.sqlite"
    registry = HubRegistry(path)
    _arm(registry, kind, "POLLUSDT")
    # A producer finished it long ago: an ordinary positive deadline.
    with sqlite3.connect(path) as db:
        db.execute("UPDATE hub_subscriptions SET next_due=?", (time.time() - 30,))
    _arm(registry, "kline", "WAITUSDT")

    assert _symbols(registry.due(2)) == ["WAITUSDT", "POLLUSDT"]


def test_rearmed_one_shot_candles_are_served_in_request_order_not_hash_order(tmp_path):
    path = tmp_path / "market.sqlite"
    registry = HubRegistry(path)
    url, make = KINDS["kline"]
    symbols = [f"C{index:02d}USDT" for index in range(24)]
    for symbol in symbols:
        registry.request_once(url, make(symbol))
    # Every candle was delivered once and parked as a one-shot.
    with sqlite3.connect(path) as db:
        db.execute("UPDATE hub_subscriptions SET next_due=?", (time.time() + 3600,))
    order = list(reversed(symbols))
    for symbol in order:
        registry.request_once(url, make(symbol))
        time.sleep(.001)

    assert _symbols(registry.due(24)) == order


def test_renewing_a_waiting_request_keeps_its_place(tmp_path):
    registry = HubRegistry(tmp_path / "market.sqlite")
    url, make = KINDS["kline"]
    registry.request_once(url, make("FIRSTUSDT"))
    time.sleep(.002)
    registry.request_once(url, make("SECONDUSDT"))
    for _ in range(5):
        time.sleep(.002)
        registry.request_once(url, make("FIRSTUSDT"))
        registry.subscribe(url, make("FIRSTUSDT"))

    assert _symbols(registry.due(2)) == ["FIRSTUSDT", "SECONDUSDT"]


def test_expired_or_changed_request_queues_again_from_its_new_arrival(tmp_path):
    path = tmp_path / "market.sqlite"
    registry = HubRegistry(path)
    url, make = KINDS["kline"]
    registry.request_once(url, make("GONEUSDT"), lifetime=12)
    time.sleep(.002)
    registry.request_once(url, make("STAYUSDT"), lifetime=12)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE hub_subscriptions SET active_until=? WHERE params LIKE '%GONE%'",
                   (time.time() - 1,))
    time.sleep(.002)
    registry.request_once(url, make("GONEUSDT"), lifetime=12)

    assert _symbols(registry.due(2)) == ["STAYUSDT", "GONEUSDT"]


def test_risk_tiers_and_urgent_demand_keep_their_precedence(tmp_path):
    registry = HubRegistry(tmp_path / "market.sqlite")
    _arm(registry, "kline", "SCANUSDT")
    time.sleep(.002)
    registry.subscribe(RISK, {"category": "linear", "symbol": "TIERUSDT"})
    time.sleep(.002)
    _arm(registry, "kline", "HELDUSDT", priority=True)

    assert _symbols(registry.due(3)) == ["HELDUSDT", "TIERUSDT", "SCANUSDT"]


def test_queue_wait_reads_both_deadline_encodings():
    now = 2_000_000_000.0
    assert queue_wait(now - 12 - DEMAND_EPOCH, now) == pytest.approx(12)
    assert queue_wait(now - 30, now) == pytest.approx(30)
    assert queue_wait(0, now) == 0
    assert queue_wait(now + 5, now) == 0
    assert queue_wait(None, now) == 0


def test_cached_metadata_is_not_repolled_every_second_without_split_lanes(tmp_path):
    source = PublicData()
    hub = MarketDataHub(tmp_path / "cache.sqlite", source=source, max_workers=6)
    params = {"category": "linear", "symbol": "BTCUSDT"}
    try:
        for url, ttl in ((BASE + "instruments-info", 3600), (BASE + "funding/history", 60)):
            key, owner, _ = source.shared.begin(url, params, "api.bybit.com")
            assert source.shared.finish(key, owner, "api.bybit.com", {"retCode": 0}, ttl=ttl)
            assert ttl - 5 <= hub._refresh_delay(url, params) <= ttl + .05
        # A missing cache row keeps the short retry interval.
        assert hub._refresh_delay(BASE + "instruments-info", {"category": "linear", "symbol": "ETHUSDT"}) == 1.
    finally:
        hub.close()


# Anton's own fleet, 2026-12-19: about 850 coins in 10 bots.

def _set(path, symbol, **values):
    sets = ",".join(f"{name}=?" for name in values)
    with sqlite3.connect(path) as db:
        db.execute(f"UPDATE hub_subscriptions SET {sets} WHERE params LIKE ?",
                   (*values.values(), f'%"{symbol}"%'))


def _next_due(path, symbol):
    with sqlite3.connect(path) as db:
        return db.execute("SELECT next_due FROM hub_subscriptions WHERE params LIKE ?",
                          (f'%"{symbol}"%',)).fetchone()[0]


def test_abandoned_demand_is_served_after_demand_whose_client_still_waits(tmp_path):
    from bcc.market_hub import DEMAND_PATIENCE
    path = tmp_path / "market.sqlite"
    registry = HubRegistry(path)
    url, make = KINDS["kline"]
    registry.request_once(url, make("GONEUSDT"))
    registry.request_once(url, make("WAITUSDT"))
    # The first client gave up long ago; its row still sits in the queue.
    _set(path, "GONEUSDT", next_due=time.time() - DEMAND_PATIENCE - 5 - DEMAND_EPOCH)

    assert _symbols(registry.due(2)) == ["WAITUSDT", "GONEUSDT"]


def test_a_new_request_restamps_demand_older_than_the_client_wait(tmp_path):
    from bcc.market_hub import DEMAND_PATIENCE
    path = tmp_path / "market.sqlite"
    registry = HubRegistry(path)
    url, make = KINDS["kline"]
    registry.request_once(url, make("BACKUSDT"))
    old = time.time() - DEMAND_PATIENCE - 5 - DEMAND_EPOCH
    _set(path, "BACKUSDT", next_due=old)
    registry.request_once(url, make("OTHERUSDT"))
    time.sleep(.002)
    registry.request_once(url, make("BACKUSDT"))

    assert _next_due(path, "BACKUSDT") > old
    assert _symbols(registry.due(2)) == ["OTHERUSDT", "BACKUSDT"]


@pytest.mark.parametrize("kind", ["instruments-info", "funding", "orderbook"])
def test_overdue_failed_or_scheduled_row_becomes_demand_when_its_subscriber_renews(tmp_path, kind):
    path = tmp_path / "market.sqlite"
    registry = HubRegistry(path)
    _arm(registry, kind, "STUCKUSDT")
    # A failed fetch (or a finished re-poll) left a positive deadline.
    _set(path, "STUCKUSDT", next_due=time.time() - 40, last_error="Общий лимит запросов")
    url, make = KINDS["kline"]
    for index in range(4):
        registry.request_once(url, make(f"C{index}USDT"))
    assert _symbols(registry.due(1)) == ["C0USDT"]  # before renewal: behind demand

    _arm(registry, kind, "STUCKUSDT")  # the bot renews its subscription

    assert _next_due(path, "STUCKUSDT") < 0
    assert "STUCKUSDT" in _symbols(registry.due(5))


def test_failed_row_keeps_its_retry_delay_until_it_is_due(tmp_path):
    path = tmp_path / "market.sqlite"
    registry = HubRegistry(path)
    _arm(registry, "instruments-info", "WAITUSDT")
    retry_at = time.time() + 2
    _set(path, "WAITUSDT", next_due=retry_at, last_error="Общий лимит запросов")

    _arm(registry, "instruments-info", "WAITUSDT")

    assert _next_due(path, "WAITUSDT") == pytest.approx(retry_at)
    assert registry.due(5) == []
