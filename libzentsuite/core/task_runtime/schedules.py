"""The schedule contract — recurrence declarations and the schedule
record (addendum sections 3 and 4,
docs/plans/task-runner-integration-addendum.md).

The Task Runtime's second identity (§1.1): a TaskDefinition is the
reusable operation, a TaskExecution is one invocation, and a
TaskSchedule is a RECURRING INSTRUCTION to create executions. The
types here declare WHAT recurs and HOW the runtime responds when a
dispatch is refused or an occurrence fails; the timing engine that
drives them is core/task_runtime/scheduling.py — these value objects
carry no behavior of their own.

Validation is fail-fast at construction (the TaskRequest precedent):
a malformed recurrence is a programmer error; a domain refusal —
definition missing, recurrence not permitted, the runner stopping —
is a different thing, a ScheduleSubmission the runner returns (§4).
The persisted projection (migration v21) stores UTC ISO-8601
strings; monotonic time never persists (§3.2).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

# Runtime imports by contract: these are the FIELD TYPES of the
# exported records, kept resolvable at runtime — row reconstruction
# and later-stage validation read them off this module, so they are
# not TYPE_CHECKING-only (TC001 suppressed for exactly that reason).
from .definitions import TaskReference  # noqa: TC001
from .execution import TaskExecutionState  # noqa: TC001
from .retry import RetryPolicy  # noqa: TC001

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Any

__all__ = [
    "MisfirePolicy",
    "Recurrence",
    "RecurrenceMode",
    "ScheduleFailurePolicy",
    "ScheduleOperationResult",
    "ScheduleRejectionPolicy",
    "ScheduleSubmission",
    "TaskSchedule",
    "TaskScheduleState",
]


class RecurrenceMode(StrEnum):
    """Which moment the next occurrence time is computed from (§5)."""

    #: next_run_at = the previous terminal outcome + every_s — the
    #: default; execution duration contributes to the period, so one
    #: schedule never overlaps itself
    FIXED_DELAY = "fixed_delay"

    #: next_run_at = the previous scheduled time + every_s — a stable
    #: wall-clock cadence; overlap is disabled by default and the
    #: misfire policy arbitrates a due time that passes while an
    #: occurrence still runs
    FIXED_RATE = "fixed_rate"


class MisfirePolicy(StrEnum):
    """What happens to occurrences missed while nothing could dispatch
    (§5.3 — after downtime or an overdue occurrence)."""

    #: discard the missed occurrences and compute the next future time
    SKIP = "skip"

    #: at most one occurrence representing the missed intervals, then
    #: resume cadence — the default; a 60-second schedule offline for
    #: ten minutes produces one catch-up run, not ten
    COALESCE = "coalesce"


class ScheduleRejectionPolicy(StrEnum):
    """The schedule's response when the runner refuses an occurrence's
    admission (§6.1 — a refused request, never a failed execution)."""

    #: keep the schedule ACTIVE and retry with bounded backoff — the
    #: default; an active schedule is never silently discarded
    RETRY = "retry"

    #: pause the schedule; an explicit operation resumes it
    PAUSE = "pause"

    #: cancel the schedule
    STOP = "stop"


class ScheduleFailurePolicy(StrEnum):
    """The schedule's response after an occurrence's terminal failure
    (§6.2 — after the execution's own RetryPolicy was exhausted)."""

    #: schedule the next occurrence anyway — the default; intermittent
    #: failure is normal for recurring work
    CONTINUE = "continue"

    #: pause the schedule — for operations whose repeated failure has
    #: harmful side effects
    PAUSE = "pause"

    #: cancel the schedule
    STOP = "stop"


class TaskScheduleState(StrEnum):
    """One schedule's lifecycle state (§3.3).

    Terminal means no operation may leave the state: CANCELLED and
    COMPLETED are terminal. BLOCKED deliberately is NOT — it awaits an
    explicit resolution (the pinned version resolving again, an
    operator resume), never a silent transition back to ACTIVE.
    """

    ACTIVE = "active"
    PAUSED = "paused"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    BLOCKED = "blocked"

    @property
    def is_terminal(self) -> bool:
        """True when no operation may leave this state (§3.3)."""
        return self in (TaskScheduleState.CANCELLED, TaskScheduleState.COMPLETED)


def _require_aware(value: object, name: str) -> None:
    """Recurrence datetimes are timezone-aware or absent (§3.2).

    UTC is the persisted form; a naive value is ambiguous about which
    clock it read, and a non-datetime is a malformed field — both are
    programmer errors that fail fast here rather than at dispatch.
    """
    if value is None:
        return
    if not isinstance(value, datetime):
        raise ValueError(f"recurrence {name} must be a datetime, got {type(value).__name__}")
    if value.tzinfo is None:
        raise ValueError(f"recurrence {name} must be timezone-aware, got {value!r}")


@dataclass(frozen=True, slots=True)
class Recurrence:
    """One schedule's recurrence declaration (§3.2).

    A DECLARATION the timing engine consumes: how often, from when to
    when, and which policies govern misfires, refused dispatches, and
    failed occurrences. The two backoff settings bound the schedule's
    RESPONSE to trouble — dispatch-level backoff is independent of
    task retry backoff (§7).
    """

    #: seconds between occurrences; finite and > 0
    every_s: float

    #: which moment the next occurrence time is computed from (§5)
    mode: RecurrenceMode = RecurrenceMode.FIXED_DELAY

    #: the first occurrence's earliest time (None: at acceptance);
    #: timezone-aware — UTC once persisted
    starts_at: datetime | None = None

    #: no occurrence is scheduled past this time (None: open-ended);
    #: timezone-aware
    ends_at: datetime | None = None

    #: what happens to occurrences missed while nothing could dispatch
    misfire_policy: MisfirePolicy = MisfirePolicy.COALESCE

    #: the response when the runner refuses an occurrence (§6.1)
    rejection_policy: ScheduleRejectionPolicy = ScheduleRejectionPolicy.RETRY

    #: the response after a terminal failure (§6.2)
    failure_policy: ScheduleFailurePolicy = ScheduleFailurePolicy.CONTINUE

    #: the ceiling for dispatch backoff after refusals (§6.1: the
    #: backoff grows exponentially toward this, with jitter)
    max_dispatch_backoff_s: float = 300.0

    #: unbroken refusals beyond this count BLOCK the schedule (§6.1)
    max_consecutive_rejections: int = 5

    def __post_init__(self) -> None:
        # §3.2's fail-fast validation: a malformed recurrence is a
        # programmer error (the TaskRequest precedent), never a silent
        # schedule firing at a nonsense cadence
        if not math.isfinite(self.every_s) or float(self.every_s) <= 0:
            raise ValueError(f"every_s must be finite and > 0, got {self.every_s!r}")
        if (
            not math.isfinite(self.max_dispatch_backoff_s)
            or float(self.max_dispatch_backoff_s) <= 0
        ):
            raise ValueError(
                f"max_dispatch_backoff_s must be finite and > 0, got"
                f" {self.max_dispatch_backoff_s!r}"
            )
        if int(self.max_consecutive_rejections) < 1:
            raise ValueError(
                f"max_consecutive_rejections must be >= 1, got {self.max_consecutive_rejections!r}"
            )
        _require_aware(self.starts_at, "starts_at")
        _require_aware(self.ends_at, "ends_at")
        if (
            self.starts_at is not None
            and self.ends_at is not None
            and self.ends_at <= self.starts_at
        ):
            raise ValueError(
                f"recurrence ends_at must be after starts_at, got"
                f" {self.ends_at!r} at or before {self.starts_at!r}"
            )


@dataclass(frozen=True, slots=True)
class TaskSchedule:
    """One recurring instruction — the domain record (§3.3).

    The definition is PINNED to the version the schedule was created
    against (§3.1): a replaced definition never silently redirects a
    live schedule — a version that no longer resolves BLOCKS it, and
    migrating to a new version is an explicit operator action. The
    persisted v21 row additionally carries runtime bookkeeping the
    scheduler owns (revision, last-scheduled and last-dispatched
    timestamps, the last rejection reason and schedule error).
    """

    schedule_id: str

    #: the pinned task reference — never the callable (§3.1)
    definition: TaskReference

    #: the definition's owning plugin; creation never transfers
    #: ownership (§3.4)
    plugin_id: str

    #: the account scope occurrences run under (None: account-less)
    account_id: str | None

    #: the occurrence input — the TaskRequest payload rules (§3.3)
    payload: Mapping[str, Any]

    recurrence: Recurrence

    #: applied to every occurrence (§7); None: no retries
    retry_policy: RetryPolicy | None

    state: TaskScheduleState

    #: UTC (§3.2); the persisted form is an ISO-8601 string
    created_at: datetime

    #: the next occurrence time (None: no next run — the schedule is
    #: done or has no due time)
    next_run_at: datetime | None

    #: how many occurrences have been dispatched
    occurrence_count: int

    #: the unbroken refusal count (§6.1 — resets on acceptance)
    consecutive_rejections: int

    #: the last dispatched occurrence's execution (None until one ran)
    last_execution_id: str | None

    #: that execution's terminal state (None until one completed)
    last_outcome_state: TaskExecutionState | None


@dataclass(frozen=True, slots=True)
class ScheduleSubmission:
    """The schedule-creation response (§4) — admission, never a
    promise of the first run.

    The TaskSubmission pattern: a policy refusal is a RESPONSE (the
    rejected request and its reason), never an exception; unexpected
    infrastructure failures may still raise typed exceptions. When
    accepted, ``state`` and ``next_run_at`` describe the schedule's
    starting posture (ACTIVE and the first occurrence's time).
    """

    accepted: bool
    schedule_id: str | None
    state: TaskScheduleState | None
    next_run_at: datetime | None

    #: the refusal's explanation; None on acceptance
    rejection_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ScheduleOperationResult:
    """The cancel/pause/resume response (§4).

    The operations are idempotent: operating on an already-terminal
    schedule returns the existing state as accepted. ``reason`` says
    why an operation was refused (unknown id, impossible transition)
    or what prompted it.
    """

    accepted: bool
    schedule_id: str
    state: TaskScheduleState | None
    reason: str | None = None
