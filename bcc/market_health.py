"""Pure market-availability projection for the UI; never confuses PID with market health."""
import time


# The exchange's own metadata says the coin is not a tradable USDT perpetual
# (delisted, delivering, pre-launch). That is a fact about the coin, not a
# failure of market data: the bot skips it and keeps trading the others.
NOT_TRADABLE_PREFIX = "Метаданные не подтверждают доступный бессрочный USDT-контракт"


def _not_tradable(error):
    return isinstance(error, str) and error.startswith(NOT_TRADABLE_PREFIX)


def record_market_outcome(health, symbol, *, quote=None, history=None):
    """Track recovery per symbol/channel; cumulative errors remain evidence."""
    untradable = health.setdefault('untradable_symbols', {})
    before_untradable = dict(untradable)
    if _not_tradable(quote) or _not_tradable(history):
        # Anton's fleet, 2026-12-19: two coins Bybit no longer lists as
        # trading kept bot "1" in "ошибки рыночных данных" for hours.
        untradable[symbol] = 'Bybit: монета не торгуется как бессрочный USDT-контракт'
        row = health.setdefault('unavailable_symbols', {}).get(symbol)
        if isinstance(row, dict):
            for channel in ('quote', 'history'):
                if _not_tradable(row.get(channel)):
                    row.pop(channel)
            if not row:
                health['unavailable_symbols'].pop(symbol, None)
        quote = None if _not_tradable(quote) else quote
        history = None if _not_tradable(history) else history
    elif quote == '' or (quote is None and history == ''):
        untradable.pop(symbol, None)  # a fresh book proves it trades again
    unavailable = health.setdefault('unavailable_symbols',{})
    row = unavailable.setdefault(symbol,{})
    before = dict(row)
    for channel,error in (('quote',quote),('history',history)):
        if error is None:
            continue  # No observation of this channel, not proof of recovery.
        if error:
            row[channel] = str(error)[:500]
            # Time of the actual failed observation; a persisted error by
            # itself cannot establish when a source last failed.
            health.setdefault('last_failed_utc', {})[channel] = time.time()
        else:
            if channel in row:
                health.setdefault('last_recovered_utc', {})[channel] = time.time()
            row.pop(channel,None)
    if not row:
        unavailable.pop(symbol,None)
    return row != before or untradable != before_untradable


def display_market_status(status, process, now=None):
    if status != "Работает" or not isinstance(process, dict):
        return status
    health = process.get("market_health")
    if not isinstance(health, dict):
        return status
    pressure = health.get('scheduler_pressure')
    if (isinstance(pressure, dict) and pressure.get('entry_admission_paused', pressure.get('scan_paused'))
            and pressure.get('unmarked_priority', 0) > 0):
        return 'Работает · нет свежих цен открытых позиций; новые входы приостановлены'
    current = health.get('unavailable_symbols')
    has_errors = bool(current) if isinstance(current,dict) else bool(health.get('market_errors'))
    if not has_errors:
        untradable = health.get('untradable_symbols')
        if isinstance(untradable, dict) and untradable:
            return f"Работает · пропущено монет, которые не торгуются на Bybit: {len(untradable)}"
        return status
    recent = health.get("last_completed_utc")
    if type(recent) not in (int, float) or (now if now is not None else time.time()) - recent > 15:
        return "Работает · нет свежих рыночных данных"
    return "Работает · ошибки рыночных данных"
