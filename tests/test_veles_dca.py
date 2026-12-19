"""Veles DCA bot behaviour on the PAPER engine: whole deal cycles."""
import time

import pytest

from bcc.config import condition, group, validate
from bcc.control import arm_run, finished
from bcc.indicators import evaluate, reversed_condition
from bcc.storage import initial_state
from bcc.strategies import Veles
from bcc.trading import plan
from bcc.veles_dca import filters, indicator, single_order, veles_dca


def bars(values, base=0):
    return [dict(t=base + i * 60000, open=v, high=v + 1, low=v - 1, close=v,
                 volume=10 + i % 3) for i, v in enumerate(values)]


def tick(state, prices):
    """One live tick for every pair: fresh depth and marks."""
    now = time.time()
    state["_books"] = {}
    for symbol, price in prices.items():
        state["_books"][symbol] = dict(
            at=now, bids=[[price - .01, 1e6]], asks=[[price + .01, 1e6]],
            qty_step=.0001, min_qty=.0001, min_notional=.01, tick_size=.01)
        state["marks"][symbol] = {"bid": price - .01, "ask": price + .01, "at": now}


ALWAYS = filters(indicator("PRICE", 0, ">", 1, period=2))


def run(cfg, state, symbol, price, now_ms, events=None, prices=None):
    events = [] if events is None else events
    tick(state, prices or {symbol: price})
    base = now_ms // 60000 * 60000 - 180000     # newest candle is the current minute's
    Veles().process(cfg, state, events, symbol, bars([price] * 4, base), price - .01,
                    price + .01, now_ms)
    return events


def closes(events):
    return [e for e in events if e.get("type") in ("CLOSE", "EXIT")
            or str(e.get("reason", "")).endswith(("TAKE_PROFIT", "TP"))]


def started(state):
    arm_run(state, {})
    return state


def bot(**kw):
    base = dict(name="Veles DCA", pairs=["BTC"], deposit=100, leverage=1,
                orders=1, coverage_pct=1, take_profit="simple", take_profit_pct=1,
                fee_rate=0, slippage_pct=0)
    base.update(kw)
    return veles_dca(**base)


def test_entry_off_reenters_right_after_the_deal_closes():
    cfg = bot(entry=None)
    state = initial_state(100)
    arm_run(state, cfg)
    run(cfg, state, "BTCUSDT", 100, 180000)
    assert len(state["positions"]) == 1
    first = next(iter(state["positions"].values()))["opened"]
    run(cfg, state, "BTCUSDT", 101.5, 180001)
    # The take profit closed the deal and a new one opened in the same tick.
    assert len(state["positions"]) == 1
    p = next(iter(state["positions"].values()))
    assert p["average"] == pytest.approx(101.51, abs=.02)
    assert state["stats"]["BTCUSDT:deal"]["cycles"] == 1


def test_stop_after_n_deals_stops_the_bot():
    cfg = bot(entry=None, stop_after_deals=2)
    state = initial_state(100)
    arm_run(state, cfg)
    price, now = 100., 180000
    for _ in range(4):
        run(cfg, state, "BTCUSDT", price, now)
        price *= 1.015
        now += 1
    assert state["stats"]["BTCUSDT:deal"]["cycles"] == 2
    assert not state["positions"] and not state["pending"]
    assert finished(state)


def test_deal_limit_set_during_a_deal_counts_that_deal_first():
    cfg = bot(entry=None)
    state = initial_state(100)
    arm_run(state, cfg)
    run(cfg, state, "BTCUSDT", 100, 180000)
    assert state["positions"]
    cfg = bot(entry=None, stop_after_deals=1)
    arm_run(state, cfg)                  # relaunch with N = 1
    run(cfg, state, "BTCUSDT", 101.5, 180001)
    assert not state["positions"]
    assert finished(state)


def test_multipair_runs_one_deal_at_a_time():
    cfg = bot(pairs=["BTC", "ETH"], entry=ALWAYS)
    assert cfg["max_active_deals"] == 1
    state = initial_state(1000)
    arm_run(state, cfg)
    prices = {"BTCUSDT": 100, "ETHUSDT": 50}
    run(cfg, state, "BTCUSDT", 100, 180000, prices=prices)
    run(cfg, state, "ETHUSDT", 50, 180000, prices=prices)
    assert [p["symbol"] for p in state["positions"].values()] == ["BTCUSDT"]
    assert "другой паре" in state["diagnostics"]["ETHUSDT"][0]["reason"]
    prices = {"BTCUSDT": 101.5, "ETHUSDT": 50}
    run(cfg, state, "BTCUSDT", 101.5, 180001, prices=prices)
    assert not state["positions"]          # BTC closed on its take profit
    run(cfg, state, "ETHUSDT", 50, 240000, prices=prices)
    # The freed slot goes to the first pair whose filters match on a new candle.
    assert [p["symbol"] for p in state["positions"].values()] == ["ETHUSDT"]
    run(cfg, state, "BTCUSDT", 101.5, 240000, prices=prices)
    assert [p["symbol"] for p in state["positions"].values()] == ["ETHUSDT"]


def test_multipair_requires_entry_filters():
    with pytest.raises(ValueError, match="Мультипарному"):
        bot(pairs=["BTC", "ETH"], entry=None)


def test_grid_math_follows_veles_simple_mode():
    o = bot(orders=3, coverage_pct=10, martingale_pct=50, logarithmic=1,
            entry=None)["settings"]["orders"]
    rows = plan(o, "LONG", 100)
    assert [round(r["price"], 6) for r in rows] == [100, 95, 90]
    w = [1, 1.5, 2.25]
    assert [r["weight"] for r in rows] == pytest.approx([x / sum(w) for x in w])
    o["logarithmic"] = 2           # > 1: orders denser near the price
    assert [round(r["price"], 6) for r in plan(o, "LONG", 100)] == [100, 97.5, 90]
    o["logarithmic"] = .5          # < 1: denser far from the price
    short = plan(o, "SHORT", 100)
    assert short[1]["price"] == pytest.approx(100 * (1 + 10 * .5 ** .5 / 100))


def test_single_order_bot_is_custom_mode_with_one_order():
    cfg = single_order(name="One", pairs="SOL", first_offset_pct=0.5, entry=None,
                       take_profit="simple", take_profit_pct=2, fee_rate=0,
                       slippage_pct=0)
    o = cfg["settings"]["orders"]
    assert o["mode"] == "custom" and o["custom"] == [{"offset_pct": .5, "volume_pct": 100.}]
    assert [r["weight"] for r in plan(o, "LONG", 100)] == [1]


def test_reverse_signal_mirrors_the_filter():
    rsi = indicator("RSI", 30, "cross_up", 5, reverse=True)
    r = reversed_condition(rsi)
    assert (r["comparison"], r["value"]) == ("cross_down", 70)
    band = reversed_condition(indicator("BB_LOWER", 0, "cross_down", 60,
                                        reference="price"))
    assert (band["indicator"], band["comparison"]) == ("BB_UPPER", "cross_up")
    wr = reversed_condition(indicator("WILLIAMS_R", -80, "<", 5))
    assert (wr["comparison"], wr["value"]) == (">", -20)
    # The engine evaluates the reversed form.
    up = filters(indicator("PRICE", 100, "cross_up", 1, period=2), hold=False)
    down = filters(indicator("PRICE", 100, "cross_up", 1, period=2, reverse=True), hold=False)
    assert evaluate(up, bars([99, 101]), 120000, {}).matched
    assert not evaluate(down, bars([99, 101]), 120000, {}).matched
    assert evaluate(down, bars([101, 99]), 120000, {}).matched


def test_hold_lets_filters_on_different_timeframes_coincide():
    # A 5-minute crossing at the close of minute 10, then a 1-minute crossing
    # two minutes later, inside the same 5-minute candle.
    closes_ = [99] * 5 + [101] * 5 + [50, 49, 51, 52]
    spec = lambda hold: filters(
        indicator("PRICE", 100, "cross_up", 5, period=2),
        indicator("PRICE", 50, "cross_up", 1, period=2), hold=hold)
    for hold, expected in ((False, False), (True, True)):
        clocks = {}
        hits = []
        for minute in range(10, 14):
            res = evaluate(spec(hold), bars(closes_[:minute]), minute * 60000, clocks)
            clocks = res.clocks
            hits.append(res.matched)
        assert any(hits) is expected


def test_signal_take_profit_respects_minimum_pnl():
    exit_spec = filters(indicator("PRICE", 0, ">", 1, period=2))
    cfg = bot(entry=None, take_profit="signal", exit_signal=exit_spec,
              exit_min_pnl_pct=1.0)
    state = initial_state(100)
    arm_run(state, cfg)
    run(cfg, state, "BTCUSDT", 100, 180000)
    run(cfg, state, "BTCUSDT", 100.5, 240000)     # signal, but PnL < 1%
    assert state["positions"]
    run(cfg, state, "BTCUSDT", 101.2, 300000)
    assert state["stats"]["BTCUSDT:deal"]["cycles"] == 1


def test_percent_stop_waits_for_the_whole_grid():
    cfg = bot(entry=None, orders=2, coverage_pct=10, martingale_pct=0,
              stop_loss="percent", stop_loss_pct=5, stop_bot_after_stop=True,
              take_profit_pct=50)
    state = initial_state(1000)
    arm_run(state, cfg)
    run(cfg, state, "BTCUSDT", 100, 180000)
    run(cfg, state, "BTCUSDT", 86, 180001)     # second order fills at 90
    assert state["positions"]
    run(cfg, state, "BTCUSDT", 84.9, 180002)   # 90 - 5% of 100 = 85
    assert not state["positions"]
    # "Остановить бота после стоп-лосса": no new deal.
    run(cfg, state, "BTCUSDT", 84.9, 180003)
    assert not state["positions"]
