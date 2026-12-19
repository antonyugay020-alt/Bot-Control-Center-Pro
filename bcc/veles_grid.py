"""GRID bot that follows the Veles GRID rules on the PAPER engine.

A deal is one run of the grid. The range [lower, upper] is cut into price
levels; every level owns one cycle: an opening order at its level and a
closing order one level further in the profit direction. A cycle opens when
the price reaches its level, closes when the price reaches the next level,
and the level is then ready again. Long cycles buy at a level and sell one
level up, short cycles sell and buy back one level down, and a neutral grid
runs long cycles below the entry price and short cycles above it.

The deposit, multiplied by leverage, is split evenly over the cycles. Nothing
happens automatically when the price leaves the range; only the optional exit
signal ends the deal, after which the bot either stops or starts a new deal.
"""
from copy import deepcopy

from .indicators import evaluate
from .trading import enter, exit_position, fill_price


def grid_prices(g, entry_price):
    """Price points of the grid, from the lower bound up."""
    if g["range_mode"] == "percent":
        lower = entry_price * (1 - g["lower_pct"] / 100)
        upper = entry_price * (1 + g["upper_pct"] / 100)
    else:
        lower, upper = float(g["lower"]), float(g["upper"])
    if g["level_mode"] == "step":
        prices, ratio = [lower], 1 + g["step_pct"] / 100
        while prices[-1] * ratio <= upper * (1 + 1e-12) and len(prices) <= 100:
            prices.append(prices[-1] * ratio)
        return prices
    n = int(g["levels"])
    return [lower + (upper - lower) * k / n for k in range(n + 1)]


def grid_cycles(g, prices, entry_price):
    """One cycle per level: (index, side, open price, close price)."""
    cycles = []
    for i, level in enumerate(prices):
        if g["side"] == "LONG" or g["side"] == "NEUTRAL" and level < entry_price:
            if i + 1 < len(prices):
                cycles.append((i, "LONG", level, prices[i + 1]))
        elif g["side"] == "SHORT" or g["side"] == "NEUTRAL" and level > entry_price:
            if i > 0:
                cycles.append((i, "SHORT", level, prices[i - 1]))
    return cycles


def _close_all(cfg, state, events, symbol, bid, ask, now_ms, reason, record):
    for key, p in list(state["positions"].items()):
        if p["symbol"] == symbol and p.get("section", "").startswith("vgrid_"):
            if p.get("exit_pending"):
                continue
            exit_position(state, events, key,
                          fill_price(p["side"], "EXIT", bid, ask, p["settings"]), reason)
            record(cfg, state, key, p, now_ms)


def process(cfg, state, events, symbol, bars, bid, ask, now_ms, settings, g, record):
    runtime = state["strategy"].setdefault(symbol, {})
    deal = runtime.get("vgrid")
    diagnostics = []
    stopped = state["strategy"].get("draining")

    if deal is None and not stopped and not settings["disabled"]:
        if g["entry"] is not None:
            res = evaluate(g["entry"], bars, now_ms, runtime.get("vgrid_entry_clocks", {}))
            runtime["vgrid_entry_clocks"] = res.clocks
            started = res.matched
        else:
            started = True
        if started:
            mid = (bid + ask) / 2
            prices = grid_prices(g, mid)
            cycles = grid_cycles(g, prices, mid)
            deal = runtime["vgrid"] = dict(
                entry=mid, prices=prices, started=now_ms, params=deepcopy(g),
                cycles=[list(c) for c in cycles], closed=0, number=runtime.get("vgrid_number", 0) + 1)
            runtime["vgrid_number"] = deal["number"]
            runtime.pop("vgrid_exit_clocks", None)
            # ``events`` is the PAPER execution ledger: only fills belong
            # there. The deal start lives in ``runtime["vgrid"]``.
        else:
            state["diagnostics"][symbol] = [
                {"section": "GRID", "reason": "Ожидание условий входа",
                 "conditions": res.observations}]
            return

    if deal is None:
        state["diagnostics"][symbol] = [{"section": "GRID", "reason": "Бот остановлен"}]
        return

    params = deal["params"]
    if params["exit_signal"] is not None:
        res = evaluate(params["exit_signal"], bars, now_ms, runtime.get("vgrid_exit_clocks", {}))
        runtime["vgrid_exit_clocks"] = res.clocks
        if res.matched:
            _close_all(cfg, state, events, symbol, bid, ask, now_ms, "GRID_EXIT_SIGNAL", record)
            runtime.pop("vgrid", None)
            if params["exit_action"] == "stop":
                state["strategy"]["draining"] = True
            state["diagnostics"][symbol] = [{"section": "GRID", "reason": "Выход по сигналу"}]
            return

    n = max(1, len(deal["cycles"]))
    margin = params["deposit_usdt"] / n
    for index, side, open_price, close_price in deal["cycles"]:
        key = f"{symbol}:vgrid_{index}"
        p = state["positions"].get(key)
        quote = bid if side == "LONG" else ask      # what a close would get
        touch = ask if side == "LONG" else bid      # what an open would pay
        if p is not None:
            if p.get("exit_pending"):
                continue
            if (quote - close_price) * (1 if side == "LONG" else -1) >= 0:
                exit_position(state, events, key,
                              fill_price(side, "EXIT", bid, ask, p["settings"]), "GRID_CYCLE")
                if record(cfg, state, key, p, now_ms):
                    deal["closed"] += 1
                    state["stats"].setdefault(f"{symbol}:vgrid", {}).setdefault("cycles", 0)
                    state["stats"][f"{symbol}:vgrid"]["cycles"] += 1
            continue
        if stopped or settings["disabled"]:
            continue
        # A just-closed level waits until the price is back at its own level.
        if (touch - open_price) * (1 if side == "LONG" else -1) <= 0:
            ok, why = enter(state, events, key, symbol, side, settings,
                            fill_price(side, "ENTRY", bid, ask, settings), margin,
                            [{"price": open_price, "weight": 1}], f"vgrid_{index}")
            if not ok:
                diagnostics.append({"section": f"GRID {index + 1}", "reason": why})
    lo, hi = deal["prices"][0], deal["prices"][-1]
    where = "внутри диапазона" if lo <= bid <= hi else "вне диапазона"
    state["diagnostics"][symbol] = [{
        "section": "GRID",
        "reason": f"Диапазон {lo:g}–{hi:g}, уровней {len(deal['prices'])}, "
                  f"циклов закрыто {deal['closed']}; цена {where}"}] + diagnostics
