# DCA-бот в стиле Veles (только PAPER)

Модуль `bcc/veles_dca.py` собирает конфиг стратегии VELES так, чтобы бот вёл себя
как DCA-бот Veles. Код свой: поведение восстановлено по публичной справке
Veles, их код и тексты не копировались. Реальные ордера не отправляются.

Источники (публичная справка, прочитана 17.12.2026):
- https://help.veles.finance/ru — разделы про DCA-бота: общие настройки,
  ордера (простой, свой, сигнал), тейк-профит, стоп-лосс, трейлинг,
  фильтры входа, мультипарный бот, «Остановить бота после N сделок».

## Соответствие параметров

| Настройка Veles | Параметр `veles_dca(...)` | Где в BCC |
|---|---|---|
| Пары (одна или несколько) | `pairs` | `symbols`; при нескольких парах `max_active_deals=1` |
| Лонг / шорт | `side` | `sections[].side` |
| Депозит | `deposit` | `capital`, 100% на сделку |
| Плечо, кросс/изолированная | `leverage`, `margin_mode` | `settings.leverage`, `margin_mode` |
| Условия открытия сделки | `entry=filters(...)` | `sections[].entry` |
| Без условий (вход сразу после закрытия) | `entry=None` | `entry_mode="immediate"`, только для одной пары |
| Фильтр «на закрытии бара» / «раз в минуту» | `indicator(..., every_minute=)` | `trigger` условия |
| Обратный сигнал | `indicator(..., reverse=True)` | `reversed_condition()` в `bcc/indicators.py` |
| Совпадение фильтров на разных таймфреймах | `filters(..., hold=True)` | сигнал держится до конца своей свечи |
| Ордера: простой режим | `order_mode="simple"`, `orders`, `coverage_pct`, `martingale_pct`, `first_offset_pct`, `logarithmic` | `orders` + `plan()` |
| Частичное выставление сетки | `partial_orders` | `partial_count` |
| Подтяжка сетки | `pull_up_pct` | `pull_up_pct` |
| Ордера: свой режим | `order_mode="custom"`, `custom_orders=[(отступ %, объём %)]` | `orders.custom` |
| Ордера: по сигналу | `order_mode="signal"`, `averaging_signal`, `averaging_min_step_pct`, `averaging_from` | `signal_spacing_pct`, `signal_reference` |
| Тейк-профит простой | `take_profit="simple"`, `take_profit_pct` | `profit` |
| Тейк-профит свой (несколько целей) | `take_profits=[(цель %, объём %)]` | `profit.targets` |
| Тейк-профит по сигналу + минимальный PnL | `take_profit="signal"`, `exit_signal`, `exit_min_pnl_pct` | `exit` + `profit.minimum_pct` |
| Безубыток | `breakeven`, `breakeven_offset_pct` | `profit.breakeven*` |
| Трейлинг | `trailing=(активация %, отступ %)` | `profit.trailing` |
| Стоп-лосс % / по сигналу / оба | `stop_loss`, `stop_loss_pct`, `stop_signal`, `stop_from` | `stop` |
| Минимальный отступ стопа по сигналу | `stop_min_offset_pct` | `stop.minimum_pct` |
| Остановить бота после стоп-лосса | `stop_bot_after_stop` | `stop.stop_after` |
| Остановить бота после N сделок | `stop_after_deals` | `deal_limit`; при запуске во время сделки она считается первой |
| Реинвест прибыли | `reinvest_pct` | `capital.reinvest_pct` |
| Бот «один ордер» | `single_order(...)` | свой режим с одним ордером на 100% |

## Чего нет или что не проверено

- Сигналы TradingView, подписки на сигналы и расписание работы бота.
- «Включать позицию на бирже» — к PAPER не относится.
- Ручные действия со сделкой (докупить, закрыть по рынку из карточки).
- Поля новых настроек в окне конструктора.
- «Обратный сигнал» для осцилляторов: в справке пример только для полос
  Боллинджера; для RSI и похожих зеркалим уровень (30 → 70), это наш вывод.
- Сверка с живым ботом Veles на бирже не делалась.
