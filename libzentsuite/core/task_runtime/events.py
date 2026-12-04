"""Task Runtime lifecycle events — the TaskExecution* family.

The map's verdict #2 (TASK_RUNNER_MAP_2026-12-01.md): the existing
Task* event family belongs to the task scheduler (its dispatch
domain); the runner's events get the distinct TaskExecution* prefix.
Riding the existing EventBus — no new event system.

Control-plane discipline (the contract §14): events carry identity
fields (execution_id, plugin/task/account ids, correlation), the state
transition, and outcome METADATA — never payloads, credentials, or
sensitive account data.
"""

from __future__ import annotations

from dataclasses import dataclass

from libzentsuite.core.event_bus import Event

__all__ = [
    "TaskExecutionCancelled",
    "TaskExecutionFailed",
    "TaskExecutionInterrupted",
    "TaskExecutionQueued",
    "TaskExecutionStarted",
    "TaskExecutionSubmitted",
    "TaskExecutionSucceeded",
    "TaskExecutionTimedOut",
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
