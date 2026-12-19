"""A circuit breaker for calls to another service (V5, ADR 0017).

When the rail gateway is down, every call would wait for a timeout before
failing, tying up workers and hammering a service that is trying to recover.
The breaker counts consecutive failures and, past a threshold, "opens": calls
fail at once, without touching the network. After a cool-down it lets ONE
trial call through ("half-open"). Success closes it; failure opens it again.

    closed --N failures in a row--> open --reset_after_s--> half-open
       ^                                                       |
       +----------------- trial call succeeds -----------------+
                         (trial fails: back to open)

State lives in this process. Each worker process has its own breaker, which
is enough here: each one protects itself and the gateway.
"""

from __future__ import annotations

import threading
import time
from typing import Callable

CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"


class CircuitOpen(Exception):
    """The breaker is open: the call was not attempted."""


class CircuitBreaker:
    def __init__(self, name: str, failure_threshold: int = 5, reset_after_s: float = 10.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.reset_after_s = reset_after_s
        self._clock = clock
        self._lock = threading.Lock()
        self._state = CLOSED
        self._failures = 0
        self._opened_at = 0.0
        self._trial_in_flight = False

    @property
    def state(self) -> str:
        with self._lock:
            return self._current_state()

    def before_call(self) -> None:
        """Raise CircuitOpen unless a call may go ahead now."""
        with self._lock:
            state = self._current_state()
            if state == OPEN or (state == HALF_OPEN and self._trial_in_flight):
                raise CircuitOpen(f"circuit '{self.name}' is open; not calling")
            if state == HALF_OPEN:
                self._trial_in_flight = True  # exactly one trial at a time

    def record_success(self) -> None:
        with self._lock:
            self._state, self._failures, self._trial_in_flight = CLOSED, 0, False

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._current_state() == HALF_OPEN or self._failures >= self.failure_threshold:
                self._state, self._opened_at = OPEN, self._clock()
            self._trial_in_flight = False

    def _current_state(self) -> str:
        if self._state == OPEN and self._clock() - self._opened_at >= self.reset_after_s:
            self._state = HALF_OPEN
        return self._state
