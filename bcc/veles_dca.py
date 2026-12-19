"""Build a VELES-strategy PAPER bot laid out like a Veles DCA bot.

The behaviour lives in the existing VELES engine (bcc/strategies.Veles and
bcc/trading). This module only maps the parameters of one Veles DCA bot onto
one BCC bot with a single section, so every Veles field has exactly one place:

* one or several pairs; several pairs = Veles multipair, one deal at a time;
* "Условия открытия сделки": filters, or none (re-enter right after a close);
* filter groups hold their crossings for the candle of their own timeframe;
* orders: simple / custom (one order = single-order bot) / signal;
* take profit: simple / custom (+ breakeven) / signal (+ minimum PnL),
  optional trailing;
* stop loss: percent after the whole grid / signal / both, optional bot stop;
* "Остановить бота после N сделок", reinvest (<= 50%).

PAPER only: nothing here can reach an exchange order endpoint.
"""
from copy import deepcopy

from .config import condition, defaults, group, validate

ORDER_MODES = {"simple": "simple", "custom": "custom", "signal": "signal",
               "Простой": "simple", "Свой": "custom", "Сигнал": "signal"}
TP_MODES = {"simple": "simple", "custom": "custom", "signal": "signal",
            "Простой": "simple", "Свой": "custom", "Сигнал": "signal"}


def filters(*conditions, operator="AND", groups=(), hold=True):
    """A Veles filter set: all filters must coincide (AND) by default."""
    spec = {"operator": operator, "conditions": [deepcopy(c) for c in conditions]}
    if groups:
        spec["groups"] = [deepcopy(g) for g in groups]
    spec["hold"] = hold
    return spec


def indicator(name, value, comparison, timeframe, *, period=14, every_minute=False,
              reverse=False, params=None, reference="number", **extra):
    """One Veles filter. ``every_minute`` = "Раз в минуту" instead of bar close."""
    c = condition(name, value, comparison, timeframe)
    c.update(period=period, trigger="intrabar" if every_minute else "bar_close",
             reference=reference, params=dict(params or {}))
    if reverse:
        c["reverse"] = True
    c.update(extra)
    return c


def veles_dca(*, name, pairs, side="LONG", deposit=100.0, leverage=1.0,
              margin_mode="CROSS", entry=None,
              order_mode="simple", coverage_pct=10.0, orders=10,
              martingale_pct=5.0, first_offset_pct=0.0, logarithmic=1.0,
              partial_orders=None, pull_up_pct=0.0, custom_orders=None,
              averaging_signal=None, averaging_min_step_pct=0.5,
              averaging_from="last",
              take_profit="simple", take_profit_pct=1.0, take_profits=None,
              breakeven=None, breakeven_offset_pct=0.0, exit_signal=None,
              exit_min_pnl_pct=0.1, trailing=None,
              stop_loss=None, stop_loss_pct=3.0, stop_signal=None,
              stop_min_offset_pct=None, stop_from="last", stop_bot_after_stop=False,
              stop_after_deals=None, reinvest_pct=0.0,
              fee_rate=0.0006, slippage_pct=0.02):
    """Return a validated BCC PAPER config for one Veles DCA bot.

    ``entry`` None = "Условия открытия сделки" off (single pair only, as on
    Veles). ``trailing`` = (activation_pct, distance_pct). ``breakeven`` =
    "average" or "take_profit". ``stop_loss`` = None / "percent" / "signal" /
    "both".
    """
    if isinstance(pairs, str):
        pairs = [pairs]
    pairs = [p if p.endswith("USDT") else p + "USDT" for p in pairs]
    mode = ORDER_MODES[order_mode]
    tp = TP_MODES[take_profit]
    cfg = defaults("VELES")
    cfg.update(name=name, symbols=pairs, capital=float(deposit),
               reinvest=reinvest_pct > 0, deal_limit=stop_after_deals,
               max_active_deals=1 if len(pairs) > 1 else None,
               coin_overrides={})
    s = cfg["settings"]
    s.update(leverage=float(leverage), margin_mode=margin_mode,
             allocation_mode="percent", allocation_pct=100.0,
             reinvest_pct=float(reinvest_pct) if reinvest_pct > 0 else 20.0,
             fee_rate=fee_rate, slippage_pct=slippage_pct, daily_loss_pct=100.0,
             stop_after_cycle=False)
    o = s["orders"]
    o.update(mode=mode, count=int(orders), coverage_pct=float(coverage_pct),
             martingale_pct=float(martingale_pct),
             first_offset_pct=float(first_offset_pct),
             logarithmic=float(logarithmic),
             partial_count=int(partial_orders or orders),
             pull_up_pct=float(pull_up_pct))
    if custom_orders is not None:
        o["custom"] = [dict(offset_pct=float(a), volume_pct=float(b)) for a, b in custom_orders]
    if mode == "signal":
        if averaging_signal is None:
            raise ValueError("Режим «Сигнал»: укажите фильтры усреднения")
        o.update(signal=deepcopy(averaging_signal),
                 signal_spacing_pct=float(averaging_min_step_pct),
                 signal_reference="entry" if averaging_from == "entry" else "last")
    p = s["profit"]
    p.update(mode=tp, pct=float(take_profit_pct), trailing=trailing is not None,
             breakeven=breakeven is not None,
             breakeven_reference=breakeven or "average",
             breakeven_offset_pct=float(breakeven_offset_pct),
             minimum_pct=float(exit_min_pnl_pct) if tp == "signal" else None)
    if trailing is not None:
        p.update(activation_pct=float(trailing[0]), distance_pct=float(trailing[1]))
    if take_profits is not None:
        p["targets"] = [dict(pct=float(a), volume_pct=float(b)) for a, b in take_profits]
    st = s["stop"]
    st.update(mode=stop_loss or "none", pct=float(stop_loss_pct),
              reference="average" if stop_from == "average" else "last",
              minimum_pct=None if stop_min_offset_pct is None else -abs(float(stop_min_offset_pct)),
              stop_after=bool(stop_bot_after_stop))
    if stop_signal is not None:
        st["signal"] = deepcopy(stop_signal)
    exit_spec = deepcopy(exit_signal) if exit_signal is not None else filters(
        indicator("RSI", 70 if side == "LONG" else 30,
                  "cross_up" if side == "LONG" else "cross_down", 5))
    if tp == "signal" and exit_signal is None:
        raise ValueError("Тейк-профит «Сигнал»: укажите фильтры выхода")
    section = {
        "id": "deal", "label": f"{side} DCA", "enabled": True, "side": side,
        "entry_mode": "filters" if entry is not None else "immediate",
        "entry": deepcopy(entry) if entry is not None else filters(
            indicator("RSI", 0, ">", 1)),
        "exit": exit_spec, "overrides": {},
    }
    cfg["sections"] = [section]
    validate(cfg)
    return cfg


def single_order(**kw):
    """Veles one-order bot: "Свой" mode with a single order of 100%."""
    offset = kw.pop("first_offset_pct", 0.0)
    return veles_dca(order_mode="custom", custom_orders=[(offset, 100.0)], orders=1,
                     **kw)


def veles_grid(*, name, pair, side="LONG", deposit=100.0, leverage=1.0,
               margin_mode="CROSS", entry=None, exit_signal=None,
               exit_action="stop", lower=None, upper=None, lower_pct=None,
               upper_pct=None, orders=None, step_pct=None,
               fee_rate=0.0006, slippage_pct=0.02):
    """Return a validated BCC PAPER config for one Veles GRID bot.

    The range is either absolute (``lower``/``upper``) or in percent from the
    entry price (``lower_pct``/``upper_pct``). Give either ``orders`` (number
    of grid steps) or ``step_pct``. ``side`` is LONG, SHORT or NEUTRAL.
    ``exit_action`` = "stop" or "continue" after the exit signal.
    """
    pair = pair if pair.endswith("USDT") else pair + "USDT"
    if (orders is None) == (step_pct is None):
        raise ValueError("GRID: укажите число ордеров или шаг, одно из двух")
    by_price = lower is not None or upper is not None
    if by_price == (lower_pct is not None or upper_pct is not None):
        raise ValueError("GRID: укажите границы ценой или процентами, одно из двух")
    cfg = defaults("GRID")
    cfg.update(name=name, symbols=[pair], capital=float(deposit), coin_overrides={})
    cfg["settings"].update(leverage=float(leverage), margin_mode=margin_mode,
                           allocation_mode="percent", allocation_pct=100.0,
                           fee_rate=fee_rate, slippage_pct=slippage_pct,
                           daily_loss_pct=100.0, stop_after_cycle=False)
    g = cfg["grid"]
    g.update(mode="veles", side=side.upper(), deposit_usdt=float(deposit),
             range_mode="price" if by_price else "percent",
             level_mode="count" if orders is not None else "step",
             entry=deepcopy(entry), exit_signal=deepcopy(exit_signal),
             exit_action=exit_action)
    if by_price:
        g.update(lower=float(lower), upper=float(upper))
    else:
        g.update(lower_pct=float(lower_pct), upper_pct=float(upper_pct))
    if orders is not None:
        g["levels"] = int(orders)
    else:
        g["step_pct"] = float(step_pct)
    validate(cfg)
    return cfg
