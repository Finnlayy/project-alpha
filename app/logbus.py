"""
Thread-safe event bus: ring buffer + SSE fanout.
The 'watchdog buffered events' the UI shows are these real engine events.
"""
from __future__ import annotations

import itertools
import json
import threading
import time
from collections import deque
from typing import Any, Callable, Dict, List, Optional


class LogBus:
    def __init__(self, capacity: int = 512, persist_fn: Optional[Callable[[str, str, str, str], None]] = None):
        self._lock = threading.RLock()
        self._seq = itertools.count(1)
        self._ring: deque = deque(maxlen=capacity)
        self._subs: List[Callable[[str, Any], None]] = []
        self._persist_fn = persist_fn
        self.capacity = capacity
        self.dropped = 0

    def set_persist_fn(self, fn: Optional[Callable[[str, str, str, str], None]]) -> None:
        with self._lock:
            self._persist_fn = fn

    def preload(self, persisted_rows: List[Dict[str, Any]]) -> int:
        """Seed the in-memory ring from persisted DataLake events on boot."""
        loaded = 0
        with self._lock:
            for row in persisted_rows[-self.capacity :]:
                level = row.get("level", "info")
                self._ring.append({
                    "id": f"EVT-DB-{row.get('id', next(self._seq))}",
                    "timestamp": int(row.get("ts") or time.time() * 1000),
                    "level": level,
                    "module": row.get("module", "System"),
                    "message": row.get("message", ""),
                    "strategyId": row.get("strategy_id") or "",
                    "severity": {"info": "INFO", "warn": "WARN", "error": "ERROR", "trade": "OK"}.get(level, "INFO"),
                    "persisted": True,
                })
                loaded += 1
        return loaded

    def emit(self, level: str, module: str, message: str, strategy_id: str = "") -> Dict[str, Any]:
        event = {
            "id": f"EVT-{next(self._seq):06d}",
            "timestamp": int(time.time() * 1000),
            "level": level,
            "module": module,
            "message": message,
            "strategyId": strategy_id,
            "severity": {"info": "INFO", "warn": "WARN", "error": "ERROR", "trade": "OK"}.get(level, "INFO"),
        }
        with self._lock:
            self._ring.append(event)
            subs = list(self._subs)
            persist_fn = self._persist_fn
        if persist_fn is not None:
            try:
                persist_fn(level, module, message, strategy_id)
            except Exception:
                pass
        for cb in subs:
            try:
                cb("event", event)
            except Exception:
                self.dropped += 1
        return event

    def buffer(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._ring)

    def flush(self) -> int:
        with self._lock:
            n = len(self._ring)
            self._ring.clear()
            return n

    def fill_percent(self) -> int:
        with self._lock:
            return round(100.0 * len(self._ring) / self.capacity)

    def subscribe(self, cb: Callable[[str, Any], None]) -> None:
        with self._lock:
            self._subs.append(cb)

    def unsubscribe(self, cb: Callable[[str, Any], None]) -> None:
        with self._lock:
            if cb in self._subs:
                self._subs.remove(cb)
