"""令牌桶限速器，供下载线程共享。"""

from __future__ import annotations

import threading
import time


class RateLimiter:
    """线程安全的令牌桶；``rate`` 为字节/秒，0 或负数表示不限速。"""

    def __init__(self, rate: int = 0, burst: int | None = None) -> None:
        self.rate = max(0, int(rate or 0))
        self.burst = int(burst or max(self.rate, 1))
        self._tokens = float(self.burst)
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, nbytes: int) -> None:
        """阻塞直到允许发送 ``nbytes`` 字节的额度。"""
        if self.rate <= 0:
            return
        remaining = float(max(nbytes, 0))
        while remaining > 0:
            with self._lock:
                now = time.monotonic()
                self._tokens = min(self.burst, self._tokens + (now - self._last) * self.rate)
                self._last = now
                take = min(remaining, self._tokens)
                self._tokens -= take
            if take > 0:
                remaining -= take
            else:
                wait = (1.0 - self._tokens) / self.rate if self._tokens < 1 else 0.0
                time.sleep(min(max(wait, 0.001), 0.25))

    def update_rate(self, rate: int) -> None:
        with self._lock:
            self.rate = max(0, int(rate or 0))
            self.burst = max(self.rate, 1)
            self._tokens = min(self._tokens, float(self.burst))
