"""Veles-style GRID bot on the PAPER engine: levels, cycles and exits."""
import time

import pytest

from bcc.config import defaults, validate
from bcc.control import arm_run, finished
from bcc.storage import initial_state
from bcc.strategies import Grid
from bcc.veles_dca import filters, indicator, veles_grid
from bcc.veles_grid import grid_cycles, grid_prices


def bars(values, base=0):
    return [dict(t=base + i * 60000, open=v, high=v + 1, low=v - 1, close=v,
                 volume=10) for i, v in enumerate(values)]


def tick(cfg, state, price, now_ms, events=None, symbol="BTCUSDT"):
    events = [] if events is None else events
    now = time.time()
    state["_books"] = {symbol: dict(
        at=now, bids=[[price - .01, 1e6]], asks=[[price + .01, 1e6]],
        qty_step=.0001, min_qty=.0001, min_notional=.01, tick_size=.01)}
    state["marks"][symbol] = {"bid": price - .01, "ask": price + .01, "at": now}
    base = now_ms // 60000 * 60000 - 180000
    Grid().process(cfg, state, events, symbol, bars([price] * 4, base),
                   price - .01, price + .01, now_ms)
    return events


def sides(state):
    return sorted((k.split(":")[1], p["side"]) for k, p in state["positions"].items())


def cycles(state):
    return state["stats"].get("BTCUSDT:vgrid", {}).get("cycles", 0)


def make(**kw):
    base = dict(name="Grid", pair="BTC", deposit=100, lower=90, upper=110,
                orders=4, fee_rate=0, slippage_pct=0)
    base.update(kw)
    return veles_grid(**base)


def test_levels_by_count_and_by_step():
    g = make()["grid"]
    assert grid_prices(g, 100) == [90, 95, 100, 105, 110]
    g = make(orders=None, step_pct=5)["grid"]
    assert [round(x, 4) for x in grid_prices(g, 100)] == [90, 94.5, 99.225, 104.1863, 109.3956]
    g = make(lower=None, upper=None, lower_pct=10, upper_pct=10)["grid"]
    assert grid_prices(g, 200) == pytest.approx([180, 190, 200, 210, 220])


def test_neutral_grid_runs_longs_below_and_shorts_above():
    g = make(side="NEUTRAL")["grid"]
    assert grid_cycles(g, [90, 95, 100, 105, 110], 100) == [
        (0, "LONG", 90, 95), (1, "LONG", 95, 100),
        (3, "SHORT", 105, 100), (4, "SHORT", 110, 105)]


def test_long_cycle_opens_at_its_level_and_closes_one_level_up():
    cfg = make()
    state = initial_state(1000)
    arm_run(state, cfg)
    tick(cfg, state, 102, 180000)
    # Levels above the price are already "reached": 105 opens at once.
    assert sides(state) == [("vgrid_3", "LONG")]
    tick(cfg, state, 94.9, 180001)
    assert sides(state) == [("vgrid_1", "LONG"), ("vgrid_2", "LONG"), ("vgrid_3", "LONG")]
    tick(cfg, state, 100.1, 180002)
    # 95 -> 100 closed; 100 -> 105 still open.
    assert cycles(state) == 1
    assert sides(state) == [("vgrid_2", "LONG"), ("vgrid_3", "LONG")]
    # The closed level waits for the price to come back to 95.
    tick(cfg, state, 99, 180003)
    assert ("vgrid_1", "LONG") not in sides(state)
    tick(cfg, state, 94.9, 180004)
    assert ("vgrid_1", "LONG") in sides(state)


def test_deposit_times_leverage_is_split_over_the_cycles():
    cfg = make(leverage=2)
    state = initial_state(1000)
    arm_run(state, cfg)
    tick(cfg, state, 89, 180000)
    assert len(state["positions"]) == 4
    for p in state["positions"].values():
        assert p["qty"] * p["average"] == pytest.approx(100 * 2 / 4, rel=.01)


def test_short_grid_profits_one_level_down():
    cfg = make(side="SHORT")
    state = initial_state(1000)
    arm_run(state, cfg)
    tick(cfg, state, 105.1, 180000)
    assert sides(state) == [("vgrid_1", "SHORT"), ("vgrid_2", "SHORT"), ("vgrid_3", "SHORT")]
    tick(cfg, state, 99.9, 180001)
    assert cycles(state) == 1           # 105 -> 100 closed; 100 -> 95 still open
    # Sold at 105, bought back at 100: a profit of one level.
    assert state["stats"]["BTCUSDT:vgrid_3"]["net_pnl"] > 0


def test_price_outside_the_range_does_nothing_by_itself():
    cfg = make()
    state = initial_state(1000)
    arm_run(state, cfg)
    tick(cfg, state, 80, 180000)
    assert len(state["positions"]) == 4      # every long level is open
    tick(cfg, state, 70, 180001)
    assert len(state["positions"]) == 4 and not finished(state)
    assert "вне диапазона" in state["diagnostics"]["BTCUSDT"][0]["reason"]


def test_entry_conditions_gate_the_start():
    entry = filters(indicator("PRICE", 100, ">", 1, period=2))
    cfg = make(entry=entry)
    state = initial_state(1000)
    arm_run(state, cfg)
    tick(cfg, state, 95, 180000)
    assert not state["positions"]
    assert state["diagnostics"]["BTCUSDT"][0]["reason"] == "Ожидание условий входа"
    tick(cfg, state, 101, 240000)
    assert state["positions"]


@pytest.mark.parametrize("action", ["stop", "continue"])
def test_exit_signal_closes_the_deal_then_stops_or_continues(action):
    exit_ = filters(indicator("PRICE", 85, "<", 1, period=2))
    cfg = make(exit_signal=exit_, exit_action=action)
    state = initial_state(1000)
    arm_run(state, cfg)
    tick(cfg, state, 92, 180000)
    assert state["positions"]
    tick(cfg, state, 84, 240000)
    assert not state["positions"]
    tick(cfg, state, 92, 300000)
    if action == "stop":
        assert not state["positions"] and finished(state)
    else:
        assert state["positions"] and state["strategy"]["BTCUSDT"]["vgrid"]["number"] == 2


def test_old_grid_bots_keep_the_classic_mode():
    cfg = defaults("GRID")
    cfg["name"] = "Old grid"
    validate(cfg)
    assert cfg["grid"]["mode"] == "classic"
    bad = make()
    bad["grid"]["upper"] = 80
    with pytest.raises(ValueError, match="Верхняя граница"):
        validate(bad)
    with pytest.raises(ValueError, match="одно из двух"):
        make(step_pct=1)


def test_grid_deal_start_and_cycles_commit_through_the_real_paper_ledger(tmp_path):
    """Windows soak 18.12: a non-execution GRID_DEAL event crashed every worker."""
    from bcc.storage import Store
    cfg = make(side="NEUTRAL", lower=None, upper=None, lower_pct=1, upper_pct=1, orders=10)
    (tmp_path / "bot").mkdir()
    store = Store(tmp_path / "bot", 1000)
    with store.transaction() as (state, events):
        arm_run(state, cfg)
    for n, price in enumerate((100, 99.45, 100.6, 100)):
        with store.transaction() as (state, events):
            tick(cfg, state, price, 180000 + n, events)
            state.pop("_books", None)
    state = store.read(include_charts=False)
    assert state["strategy"]["BTCUSDT"]["vgrid"]["number"] == 1
    assert cycles(state) >= 1
    store.audit()
    assert all(e["action"] in ("OPEN", "CLOSE", "DCA", "PARTIAL") for e in store.history())
