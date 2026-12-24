from __future__ import annotations

import json
import time
from collections import OrderedDict
from threading import RLock
from typing import Any


class SearchCache:
    def __init__(self, capacity: int, ttl_seconds: int):
        self.capacity = capacity
        self.ttl_seconds = ttl_seconds
        self._items: OrderedDict[str, tuple[float, int, Any]] = OrderedDict()
        self._size_bytes = 0
        self._lock = RLock()

    def get(self, key: str) -> Any | None:
        if not self.capacity:
            return None
        now = time.monotonic()
        with self._lock:
            item = self._items.get(key)
            if item is None:
                return None
            expires_at, size_bytes, value = item
            if expires_at <= now:
                del self._items[key]
                self._size_bytes -= size_bytes
                return None
            self._items.move_to_end(key)
            return value

    def put(self, key: str, value: Any) -> None:
        if not self.capacity:
            return
        size_bytes = len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        if size_bytes > self.capacity:
            return
        with self._lock:
            existing = self._items.pop(key, None)
            if existing is not None:
                self._size_bytes -= existing[1]
            self._items[key] = (time.monotonic() + self.ttl_seconds, size_bytes, value)
            self._size_bytes += size_bytes
            self._items.move_to_end(key)
            while self._size_bytes > self.capacity:
                _, (_, removed_size, _) = self._items.popitem(last=False)
                self._size_bytes -= removed_size

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._size_bytes = 0
