"""Field soak 2026-12-18: entry candidates' risk tiers starved by scanner REST.

A DCA bot without a position renews Bybit risk tiers as ordinary (non-urgent)
Hub demand. When the regular queue was ordered only by next_due, an expired
tier row waited behind every overdue scanner candle request; the client's
bounded wait ran out on each scan and entries stayed blocked by
"Устарел mark-price" for many minutes. Synthetic SQLite only, no network.
"""
from __future__ import annotations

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

    picked = registry.due(1)

    assert [url for _, url, _ in picked] == [RISK]


def test_priority_demand_still_precedes_regular_risk(tmp_path):
    registry = HubRegistry(tmp_path / "market.sqlite")
    registry.subscribe(RISK, {"category": "linear", "symbol": "BTCUSDT"})
    registry.subscribe(KLINE, {"category": "linear", "symbol": "HELDUSDT",
                               "interval": "1", "limit": 200}, priority=True)

    picked = registry.due(1)

    assert [params["symbol"] for _, _, params in picked] == ["HELDUSDT"]
