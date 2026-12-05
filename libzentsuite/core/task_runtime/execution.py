"""The execution contract (phase C of the Task Runner design).

Phase B made the definition the REUSABLE reference; the types here
are the per-run contract. One TaskRequest becomes one execution with
one lifecycle, and the lifecycle belongs exclusively to the runner
(section 11.2: plugins return results or raise, they never mark their
own executions).

Contract (docs/plans/task-runner-design-contract.md, sections 7, 11,
and 13):

* the states are a StrEnum so the wire vocabulary — "queued",
  "failed" — is the value itself: submission responses (7.3),
  lifecycle events (14), and persisted records (13.2) all carry the
  same strings, and a stored value compares equal to the member;
* LEGAL_TRANSITIONS is the runner's law, and terminal history is
  append-only (11.1 — a retry is a new attempt, never an edit of a
  completed execution's record);
* TaskRequest validates at construction because a malformed request
  is a programmer error that must fail fast; an admission refusal is
  a different thing — a domain outcome the runner records as
  REJECTED;
* a submission response describes ADMISSION, never the final output
  (7.4): the caller inspects, awaits, or cancels separately.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING

from .definitions import require_id

if TYPE_CHECKING:
    from typing import Any

__all__ = [
    "ERROR_BEARING_STATES",
    "LEGAL_TRANSITIONS",
    "SUBMISSION_STATES",
    "TERMINAL_STATES",
    "TaskExecutionState",
    "TaskOutcome",
    "TaskRequest",
    "TaskSubmission",
    "optional_nonempty",
]


class TaskExecutionState(StrEnum):
    """One execution's lifecycle state (section 11.1).

    Meanings follow the contract's table: SUBMITTED is the birth
    state — no state transitions back into it; REJECTED, CANCELLED,
    a stored value compares equal to the member (StrEnum).
    """

    SUBMITTED = "submitted"
    REJECTED = "rejected"
    QUEUED = "queued"
    RUNNING = "running"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    INTERRUPTED = "interrupted"

    @property
    def is_terminal(self) -> bool:
        """True when no transition may leave this state (11.1)."""
        return self in TERMINAL_STATES


#: terminal history is append-only (11.1): no transition leaves these
#: states — a retry is a new attempt on the execution's record, never
#: an edit of the completed one
TERMINAL_STATES: frozenset[TaskExecutionState] = frozenset(
    {
        TaskExecutionState.REJECTED,
        TaskExecutionState.CANCELLED,
        TaskExecutionState.SUCCEEDED,
        TaskExecutionState.FAILED,
        TaskExecutionState.TIMED_OUT,
        TaskExecutionState.INTERRUPTED,
    }
)

#: the states a submission response may honestly carry (7.3 and 7.4):
#: everything past admission is observed through inspection, awaiting,
#: or cancellation — never through the submit call's return value
SUBMISSION_STATES: frozenset[TaskExecutionState] = frozenset(
    {
        TaskExecutionState.SUBMITTED,
        TaskExecutionState.QUEUED,
        TaskExecutionState.REJECTED,
    }
)

#: the transition law the runner enforces (section 11): each state
#: maps to every state it may legally move to, and terminal states map
#: to the empty set. One deliberate extension beyond the section's
#: diagram, forced by cooperative cancellation (12): CANCEL_REQUESTED
#: may complete into the outcome the callable actually produced —
#: SUCCEEDED, FAILED, TIMED_OUT — or be INTERRUPTED by shutdown. A
#: requested cancellation is a checkpoint the callable observes, not
#: a force-stop, so work that fully ran cannot be recorded as
#: CANCELLED.
LEGAL_TRANSITIONS: Mapping[TaskExecutionState, frozenset[TaskExecutionState]] = MappingProxyType(
    {
        TaskExecutionState.SUBMITTED: frozenset(
            {TaskExecutionState.QUEUED, TaskExecutionState.REJECTED}
        ),
        TaskExecutionState.QUEUED: frozenset(
            {
                TaskExecutionState.RUNNING,
                TaskExecutionState.CANCELLED,
                TaskExecutionState.REJECTED,
            }
        ),
        TaskExecutionState.RUNNING: frozenset(
            {
                TaskExecutionState.SUCCEEDED,
                TaskExecutionState.FAILED,
                TaskExecutionState.TIMED_OUT,
                TaskExecutionState.CANCEL_REQUESTED,
                TaskExecutionState.INTERRUPTED,
            }
        ),
        TaskExecutionState.CANCEL_REQUESTED: frozenset(
            {
                TaskExecutionState.CANCELLED,
                TaskExecutionState.SUCCEEDED,
                TaskExecutionState.FAILED,
                TaskExecutionState.TIMED_OUT,
                TaskExecutionState.INTERRUPTED,
            }
        ),
        TaskExecutionState.REJECTED: frozenset(),
        TaskExecutionState.CANCELLED: frozenset(),
        TaskExecutionState.SUCCEEDED: frozenset(),
        TaskExecutionState.FAILED: frozenset(),
        TaskExecutionState.TIMED_OUT: frozenset(),
        TaskExecutionState.INTERRUPTED: frozenset(),
    }
)


def optional_nonempty(value: str | None, what: str) -> str | None:
    """Optional string fields: None, or a non-empty stripped value.

    Account, correlation, and idempotency keys are caller-chosen or
    foreign-owned strings — the task runtime owns the strict id
    discipline only for its own reference keys (plugin, task,
    execution). These get the lighter rule: an empty or
    whitespace-only string is a malformed None, never a usable key.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        raise ValueError(f"{what} must be None or a non-empty string, got {value!r}")
    return text


@dataclass(frozen=True, slots=True)
class TaskRequest:
    """One immutable submission request (section 7.2).

    Task identity is separate from execution parameters: the callable
    is resolved from the registry, never resupplied here. plugin_id
    and account_id are CLAIMS the runner validates against the
    calling context — a plugin must not be able to impersonate
    another plugin or target an unauthorized account by supplying
    arbitrary identifiers. The payload is stored as given and treated
    as read-only: the callable receives it, the runner never mutates
    it (10.5 — no shared mutable dictionaries between steps).
    """

    plugin_id: str
    task_id: str
    payload: Mapping[str, Any]

    #: the account scope the execution must run under; None is legal
    #: only for definitions declaring ``requires_account=False`` —
    #: the runner rejects a missing account otherwise (admission,
    #: not construction)
    account_id: str | None = None

    #: who asked for the run (plugin label, operator, workspace step)
    requested_by: str | None = None

    #: ties the execution to an external conversation or workflow
    correlation_id: str | None = None

    #: deduplication key for idempotent resubmission (section 13)
    idempotency_key: str | None = None

    #: a per-submission priority override for the dispatch queue:
    #: None rides the definition's declared priority. The wire path
    #: (the scheduler handover, stage 6) is the first consumer —
    #: outbound sends carry the caller's priority, not a fixed one.
    #: Plugins never set it: the facade does not expose it.
    priority: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "plugin_id", require_id(self.plugin_id, "plugin_id"))
        object.__setattr__(self, "task_id", require_id(self.task_id, "task_id"))
        for field_name in ("account_id", "requested_by", "correlation_id", "idempotency_key"):
            object.__setattr__(
                self,
                field_name,
                optional_nonempty(getattr(self, field_name), f"task request {field_name}"),
            )
        if not isinstance(self.payload, Mapping):
            raise ValueError(
                f"task request payload must be a Mapping, got {type(self.payload).__name__}"
            )


@dataclass(frozen=True, slots=True)
class TaskSubmission:
    """The submission response (section 7.3) — admission, never the
    final output.

    ``status`` is the execution's state when the submit call returns,
    restricted to :data:`SUBMISSION_STATES`: the return value cannot
    claim RUNNING or a terminal outcome — the caller inspects, awaits,
    or cancels separately (7.4). Rejection is representable and is
    never dressed up as a queued execution.
    """

    execution_id: str
    status: TaskExecutionState

    def __post_init__(self) -> None:
        object.__setattr__(self, "execution_id", require_id(self.execution_id, "execution_id"))
        if not isinstance(self.status, TaskExecutionState):
            raise ValueError(
                "task submission status must be a TaskExecutionState,"
                f" got {type(self.status).__name__}"
            )
        if self.status not in SUBMISSION_STATES:
            allowed = ", ".join(sorted(state.value for state in SUBMISSION_STATES))
            raise ValueError(
                f"task submission status must be one of {allowed} at submission"
                f" time, got {self.status.value!r}"
            )


#: the terminal states whose outcome may carry an error explanation
ERROR_BEARING_STATES: frozenset[TaskExecutionState] = frozenset(
    {TaskExecutionState.FAILED, TaskExecutionState.TIMED_OUT}
)

#: the terminal states the callable actually ran to reach — their
#: outcomes require at least one attempt (timeout is a per-attempt
#: budget, so TIMED_OUT implies an attempt started)
_ATTEMPTED_STATES: frozenset[TaskExecutionState] = frozenset(
    {
        TaskExecutionState.SUCCEEDED,
        TaskExecutionState.FAILED,
        TaskExecutionState.TIMED_OUT,
    }
)


@dataclass(frozen=True, slots=True)
class TaskOutcome:
    """The terminal result of one execution (sections 11 and 13.1).

    Constructed only when the execution is terminal; the runner
    publishes it once and never rewrites it (11.1). ``attempts``
    keeps execution identity and attempt identity distinguishable
    (13.1): one execution, one or more attempts when the retry
    contract allows it. REJECTED never ran (attempts must be 0);
    CANCELLED and INTERRUPTED may carry zero attempts (stopped while
    queued) or more (stopped mid-run).
    """

    execution_id: str
    state: TaskExecutionState

    #: the callable's return value — carried only by SUCCEEDED
    result: Any = None

    #: the failure explanation — carried only by FAILED or TIMED_OUT
    error: str = ""

    #: how many attempts ran; 1 when there were no retries
    attempts: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "execution_id", require_id(self.execution_id, "execution_id"))
        if not isinstance(self.state, TaskExecutionState):
            raise ValueError(
                f"task outcome state must be a TaskExecutionState, got {type(self.state).__name__}"
            )
        if not self.state.is_terminal:
            raise ValueError(f"task outcome state must be terminal, got {self.state.value!r}")
        if self.state is not TaskExecutionState.SUCCEEDED and self.result is not None:
            raise ValueError(
                f"task outcome result is carried only by SUCCEEDED (state {self.state.value!r})"
            )
        if self.state not in ERROR_BEARING_STATES and self.error:
            raise ValueError(
                "task outcome error is carried only by FAILED or TIMED_OUT"
                f" (state {self.state.value!r})"
            )
        if int(self.attempts) < 0:
            raise ValueError(f"task outcome attempts must be >= 0, got {self.attempts!r}")
        if self.state in _ATTEMPTED_STATES and int(self.attempts) < 1:
            raise ValueError(
                f"task outcome attempts must be >= 1 for {self.state.value!r}: the callable ran"
            )
        if self.state is TaskExecutionState.REJECTED and int(self.attempts) != 0:
            raise ValueError(f"task outcome attempts must be 0 for rejected, got {self.attempts!r}")
