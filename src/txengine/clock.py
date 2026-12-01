"""Injectable time source. All timestamps are integer milliseconds."""
import threading
import time


class SystemClock:
    def now_ms(self) -> int:
        return time.time_ns() // 1_000_000


class ManualClock:
    """Deterministic clock for tests and simulation."""

    def __init__(self, start_ms: int = 1_700_000_000_000):
        self._t = start_ms
        self._lock = threading.Lock()

    def now_ms(self) -> int:
        with self._lock:
            return self._t

    def advance(self, ms: int) -> int:
        with self._lock:
            self._t += ms
            return self._t

    def set(self, ms: int) -> None:
        with self._lock:
            self._t = ms
