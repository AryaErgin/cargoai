"""In-process per-IP failed-login limiter (plan section 5 with the Q5 scope cut).

IP addresses are never stored in the database and never logged. Consequences, accepted for the pilot:
- the window is per worker process (N uvicorn workers allow up to N x the limit), and
- it resets when the process restarts.
Behind a reverse proxy every client shares the proxy address until Q4 (forwarded headers) is decided.
"""
from collections import OrderedDict, deque
from datetime import datetime, timedelta
from threading import Lock

from auth import config


class FailureWindow:
    """Thread-safe sliding window: `limit` failures within `window` block the key until the oldest expires."""

    def __init__(self, limit: int = config.IP_FAILURE_LIMIT, window: timedelta = config.ATTEMPT_WINDOW,
                 max_keys: int = 10_000):
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self._failures: OrderedDict[str, deque] = OrderedDict()
        self._lock = Lock()

    def _live(self, key: str, now: datetime):
        times = self._failures.get(key)
        if times is None:
            return None
        while times and times[0] <= now - self.window:
            times.popleft()
        if not times:
            del self._failures[key]
            return None
        return times

    def is_blocked(self, key: str, now: datetime) -> bool:
        with self._lock:
            times = self._live(key, now)
            return times is not None and len(times) >= self.limit

    def record_failure(self, key: str, now: datetime) -> None:
        with self._lock:
            times = self._live(key, now)
            if times is None:
                times = self._failures[key] = deque(maxlen=self.limit)
            times.append(now)
            self._failures.move_to_end(key)
            # Bounded memory: drop the least recently failing keys first.
            while len(self._failures) > self.max_keys:
                self._failures.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._failures.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._failures)


ip_failures = FailureWindow()
