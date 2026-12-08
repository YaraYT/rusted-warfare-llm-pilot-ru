from __future__ import annotations

import threading
import time
from typing import Callable


class RequestThrottle:
    """One process-wide throttle shared by every model role and the fast layer.

    Rate windows are fixed to system-clock minute boundaries (Unix epoch minutes),
    not rolling 60-second windows.
    """

    def __init__(
        self,
        *,
        delay_enabled: bool = False,
        delay_seconds: float = 0.0,
        rate_limit_enabled: bool = False,
        requests_per_minute: int = 60,
        clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        if delay_seconds < 0 or delay_seconds > 3600:
            raise ValueError("delay_seconds must be between 0 and 3600")
        if requests_per_minute < 1 or requests_per_minute > 10000:
            raise ValueError("requests_per_minute must be between 1 and 10000")
        self.delay_enabled = bool(delay_enabled)
        self.delay_seconds = float(delay_seconds)
        self.rate_limit_enabled = bool(rate_limit_enabled)
        self.requests_per_minute = int(requests_per_minute)
        self._clock = clock
        self._sleep = sleeper
        self._lock = threading.Lock()
        self._minute: int | None = None
        self._used = 0
        self._last_request_at: float | None = None

    def wait_turn(self) -> None:
        if not self.delay_enabled and not self.rate_limit_enabled:
            return
        # Keep the lock while waiting: this serializes reservation across all roles.
        with self._lock:
            while True:
                now = self._clock()
                minute = int(now // 60)
                if minute != self._minute:
                    self._minute = minute
                    self._used = 0
                if self.rate_limit_enabled and self._used >= self.requests_per_minute:
                    self._sleep(max(0.001, (minute + 1) * 60 - now))
                    continue
                if self.delay_enabled and self._last_request_at is not None:
                    remaining = self._last_request_at + self.delay_seconds - now
                    if remaining > 0:
                        self._sleep(remaining)
                        continue
                now = self._clock()
                minute = int(now // 60)
                if minute != self._minute:
                    self._minute = minute
                    self._used = 0
                    continue
                if self.rate_limit_enabled and self._used >= self.requests_per_minute:
                    continue
                self._used += 1
                self._last_request_at = now
                return

    def status(self) -> dict[str, int | float | bool]:
        with self._lock:
            minute = int(self._clock() // 60)
            used = self._used if minute == self._minute else 0
            return {
                "delay_enabled": self.delay_enabled,
                "delay_seconds": self.delay_seconds,
                "rate_limit_enabled": self.rate_limit_enabled,
                "requests_per_minute": self.requests_per_minute,
                "requests_used_this_minute": used,
                "requests_remaining_this_minute": max(0, self.requests_per_minute - used),
            }
