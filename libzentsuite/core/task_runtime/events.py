"""Task Runtime lifecycle events — the TaskExecution* and
TaskSchedule* families.

The map's verdict #2 (TASK_RUNNER_MAP_2026-12-01.md): the existing
Task* event family belongs to the task scheduler (its dispatch
domain); the runner's events get the distinct TaskExecution* prefix.
Riding the existing EventBus — no new event system. The TaskSchedule*
family (addendum §15) is ADDED alongside it, never overloaded onto
execution events: a schedule's lifecycle and one execution's
lifecycle are different things, and the two streams stay
distinguishable.

Control-plane discipline (the contract §14): events carry identity
fields (execution_id, schedule_id, plugin/task/account ids,
correlation), the state transition, and outcome METADATA — never
payloads, credentials, or sensitive account data.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from libzentsuite.core.event_bus import Event

if TYPE_CHECKING:
    from datetime import datetime

__all__ = [
    "TaskExecutionCancelled",
    "TaskExecutionFailed",
    "TaskExecutionInterrupted",
    "TaskExecutionQueued",
    "TaskExecutionStarted",
    "TaskExecutionSubmitted",
    "TaskExecutionSucceeded",
    "TaskExecutionTimedOut",
    "TaskScheduleBlocked",
    "TaskScheduleCancelled",
    "TaskScheduleCompleted",
    "TaskScheduleCreated",
    "TaskScheduleDue",
    "TaskScheduleMisfire",
    "TaskScheduleOccurrenceRejected",
    "TaskScheduleOccurrenceSubmitted",
    "TaskSchedulePaused",
    "TaskScheduleResumed",
]


@dataclass
class TaskExecutionSubmitted(Event):
    """A task request was received and validation is starting."""

    execution_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    correlation_id: str = ""


@dataclass
class TaskExecutionQueued(Event):
    """A task request was accepted and is waiting for dispatch."""

    execution_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    correlation_id: str = ""


@dataclass
class TaskExecutionStarted(Event):
    """The runner dispatched the callable (it is now running)."""

    execution_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    correlation_id: str = ""


@dataclass
class TaskExecutionSucceeded(Event):
    """The callable completed successfully."""

    execution_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    correlation_id: str = ""
    duration_ms: float = 0.0


@dataclass
class TaskExecutionFailed(Event):
    """The callable raised an unhandled failure.

    ``error`` is the runner's stable diagnostic string — the
    exception's class and message, the same text the trail persists.
    It is diagnostic, deliberately unsanitized: payloads must never
    carry credentials in the first place (the request-validation and
    services boundaries own that invariant), so an exception echoing
    payload data is a payload-boundary violation to fix there, not a
    reason to gut operator diagnostics (review 2026-12-04, triaged
    as by-design with this boundary stated).
    """

    execution_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    correlation_id: str = ""
    error: str = ""


@dataclass
class TaskExecutionCancelled(Event):
    """The execution stopped through cancellation."""

    execution_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    correlation_id: str = ""


@dataclass
class TaskExecutionTimedOut(Event):
    """The execution exceeded its deadline."""

    execution_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    correlation_id: str = ""


@dataclass
class TaskExecutionInterrupted(Event):
    """The execution was interrupted by shutdown or process failure."""

    execution_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    correlation_id: str = ""


# ---------------------------------------------------------------- schedules
# The TaskSchedule* family (addendum §15): a schedule's lifecycle,
# published after the in-memory transition and after the persistence
# command is enqueued (publish_nowait — the dispatch worker never
# awaits subscribers), carrying identity and policy metadata — never
# the payload.
@dataclass
class TaskScheduleCreated(Event):
    """A recurring schedule was accepted (§4: admission)."""

    schedule_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    occurrence_number: int = 0
    correlation_id: str = ""


@dataclass
class TaskScheduleDue(Event):
    """The schedule's next occurrence time arrived."""

    schedule_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    occurrence_number: int = 0
    correlation_id: str = ""


@dataclass
class TaskScheduleOccurrenceSubmitted(Event):
    """One occurrence was submitted through the runner's normal path."""

    schedule_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    occurrence_number: int = 0
    correlation_id: str = ""


@dataclass
class TaskScheduleOccurrenceRejected(Event):
    """The runner refused the occurrence's admission (§6.1: a refused
    request, never a failed execution — no execution row exists).

    ``rejection_reason`` is the runner's diagnostic, the same text the
    schedule row's last_rejection_reason carries;
    ``consecutive_rejections`` counts the unbroken refusals (the
    counter resets on acceptance); ``next_retry_at`` is the backoff
    time the schedule re-dispatches at (None when the policy stops
    retrying).
    """

    schedule_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    occurrence_number: int = 0
    correlation_id: str = ""
    rejection_reason: str = ""
    consecutive_rejections: int = 0
    next_retry_at: datetime | None = None


@dataclass
class TaskScheduleMisfire(Event):
    """A due time passed while an occurrence was still active (§5.3:
    one occurrence at a time — the misfire policy arbitrates)."""

    schedule_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    occurrence_number: int = 0
    correlation_id: str = ""


@dataclass
class TaskSchedulePaused(Event):
    """The schedule stopped producing occurrences (an operator or a
    policy decision)."""

    schedule_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    occurrence_number: int = 0
    correlation_id: str = ""
    reason: str = ""


@dataclass
class TaskScheduleResumed(Event):
    """A paused schedule returned to ACTIVE (an explicit operation)."""

    schedule_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    occurrence_number: int = 0
    correlation_id: str = ""
    reason: str = ""


@dataclass
class TaskScheduleBlocked(Event):
    """The schedule awaits explicit resolution (§3.1: the pinned
    version no longer resolves; §6.1: rejections past the bound) —
    BLOCKED is not terminal."""

    schedule_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    occurrence_number: int = 0
    correlation_id: str = ""
    reason: str = ""


@dataclass
class TaskScheduleCancelled(Event):
    """No new occurrences (§6.3: a pending dispatch retry is
    cancelled; a running execution is not force-stopped)."""

    schedule_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    occurrence_number: int = 0
    correlation_id: str = ""
    reason: str = ""


@dataclass
class TaskScheduleCompleted(Event):
    """The schedule reached its end (terminal — no occurrence
    follows)."""

    schedule_id: str = ""
    plugin_id: str = ""
    task_id: str = ""
    account_id: str = ""
    occurrence_number: int = 0
    correlation_id: str = ""
