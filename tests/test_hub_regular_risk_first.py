"""Field soak 2026-12-18: entry candidates' risk tiers starved by scanner REST.

A DCA bot without a position renews Bybit risk tiers as ordinary (non-urgent)
Hub demand. When the regular queue was ordered only by next_due, an expired
tier row waited behind every overdue scanner candle request; the client's
bounded wait ran out on each scan and entries stayed blocked by
"Устарел mark-price" for many minutes. Synthetic SQLite only, no network.
"""
from __future__ import annotations

import sqlite3
import time

from bcc.market_hub import HubRegistry

KLINE = "https://api.bybit.com/v5/market/kline"
RISK = "https://api.bybit.com/v5/market/risk-limit"


def test_regular_risk_tier_renewal_is_not_starved_by_scanner_candles(tmp_path):
    registry = HubRegistry(tmp_path / "market.sqlite")
    for index in range(6):
        registry.subscribe(KLINE, {"category": "linear", "symbol": f"SCAN{index}USDT",
                                   "interval": "1", "limit": 200})
        time.sleep(.01)
    registry.subscribe(RISK, {"category": "linear", "symbol": "BTCUSDT"})
    # Every candle has waited longer than the just-expired tier row.
    with sqlite3.connect(tmp_path / "market.sqlite") as db:
        db.execute("UPDATE hub_subscriptions SET next_due=? WHERE url=?",
                   (time.time() - 30, KLINE))
        db.execute("UPDATE hub_subscriptions SET next_due=? WHERE url=?",
                   (time.time() - 1, RISK))

    picked = registry.due(1)

    assert [url for _, url, _ in picked] == [RISK]


def test_priority_demand_still_precedes_regular_risk(tmp_path):
    registry = HubRegistry(tmp_path / "market.sqlite")
    registry.subscribe(RISK, {"category": "linear", "symbol": "BTCUSDT"})
    registry.subscribe(KLINE, {"category": "linear", "symbol": "HELDUSDT",
                               "interval": "1", "limit": 200}, priority=True)

    picked = registry.due(1)

    assert [params["symbol"] for _, _, params in picked] == ["HELDUSDT"]


def test_regular_quotes_and_books_do_not_starve_older_candles(tmp_path):
    # Second field soak: ranking every quote/book ahead of candles in the
    # regular class left 110 of 132 coins with no candles for 40 minutes.
    registry = HubRegistry(tmp_path / "market.sqlite")
    registry.subscribe(KLINE, {"category": "linear", "symbol": "SCANUSDT",
                               "interval": "1", "limit": 200})
    time.sleep(.01)
    registry.subscribe("https://api.bybit.com/v5/market/orderbook",
                       {"category": "linear", "symbol": "BTCUSDT", "limit": 200})
    registry.subscribe("https://api.bybit.com/v5/market/tickers", {"category": "linear"})
    # The candle has waited longest; quotes/books were just re-armed.
    with sqlite3.connect(tmp_path / "market.sqlite") as db:
        db.execute("UPDATE hub_subscriptions SET next_due=? WHERE url=?",
                   (time.time() - 30, KLINE))
        db.execute("UPDATE hub_subscriptions SET next_due=? WHERE url<>?",
                   (time.time() - 1, KLINE))

    picked = registry.due(1)

    assert [url for _, url, _ in picked] == [KLINE]


def test_regular_instrument_rows_do_not_starve_older_candles(tmp_path):
    # Third field soak: without split REST lanes each scanner coin's
    # instruments-info row is re-due every second. Ranked first, ~130 of
    # them filled every regular slot and candles never got through.
    registry = HubRegistry(tmp_path / "market.sqlite")
    registry.subscribe(KLINE, {"category": "linear", "symbol": "SCANUSDT",
                               "interval": "1", "limit": 200})
    for index in range(20):
        registry.subscribe("https://api.bybit.com/v5/market/instruments-info",
                           {"category": "linear", "symbol": f"COIN{index}USDT"})
    with sqlite3.connect(tmp_path / "market.sqlite") as db:
        db.execute("UPDATE hub_subscriptions SET next_due=? WHERE url=?",
                   (time.time() - 30, KLINE))
        db.execute("UPDATE hub_subscriptions SET next_due=? WHERE url<>?",
                   (time.time() - 1, KLINE))

    picked = registry.due(8)

    assert KLINE in [url for _, url, _ in picked]
