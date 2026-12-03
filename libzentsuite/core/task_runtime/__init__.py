"""The Task Runtime — the suite's central task execution subsystem.

One execution authority for every plugin task (the design contract:
docs/plans/task-runner-design-contract.md). Plugins DEFINE tasks and
REGISTER them; core owns submission, admission, dispatch, lifecycle,
cancellation, and outcomes. "Plugins define what executes; core
determines when and how."

Phase B (this package's start): the definition contract —
TaskDefinition, TaskReference, TaskExecutionPolicy, and the
core-owned TaskRegistry. The execution contract (requests, attempts,
states, TaskContext) and the runner core land in the later phases,
in dependency order, on this branch.
"""

from .definitions import (
    CONCURRENCY_SCOPES,
    TaskCallable,
    TaskDefinition,
    TaskExecutionPolicy,
    TaskReference,
)
from .registry import TaskRegistry, TaskRegistryError, VersionMismatch

__all__ = [
    "CONCURRENCY_SCOPES",
    "TaskCallable",
    "TaskDefinition",
    "TaskExecutionPolicy",
    "TaskReference",
    "TaskRegistry",
    "TaskRegistryError",
    "VersionMismatch",
]
