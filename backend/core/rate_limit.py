from collections import defaultdict, deque
import math
import threading
import time

from fastapi import Request

from backend.core.telemetry import record_rate_limit


class _SlidingWindowLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str, max_requests: int, window_seconds: int) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            bucket = self._hits[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= max_requests:
                retry_after = max(1, int(math.ceil(bucket[0] + window_seconds - now)))
                return False, retry_after
            bucket.append(now)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


_limiter = _SlidingWindowLimiter()


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        first = forwarded.split(",", 1)[0].strip()
        if first:
            return first
    return request.client.host if request.client else "unknown"


def check_rate_limit(scope: str, request: Request, *, max_requests: int, window_seconds: int = 60) -> tuple[bool, int]:
    ip = client_ip(request)
    allowed, retry_after = _limiter.check(f"{scope}:{ip}", max_requests=max_requests, window_seconds=window_seconds)
    if not allowed:
        record_rate_limit(scope, ip)
    return allowed, retry_after


def reset_rate_limits() -> None:
    _limiter.reset()
