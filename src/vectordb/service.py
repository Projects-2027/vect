from __future__ import annotations

import hashlib
import json
import threading
from typing import Any

from .cache import SearchCache
from .storage import Store


class VectorService:
    def __init__(self, store: Store, cache: SearchCache):
        self.store = store
        self.cache = cache
        self._lock = threading.Lock()
        self._generation = 0

    def search(self, collection: str, **kwargs: Any) -> list[dict[str, Any]]:
        key_data = {"collection": collection, **kwargs}
        key = hashlib.sha256(json.dumps(key_data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with self._lock:
            generation = self._generation
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        result = self.store.search(collection, **kwargs)
        with self._lock:
            if generation == self._generation:
                self.cache.put(key, result)
        return result

    def invalidate(self) -> None:
        with self._lock:
            self._generation += 1
            self.cache.clear()
