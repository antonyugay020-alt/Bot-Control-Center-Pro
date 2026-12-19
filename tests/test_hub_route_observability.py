"""Field soaks 2026-12-18: per-route Hub queue evidence.

Four field soaks ended with thousands of "нет свежего снимка" client
timeouts and no way to tell from the log which request kind waited for a
REST lane. The Hub now counts dispatches per public route and reports the
due backlog per route; the client timeout names its route. Route labels
only: no symbols, prices or account data. Synthetic, no network.
"""
from __future__ import annotations

import sqlite3
import time

import pytest

from bcc.market_hub import HubRegistry, MarketDataHub

KLINE = "https://api.bybit.com/v5/market/kline"
RISK = "https://api.bybit.com/v5/market/risk-limit"


@pytest.mark.parametrize("url,name", [
    (KLINE, "kline"),
    ("https://api.bybit.com/v5/market/instruments-info", "instruments-info"),
    ("https://api.bybit.com/v5/market/funding/history", "funding/history"),
    ("https://api.binance.com/api/v3/ticker/price", "ticker/price"),
    ("https://clob.polymarket.com/book", "book"),
    (None, "unknown"),
])
def test_route_name_is_a_short_label_without_symbols(url, name):
    assert MarketDataHub.route_name(url) == name


class _Source:
    shared = None

    def __init__(self):
        self.fail = False

    def get(self, url, params=None):
        if self.fail:
            raise RuntimeError("upstream")
        return {"retCode": 0}


def test_dispatch_counters_split_by_route_urgency_and_outcome(tmp_path):
    source = _Source()
    hub = MarketDataHub(tmp_path / "market.sqlite", source)
    params = {"category": "linear", "symbol": "BTCUSDT", "interval": "1", "limit": 10}
    hub._fetch_public(KLINE, params, urgent=False)
    hub._fetch_public(KLINE, params, urgent=False)
    hub._fetch_public(KLINE, params, urgent=True)
    source.fail = True
    with pytest.raises(RuntimeError):
        hub._fetch_public(RISK, {"category": "linear", "symbol": "BTCUSDT"}, urgent=True)

    dispatched = hub.route_queue_health()["dispatched"]

    assert dispatched == {
        "regular:kline": {"ok": 2, "failed": 0},
        "urgent:kline": {"ok": 1, "failed": 0},
        "urgent:risk-limit": {"ok": 0, "failed": 1, "reasons": {"RuntimeError: upstream": 1}},
    }
    assert "BTCUSDT" not in repr(dispatched)


def test_backlog_reports_due_rows_and_oldest_wait_per_route(tmp_path):
    path = tmp_path / "market.sqlite"
    registry = HubRegistry(path)
    for index in range(3):
        registry.subscribe(KLINE, {"category": "linear", "symbol": f"S{index}USDT",
                                   "interval": "1", "limit": 10})
    registry.subscribe(RISK, {"category": "linear", "symbol": "BTCUSDT"}, priority=True)
    now = time.time()
    with sqlite3.connect(path) as db:
        db.execute("UPDATE hub_subscriptions SET next_due=? WHERE url=?", (now - 40, KLINE))
        db.execute("UPDATE hub_subscriptions SET next_due=? WHERE url=?", (now - 2, RISK))
    hub = MarketDataHub(path, _Source())

    backlog = hub.route_queue_health(now=now)["backlog"]

    assert backlog["regular:kline"] == {"due": 3, "oldest_wait": 40.0}
    assert backlog["urgent:risk-limit"] == {"due": 1, "oldest_wait": 2.0}
    assert "S0USDT" not in repr(backlog)


def test_support_report_counts_snapshot_timeouts_per_named_route():
    from bcc.support import _market_health_summary as summarize

    prefix = "Market Data Hub: нет свежего снимка (очередь или источник недоступен)"
    snapshot = {"market_health": {"last_completed_utc": time.time(), "unavailable_symbols": {
        "AUSDT": {"history": prefix + " [kline]"},
        "BUSDT": {"history": prefix + " [kline]", "quote": prefix + " [tickers]"},
        "CUSDT": {"history": prefix},
        "DUSDT": {"history": prefix + " [secret=1 <x>]"},
    }}}

    summary = summarize(snapshot, "RUNNING")

    assert summary["hub_snapshot_timeouts"] == {"history": 4, "quote": 1}
    assert summary["hub_snapshot_timeout_routes"] == {"kline": 2, "tickers": 1, "unknown": 2}
    assert "secret" not in repr(summary)


def test_backlog_leaves_out_requests_served_by_websocket(tmp_path):
    # Fifth soak: WS-served quote and book rows never wait for REST but
    # were reported as a 20-minute urgent backlog.
    path = tmp_path / "market.sqlite"
    registry = HubRegistry(path)
    registry.subscribe("https://api.bybit.com/v5/market/tickers",
                       {"category": "linear", "symbol": "WSUSDT"}, priority=True)
    registry.subscribe("https://api.bybit.com/v5/market/tickers", {"category": "linear"})
    hub = MarketDataHub(path, _Source())
    hub.source._quote_stream = object()

    backlog = hub.route_queue_health()["backlog"]

    assert "urgent:tickers" not in backlog
    assert backlog["regular:tickers"]["due"] == 1  # the broad pack still uses REST


def test_failure_reasons_are_bounded_class_names(tmp_path):
    source = _Source()
    source.fail = True
    hub = MarketDataHub(tmp_path / "market.sqlite", source)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            hub._fetch_public(KLINE, {"category": "linear", "symbol": "XUSDT",
                                      "interval": "1", "limit": 10}, urgent=False)

    row = hub.route_queue_health()["dispatched"]["regular:kline"]

    assert row == {"ok": 0, "failed": 3, "reasons": {"RuntimeError: upstream": 3}}


@pytest.mark.parametrize("message,label", [
    ("Общий бюджет публичных запросов исчерпан; ожидание",
     "DataUnavailable: Общий бюджет публичных запросов исчерпан; ожидание"),
    ("Общий лимит запросов api.bybit.com", "DataUnavailable: Общий лимит запросов api.bybit.com"),
    ("Bybit: symbol 1000PEPEUSDT invalid at 1797663658",
     "DataUnavailable: Bybit: symbol * invalid at *"),
    ("", "DataUnavailable"),
])
def test_failure_label_keeps_the_reason_and_masks_symbols_and_numbers(message, label):
    from bcc.market import DataUnavailable
    assert MarketDataHub.failure_label(DataUnavailable(message)) == label
