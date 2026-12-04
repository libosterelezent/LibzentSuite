"""Retry policy — explicit, never automatic (section 13).

The runner must not retry every exception (the section's first
rule): a policy names the failure classes worth another attempt and
how attempts are spaced; everything outside it fails terminal on
its first error. Cancellation is never retryable by default — it is
an operator decision, not a transient fault.

A RetryPolicy is a DECLARATION the phase-D runner consumes. Attempts
stay distinguishable from executions (13.1 — one execution, one or
more attempts), and idempotency rides the request's
``idempotency_key`` rather than being re-derived here.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

__all__ = [
    "RetryPolicy",
]


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """One task's retry declaration (section 13).

    ``max_attempts`` counts attempts, not retries: 1 means no
    retries, and 1 is the default — retrying is an explicit opt-in,
    which is the section's whole point. Timeouts and cancellations
    carry their own switches because they are not exceptions the
    callable raised: the runner classifies them separately.
    """

    #: exception TYPES whose failure is worth another attempt; empty
    #: by default — nothing is retryable unless declared
    retry_on: frozenset[type[Exception]] = frozenset()

    #: total attempts per execution, 1-indexed; 1 = no retries
    max_attempts: int = 1

    #: seconds to wait after the first failed attempt (geometric base)
    backoff_base_s: float = 1.0

    #: each later wait is the previous one times this
    backoff_multiplier: float = 2.0

    #: a TIMED_OUT attempt may be retried under this policy
    timeout_retryable: bool = False

    #: a SPONTANEOUSLY cancelled attempt (the callable raised
    #: TaskCancelledError without any operator request) may be
    #: retried under this policy — off by default. An OPERATOR-
    #: requested cancellation is final whatever this flag says: the
    #: runner treats a requested cancel as never retry fuel
    #: (review round 2, 2026-12-04)
    cancellation_retryable: bool = False

    #: the ceiling for any single backoff wait: a geometric sequence
    #: with a large multiplier must never sleep for days, and the
    #: exponent must never overflow the float range (review 2026-12-04)
    max_backoff_s: float = 300.0

    def __post_init__(self) -> None:
        # freeze a caller's plain set: a frozen policy holding a
        # mutable set would be mutable state in disguise
        object.__setattr__(self, "retry_on", frozenset(self.retry_on))
        for exc_type in self.retry_on:
            if not (isinstance(exc_type, type) and issubclass(exc_type, Exception)):
                raise ValueError(f"retry_on must contain exception types, got {exc_type!r}")
        if int(self.max_attempts) < 1:
            raise ValueError(f"max_attempts must be >= 1, got {self.max_attempts!r}")
        if not math.isfinite(self.backoff_base_s) or float(self.backoff_base_s) <= 0:
            raise ValueError(f"backoff_base_s must be finite and > 0, got {self.backoff_base_s!r}")
        if not math.isfinite(self.backoff_multiplier) or float(self.backoff_multiplier) < 1.0:
            raise ValueError(
                f"backoff_multiplier must be finite and >= 1.0, got {self.backoff_multiplier!r}"
            )
        if not math.isfinite(self.max_backoff_s) or float(self.max_backoff_s) <= 0:
            raise ValueError(f"max_backoff_s must be finite and > 0, got {self.max_backoff_s!r}")

    def delay_for_attempt(self, attempt: int) -> float:
        """The backoff delay in seconds after ``attempt`` fails.

        ``attempt`` is 1-indexed — attempt 1 is the first run: the
        wait before attempt 2 is ``backoff_base_s``, and every later
        wait multiplies the previous by ``backoff_multiplier``.
        """
        if int(attempt) < 1:
            raise ValueError(f"attempt must be >= 1, got {attempt!r}")
        # overflow-safe geometric growth: a huge exponent overflows
        # the float pow instead of raising past the caller — the cap
        # clamps it either way
        try:
            grown = float(self.backoff_base_s) * float(self.backoff_multiplier) ** (
                int(attempt) - 1
            )
        except OverflowError:
            grown = math.inf
        return min(grown, float(self.max_backoff_s))
