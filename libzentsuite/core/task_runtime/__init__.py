"""The Task Runtime — the suite's central task execution subsystem.

One execution authority for every plugin task (the design contract:
docs/plans/task-runner-design-contract.md). Plugins DEFINE tasks and
REGISTER them; core owns submission, admission, dispatch, lifecycle,
cancellation, and outcomes. "Plugins define what executes; core
determines when and how."

The full phase map (this wave):
* B — the definition contract: TaskDefinition, TaskReference,
  TaskExecutionPolicy, TaskCallable (definitions.py)
* C — the execution contract: TaskExecutionState (the state machine),
  TaskRequest, TaskSubmission, TaskOutcome, CancellationToken,
  TaskContext, RetryPolicy (execution.py, context.py, retry.py)
* D — the runner core: TaskRunner, the one central execution authority
  (runner.py)
* E — the workspace step types: WorkspaceTaskStep, StepExpansion,
  StepFailurePolicy, the multi-account fan-out (steps.py)
* F — the events and persistence: the TaskExecution* event family
  (events.py) and the task_executions repository (migration v19,
  database/repositories/task_executions.py)

The wiring into the bootstrap, the Overseer registration (the eighth
component), and the services facade (ctx.services.tasks) are the next
wave — this package is the complete, tested, standalone subsystem.
"""

from .context import CancellationToken, TaskCancelledError, TaskContext
from .definitions import (
    CONCURRENCY_SCOPES,
    TaskCallable,
    TaskDefinition,
    TaskExecutionPolicy,
    TaskReference,
)
from .events import (
    TaskExecutionCancelled,
    TaskExecutionFailed,
    TaskExecutionInterrupted,
    TaskExecutionQueued,
    TaskExecutionStarted,
    TaskExecutionSubmitted,
    TaskExecutionSucceeded,
    TaskExecutionTimedOut,
    TaskScheduleBlocked,
    TaskScheduleCancelled,
    TaskScheduleCompleted,
    TaskScheduleCreated,
    TaskScheduleDue,
    TaskScheduleMisfire,
    TaskScheduleOccurrenceRejected,
    TaskScheduleOccurrenceSubmitted,
    TaskSchedulePaused,
    TaskScheduleResumed,
)
from .execution import (
    LEGAL_TRANSITIONS,
    SUBMISSION_STATES,
    TERMINAL_STATES,
    TaskExecutionState,
    TaskOutcome,
    TaskRequest,
    TaskSubmission,
)
from .health import TaskRunnerHealth
from .persistence import (
    ExecutionPersistenceCommand,
    TaskExecutionPersistence,
    TaskExecutionWriter,
)
from .plugin_api import PluginTaskService, RunnerTaskFacade
from .registry import TaskRegistry, TaskRegistryError, VersionMismatch
from .retry import RetryPolicy
from .runner import TaskRunner
from .schedules import (
    MisfirePolicy,
    Recurrence,
    RecurrenceMode,
    ScheduleFailurePolicy,
    ScheduleOperationResult,
    ScheduleRejectionPolicy,
    ScheduleSubmission,
    TaskSchedule,
    TaskScheduleState,
)
from .scheduling import TaskScheduler
from .steps import (
    StepExpansion,
    StepFailurePolicy,
    StepOutcome,
    StepOverall,
    StepSummary,
    WorkspaceTaskStep,
    aggregate_step_outcomes,
    expand_step,
)

__all__ = [
    "CONCURRENCY_SCOPES",
    "LEGAL_TRANSITIONS",
    "SUBMISSION_STATES",
    "TERMINAL_STATES",
    "CancellationToken",
    "ExecutionPersistenceCommand",
    "MisfirePolicy",
    "PluginTaskService",
    "Recurrence",
    "RecurrenceMode",
    "RetryPolicy",
    "RunnerTaskFacade",
    "ScheduleFailurePolicy",
    "ScheduleOperationResult",
    "ScheduleRejectionPolicy",
    "ScheduleSubmission",
    "StepExpansion",
    "StepFailurePolicy",
    "StepOutcome",
    "StepOverall",
    "StepSummary",
    "TaskCallable",
    "TaskCancelledError",
    "TaskContext",
    "TaskDefinition",
    "TaskExecutionCancelled",
    "TaskExecutionFailed",
    "TaskExecutionInterrupted",
    "TaskExecutionPersistence",
    "TaskExecutionPolicy",
    "TaskExecutionQueued",
    "TaskExecutionStarted",
    "TaskExecutionState",
    "TaskExecutionSubmitted",
    "TaskExecutionSucceeded",
    "TaskExecutionTimedOut",
    "TaskExecutionWriter",
    "TaskOutcome",
    "TaskReference",
    "TaskRegistry",
    "TaskRegistryError",
    "TaskRequest",
    "TaskRunner",
    "TaskRunnerHealth",
    "TaskSchedule",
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
    "TaskScheduleState",
    "TaskScheduler",
    "TaskSubmission",
    "VersionMismatch",
    "WorkspaceTaskStep",
    "aggregate_step_outcomes",
    "expand_step",
]
