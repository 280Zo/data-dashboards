"""Token-bucket rate limiter shared by every request a source makes."""

import threading
import time
from collections.abc import Callable


class TokenBucket:
    def __init__(
        self,
        rate_per_second: float,
        burst: int = 1,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if rate_per_second <= 0:
            raise ValueError("rate_per_second must be positive")
        if burst < 1:
            raise ValueError("burst must be at least 1")
        self.rate = rate_per_second
        self.capacity = float(burst)
        self._tokens = float(burst)
        self._clock = clock
        self._sleep = sleep
        self._last = clock()
        self._lock = threading.Lock()

    def _refill(self) -> None:
        now = self._clock()
        self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.rate)
        self._last = now

    def acquire(self) -> None:
        while True:
            with self._lock:
                self._refill()
                if self._tokens >= 1:
                    self._tokens -= 1
                    return
                wait = (1 - self._tokens) / self.rate
            self._sleep(wait)


class MultiBucket:
    """Takes a token from every bucket, e.g. a general read budget plus a stricter per-endpoint one."""

    def __init__(self, *buckets: TokenBucket) -> None:
        if not buckets:
            raise ValueError("at least one bucket is required")
        self.buckets = buckets

    def acquire(self) -> None:
        for bucket in self.buckets:
            bucket.acquire()


def per_minute(requests_per_minute: float, burst: int = 1, **kwargs) -> TokenBucket:
    return TokenBucket(requests_per_minute / 60.0, burst=burst, **kwargs)
