from collections import deque
from datetime import datetime, timezone
import threading


class _TelemetryStore:
    def __init__(self, max_events: int = 20) -> None:
        self._lock = threading.Lock()
        self.rate_limit_count = 0
        self.server_error_count = 0
        self._recent_events: deque[dict[str, str]] = deque(maxlen=max_events)

    def record_rate_limit(self, scope: str, ip: str) -> None:
        with self._lock:
            self.rate_limit_count += 1
            self._recent_events.appendleft(
                {
                    "kind": "429",
                    "detail": f"Rate limit ({scope}) from {ip}",
                    "at": datetime.now(timezone.utc).strftime("%d %b %H:%M:%S UTC"),
                }
            )

    def record_server_error(self, path: str, exc_type: str) -> None:
        with self._lock:
            self.server_error_count += 1
            self._recent_events.appendleft(
                {
                    "kind": "500",
                    "detail": f"{exc_type} on {path}",
                    "at": datetime.now(timezone.utc).strftime("%d %b %H:%M:%S UTC"),
                }
            )

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "rate_limit_count": self.rate_limit_count,
                "server_error_count": self.server_error_count,
                "recent_events": list(self._recent_events)[:8],
            }

    def reset(self) -> None:
        with self._lock:
            self.rate_limit_count = 0
            self.server_error_count = 0
            self._recent_events.clear()


_store = _TelemetryStore()


def record_rate_limit(scope: str, ip: str) -> None:
    _store.record_rate_limit(scope, ip)


def record_server_error(path: str, exc_type: str) -> None:
    _store.record_server_error(path, exc_type)


def get_telemetry_snapshot() -> dict:
    return _store.snapshot()


def reset_telemetry() -> None:
    _store.reset()
