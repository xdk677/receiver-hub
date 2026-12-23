"""Bounded, non-replaying first burst retained separately from rolling statistics."""

import threading
import time


class FirstBurst:
    def __init__(self, seconds=15, limit=2 * 1024 * 1024):
        self.seconds = seconds
        self.limit = limit
        self._lock = threading.Lock()
        self._data = bytearray()
        self._until = None
        self._sealed = False

    def add(self, chunk):
        if not chunk or self._sealed:
            return
        with self._lock:
            now = time.monotonic()
            if self._until is None:
                self._until = now + self.seconds
            if now < self._until:
                self._data.extend(chunk[: self.limit - len(self._data)])
            self._sealed = now >= self._until or len(self._data) >= self.limit

    def seal(self):
        with self._lock:
            if self._data:
                self._sealed = True

    def sample(self):
        with self._lock:
            return bytes(self._data)

    def size(self):
        with self._lock:
            return len(self._data)
