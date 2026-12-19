"""One-minute Bybit linear kline WebSocket stream (current candle only).

REST remains responsible for historical backfill and continuity recovery.
Values never cross connection epochs; malformed or stale updates fail closed.
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from dataclasses import dataclass, replace
from .ws_dispatch import ReconnectBackoff

from .ws_quotes import StreamUnavailable

from .ws_symbols import USDT_SYMBOL as _SYMBOL

# Bybit pushes kline.1 rows only when the candle changes (1-60 s apart for
# quiet coins). While the same ordered socket keeps delivering frames for other
# symbols, a silent forming candle is unchanged, not lost. Confirmation never
# crosses the candle's own minute: after its end a genuine row is required.
KLINE_QUIET_CONFIRM_LAG_MS = 500
KLINE_QUIET_MAX_SILENCE = 60.0
# The Hub keeps a published candle for 0.75 s; re-publish quiet ones sooner.
KLINE_QUIET_NOTIFY_INTERVAL = .5
KLINE_QUIET_SWEEP_INTERVAL = .25


@dataclass(frozen=True)
class Candle:
    symbol: str
    start_ms: int
    end_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    confirmed: bool
    message_ms: int
    received_mono: float
    generation: int


class BybitKlineWS:
    ENDPOINT = "wss://stream.bybit.com/v5/public/linear"
    MAX_SUB_PER_MSG = 10

    def __init__(self, *, monotonic=time.monotonic, wall=time.time,
                 max_age=10., on_update=None, retain_confirmed=False):
        if (type(max_age) not in (int, float) or not math.isfinite(max_age)
                or not 0 < max_age <= 15):
            raise ValueError("invalid kline maximum age")
        self._mono, self._wall, self._max_age = monotonic, wall, max_age
        self.on_update = on_update
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._connected = False
        self._generation = 0
        self._symbols = set()
        self._socket = None
        self._candles = {}
        if type(retain_confirmed) is not bool:
            raise ValueError("invalid finalized candle candidate")
        self.retain_confirmed = retain_confirmed
        self._confirmed = {}
        self._liveness = None  # (exchange ms, monotonic, generation)
        self._notified = {}
        self._next_quiet_sweep = 0.
        self._counts = dict(quiet_notifications=0,frames=0,confirmed_frames=0,invalid=0,
                            retained=0,accepted=0,wrong_generation=0,
                            early_confirmation=0,subscription_acks=0,
                            wire_messages=0,wire_confirmed_rows=0,
                            multi_row_messages=0,rejected_envelopes=0,
                            oversized_envelopes=0)

    def sync_symbols(self, symbols):
        from .ws_dispatch import synchronize_bybit_symbols
        return synchronize_bybit_symbols(
            self, symbols, subscribed=self._symbols, topic="kline.1",
            caches=("_candles", "_confirmed"), subscribe=self.subscribe, error_type=StreamUnavailable,
        )

    def subscribe(self, symbols):
        if isinstance(symbols, str):
            symbols = [symbols]
        if not isinstance(symbols, (list, tuple, set)) or any(
                type(symbol) is not str or not _SYMBOL.fullmatch(symbol)
                for symbol in symbols):
            raise ValueError("invalid kline symbols")
        with self._lock:
            new = sorted(set(symbols) - self._symbols)
            self._symbols.update(new)
            socket = self._socket if self._connected else None
            if socket is not None:
                try:
                    self._send(socket, new)
                except Exception as exc:
                    self._invalidate()
                    try:
                        socket.close()
                    finally:
                        raise StreamUnavailable("kline subscription failed") from exc

    def _send(self, socket, symbols):
        for offset in range(0, len(symbols), self.MAX_SUB_PER_MSG):
            socket.send(json.dumps({
                "op": "subscribe",
                "args": ["kline.1." + symbol
                         for symbol in symbols[offset:offset + self.MAX_SUB_PER_MSG]],
            }))

    def _invalidate(self):
        self._generation += 1
        self._connected = False
        self._socket = None
        self._candles.clear()
        self._confirmed.clear()
        self._liveness = None
        self._notified.clear()

    def _quiet_due(self, now, current):
        """Quiet confirmed candles to re-publish now (called locked)."""
        if now < self._next_quiet_sweep or self._liveness is None:
            return ()
        self._next_quiet_sweep = now + KLINE_QUIET_SWEEP_INTERVAL
        due = []
        for symbol, candle in self._candles.items():
            if (symbol == current or symbol not in self._symbols
                    or candle.generation != self._generation
                    or now - self._notified.get(symbol, -math.inf) < KLINE_QUIET_NOTIFY_INTERVAL
                    or self._confirmed_candle(candle, now) is None):
                continue
            self._notified[symbol] = now
            due.append(symbol)
        self._counts["quiet_notifications"] += len(due)
        return tuple(due)

    def _confirmed_candle(self, candle, now):
        """The candle advanced to the socket's proven delivery time, or None."""
        live = self._liveness
        if (live is None or live[2] != candle.generation or not self._connected
                or candle.generation != self._generation
                or not 0 <= now - candle.received_mono <= KLINE_QUIET_MAX_SILENCE
                or not 0 <= now - live[1] <= self._max_age):
            return None
        at = live[0] - KLINE_QUIET_CONFIRM_LAG_MS
        if at > candle.end_ms:
            # The minute is over on the exchange clock: only a real row
            # (normally the confirm=true close) may describe it.
            return None
        if at <= candle.message_ms:
            return candle
        return replace(candle, message_ms=at, received_mono=max(candle.received_mono, live[1]))

    def disconnect(self, *, generation=None):
        with self._lock:
            if generation is not None and generation != self._generation:
                return False
            self._invalidate()

    def connect(self, socket=None):
        with self._lock:
            if self._stop.is_set():
                raise StreamUnavailable("kline transport stopped")
            self._invalidate()
            self._connected = True
            self._socket = socket
            return self._generation

    def ingest(self, payload, *, generation):
        if not isinstance(payload, dict):
            return False
        topic = payload.get("topic")
        if not isinstance(topic, str) or not topic.startswith("kline.1."):
            return False
        symbol = topic[len("kline.1."):]
        data = payload.get("data")
        with self._lock:
            self._counts["wire_messages"] += 1
            if isinstance(data, list) and len(data) > 16:
                self._counts["oversized_envelopes"] += 1
            if isinstance(data, list) and len(data) <= 16:
                self._counts["wire_confirmed_rows"] += sum(
                    type(row) is dict and row.get("confirm") is True for row in data)
                self._counts["multi_row_messages"] += int(len(data) > 1)
            valid = (payload.get("type") == "snapshot" and isinstance(data, list)
                     and 1 <= len(data) <= 16 and all(type(row) is dict for row in data))
            if valid and len(data) > 1:
                valid = (all(type(row.get("start")) is int for row in data)
                         and len({row["start"] for row in data}) == len(data))
            if not valid:
                self._counts["rejected_envelopes"] += 1
                return False
        # The wire contract is an array. Process each distinct minute through
        # the same original validation and generation fence; a newer forming
        # row must never hide an actual confirmation for the preceding minute.
        accepted = False
        for row in data:
            accepted = self._ingest_row(payload, symbol, row, generation) or accepted
        return accepted

    def _ingest_row(self, payload, symbol, row, generation):
        with self._lock:
            self._counts["frames"] += 1
            self._counts["confirmed_frames"] += int(row.get("confirm") is True)
        try:
            ts = payload["ts"]
            start = row["start"]
            end = row["end"]
            interval = row["interval"]
            confirmed = row["confirm"]
            op, hi, lo, cl, vol = (float(row[key]) for key in
                                   ("open", "high", "low", "close", "volume"))
            if (type(ts) is not int or type(start) is not int or type(end) is not int
                    or interval != "1" or type(confirmed) is not bool
                    or start % 60000 or end != start + 59999
                    or not -5 <= self._wall() - ts / 1000 <= self._max_age
                    or not -60 <= self._wall() * 1000 - start < 120000
                    or not all(math.isfinite(v) for v in (op, hi, lo, cl, vol))
                    or min(op, hi, lo, cl) <= 0 or vol < 0
                    or lo > min(op, cl) or hi < max(op, cl) or lo > hi):
                raise ValueError("invalid kline payload")
        except (KeyError, ValueError, TypeError, OverflowError):
            with self._lock:
                if self._connected and generation == self._generation:
                    self._candles.pop(symbol, None)
                self._counts["invalid"] += 1
            return False
        with self._lock:
            if (not self._connected or generation != self._generation or
                    symbol not in self._symbols):
                self._counts["wrong_generation"] += 1
                return False
            now = self._mono()
            live = self._liveness
            if live is None or live[2] != generation or ts > live[0]:
                self._liveness = (ts, now, generation)
            quiet = self._quiet_due(now, symbol)
            previous = self._candles.get(symbol)
            candle = Candle(symbol, start, end, op, hi, lo, cl, vol,
                            confirmed, ts, now, generation)
            # The forming-minute cursor and finalized historical evidence
            # have independent ordering. A late valid confirmation must
            # never roll the live candle backwards or disappear behind it.
            final_changed = False
            if self.retain_confirmed:
                from .closed_minutes import remember
                final_changed = remember(self._confirmed, candle)
                self._counts["retained"] += int(final_changed)
                self._counts["early_confirmation"] += int(confirmed and ts<end)
            out_of_order = previous is not None and (
                    start < previous.start_ms or
                    (start == previous.start_ms and
                     (ts < previous.message_ms or
                      (previous.confirmed and not confirmed))))
            if not out_of_order:
                self._candles[symbol] = candle
                self._notified[symbol] = now
            elif not final_changed:
                candle = None
            if candle is not None:
                self._counts["accepted"] += 1
        if self.on_update is not None:
            for name in quiet:
                try:
                    self.on_update("kline1", name)
                except Exception:
                    pass
            if candle is not None:
                try:
                    self.on_update("kline1", symbol)
                except Exception:
                    pass
        return candle is not None

    def transport_health(self):
        with self._lock:
            return dict(self._counts,subscribed=len(self._symbols),
                        received_symbols=len(self._candles),
                        confirmed_symbols=len(self._confirmed),
                        connection="connected" if self._connected else "reconnecting")

    def get_confirmed_candles(self, symbol):
        from .closed_minutes import snapshot
        with self._lock:
            if not self.retain_confirmed or not self._connected or symbol not in self._symbols:
                return []
            return snapshot(self._confirmed, symbol, int(self._wall() * 1000))

    def get_candle(self, symbol):
        with self._lock:
            candle = self._candles.get(symbol)
            if (not self._connected or candle is None or
                    candle.generation != self._generation):
                raise StreamUnavailable("Bybit minute candle absent or stale")
            if symbol in self._symbols:
                confirmed = self._confirmed_candle(candle, self._mono())
                if confirmed is not None:
                    candle = confirmed
            if (not 0 <= self._mono() - candle.received_mono <= self._max_age or
                    not -5 <= self._wall() - candle.message_ms / 1000 <= self._max_age):
                raise StreamUnavailable("Bybit minute candle absent or stale")
            return candle

    def run(self, *, websocket_app_factory=None, retry_delay=1.):
        if websocket_app_factory is None:
            try:
                from websocket import WebSocketApp
            except ImportError as exc:
                raise StreamUnavailable("websocket-client unavailable") from exc
            websocket_app_factory = WebSocketApp
        if (type(retry_delay) not in (int, float) or
                not math.isfinite(retry_delay) or not .1 <= retry_delay <= 30):
            raise ValueError("invalid retry delay")
        reconnect = ReconnectBackoff(base=retry_delay)
        self._stop.clear()
        while not self._stop.is_set():
            started = time.monotonic()
            self.disconnect()
            # Bind this session into callback defaults: loop-local variables
            # otherwise alias the NEXT socket after a reconnect.
            state = {"generation": None}

            def opened(socket, state=state):
                if self._stop.is_set():
                    socket.close()
                    return
                gen = self.connect(socket)
                state["generation"] = gen
                with self._lock:
                    self._send(socket, sorted(self._symbols))

            def received(socket, raw, state=state):
                try:
                    message = json.loads(raw)
                except (TypeError, ValueError):
                    return
                if not isinstance(message, dict):
                    return
                if message.get("op") in ("subscribe", "unsubscribe") and message.get("success") is False:
                    self.disconnect(generation=state["generation"])
                    socket.close()
                    return
                if message.get("op")=="subscribe" and message.get("success") is True:
                    with self._lock:
                        self._counts["subscription_acks"] += 1
                self.ingest(message, generation=state["generation"])

            def closed(socket, code, reason, state=state):
                self.disconnect(generation=state["generation"])

            socket = websocket_app_factory(
                self.ENDPOINT, on_open=opened, on_message=received,
                on_close=closed)
            try:
                socket.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as exc:
                logging.warning("Bybit minute kline WS reconnect: %s",
                                type(exc).__name__)
            finally:
                self.disconnect(generation=state["generation"])
            self._stop.wait(reconnect.after_session(
                max(0.0, time.monotonic() - started)))

    def stop(self):
        self._stop.set()
        with self._lock:
            socket = self._socket
        self.disconnect()
        if socket is not None:
            socket.close()
