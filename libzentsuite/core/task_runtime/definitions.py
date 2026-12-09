"""The Task Definition contract (phase B of the Task Runner design).

A task definition is a REUSABLE reference to plugin-owned behavior:
registered once at plugin load, referenced many times by submissions,
workspace steps, and persisted records. It is never an execution —
requests, attempts, and states are the phase-C contract.

Contract (docs/plans/task-runner-design-contract.md, sections 4 and 8):

* identity is ``(plugin_id, task_id)`` — ids are stable reference
  keys, names are display-only (the architecture's identifier
  principle); the globally resolvable form never relies on names;
* the callable is plugin-owned and resolved from the registry, never
  resupplied on submission, never persisted;
* the execution policy DECLARES constraints — the runner (phase D)
  owns their enforcement;
* ``workspace_compatible`` is a composition fact, not an
  authorization: workspace validation stays separate (section 4.2);
* ``resumable`` is off unless the plugin implements a real recovery
  contract — a plain callable cannot resume mid-instruction.

Deliberately absent (the contract's own "no metadata without a
consumer" rule): retry policy — it belongs to the execution contract
(phase C), not the definition; queue_policy — FIFO is the runner's
default, not a per-definition fact; global and workspace-execution
concurrency scopes — those are runner settings, not declarations.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "CONCURRENCY_SCOPES",
    "TaskCallable",
    "TaskReference",
    "require_id",
]
#: (section 6). The precise parameterization lands with TaskContext
#: (phase C); until then the registry stores the callable opaque and
#: only the runner will invoke it.
type TaskCallable = Callable[..., Awaitable[Any]]


def require_id(value: str, what: str) -> str:
    """Ids are reference keys: non-empty, stripped, whitespace-free."""
    text = str(value).strip()
    if not text or any(ch.isspace() for ch in text):
        raise ValueError(f"task {what} must be a non-empty id without whitespace, got {value!r}")
    return text


#: the scopes a definition may bound its own concurrency in (section
#: 8.1). Global and workspace-execution limits are runner-owned
#: settings, not per-definition declarations. ``wire`` is the
#: outbound send lane: one bucket PER ACCOUNT, deliberately distinct
#: from ``account`` (a task holding its account bucket must never
#: block the wire lane — its own sends queue BEHIND running wire
#: work, never deadlock against it); the scheduler handover (stage 6)
#: is its first consumer.
CONCURRENCY_SCOPES = frozenset({"plugin", "account", "plugin_account", "definition", "wire"})


@dataclass(frozen=True, slots=True)
class TaskExecutionPolicy:
    """Declared execution constraints (section 8).

    The definition ASKS, the runner owns the enforcement (the
    phase-D admission engine). Fields without an enforcement consumer
    yet document the contract the runner will honor.
    """

    #: scheduling hint, not a bypass: higher priority dispatches
    #: first among equally-admissible work; equal priority is FIFO
    priority: int = 0

    #: concurrent executions allowed within ``concurrency_scope``.
    #: None: no definition-level bound — the runner, plugin, and
    #: account scopes still apply.
    max_concurrency: int | None = None

    #: which scope ``max_concurrency`` bounds
    concurrency_scope: str = "definition"

    #: wall-clock budget per attempt, in seconds (None: no deadline)
    timeout: float | None = None

    #: the execution must carry an account scope (section 9.2: every
    #: account-specific execution gets its own validated context)
    requires_account: bool = True

    #: skip the runner-owned bounds (global, per-plugin, per-account)
    #: entirely — the policy scope's own ``max_concurrency`` remains.
    #: Reserved for the framework's wire lane (the stage-6 handover):
    #: wire executions are the CONTINUATION of work already admitted
    #: and paced by the outbound pipeline (the limiter is the send
    #: authority — the pacing invariant), so counting them against the
    #: runner's caps would both throttle the outbound envelope the
    #: lane model never had and deadlock a plugin task holding a
    #: global slot while awaiting the send ack that needs one. Plugin
    #: definitions leave it False: the runner's caps are exactly what
    #: bounds plugin-declared work.
    exempt_from_runner_bounds: bool = False

    def __post_init__(self) -> None:
        if self.max_concurrency is not None and int(self.max_concurrency) < 1:
            raise ValueError(f"max_concurrency must be >= 1 or None, got {self.max_concurrency!r}")
        if self.concurrency_scope not in CONCURRENCY_SCOPES:
            raise ValueError(
                f"concurrency_scope must be one of {sorted(CONCURRENCY_SCOPES)},"
                f" got {self.concurrency_scope!r}"
            )
        if self.timeout is not None and float(self.timeout) <= 0:
            raise ValueError(f"timeout must be > 0 seconds or None, got {self.timeout!r}")
        if not isinstance(self.exempt_from_runner_bounds, bool):
            raise ValueError(
                f"exempt_from_runner_bounds must be a bool, got {self.exempt_from_runner_bounds!r}"
            )
        if self.exempt_from_runner_bounds and self.max_concurrency is None:
            raise ValueError(
                "exempt_from_runner_bounds requires a declared max_concurrency:"
                " exemption moves the bound to the policy scope - it never"
                " removes bounds entirely (a boundless exemption would bypass"
                " every runner-owned limit)"
            )


@dataclass(frozen=True, slots=True)
class TaskDefinition:
    """One registered, reusable plugin task (section 4).

    Registered once at plugin load and referenced by
    ``(plugin_id, task_id)`` forever after. The registry treats it as
    immutable: a changed callable or contract is a NEW VERSION — a
    controlled replacement through the registry — never an in-place
    mutation underneath an active execution (section 5.4).
    """

    id: str
    name: str
    callable: TaskCallable
    plugin_id: str

    #: definition contract version — bump when the input/output
    #: contract or behavior changes; stored references carry it
    version: int = 1

    #: display metadata for interfaces and diagnostics
    description: str | None = None

    #: accepted input / expected output contracts, validated at the
    #: submission boundary when set (the phase-C contract binds their
    #: shape; plain types or schema objects)
    input_schema: Any = None
    output_schema: Any = None

    execution_policy: TaskExecutionPolicy = field(default_factory=TaskExecutionPolicy)

    #: usable as a workspace workflow step — a composition fact, NOT
    #: an authorization (section 4.2)
    workspace_compatible: bool = True

    #: the plugin implements a real recovery contract (section 4.2);
    #: a plain callable cannot resume mid-instruction
    resumable: bool = False

    #: a persistent schedule may reference this definition (addendum
    #: 2.2: recurrence is a CAPABILITY, like workspace_compatible —
    #: scheduling a one-shot task indefinitely is a plugin-author
    #: decision, off by default)
    recurrence_allowed: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", require_id(self.id, "id"))
        object.__setattr__(self, "plugin_id", require_id(self.plugin_id, "plugin_id"))
        if not str(self.name).strip():
            raise ValueError(f"task name must be a non-empty display string, got {self.name!r}")
        if int(self.version) < 1:
            raise ValueError(f"version must be >= 1, got {self.version!r}")
        if not callable(self.callable):
            raise ValueError("task callable must be callable")

    @property
    def reference(self) -> TaskReference:
        """The persistable identity — what execution records, history,
        and workspace steps store (never the callable itself)."""
        return TaskReference(plugin_id=self.plugin_id, task_id=self.id, version=self.version)


@dataclass(frozen=True, slots=True)
class TaskReference:
    """The persistable task identity (section 5.3).

    Carries no callable and is not an authorization token (section
    16): resolution goes through the registry, permissions through
    the runner's validation.
    """

    plugin_id: str
    task_id: str
    version: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "plugin_id", require_id(self.plugin_id, "plugin_id"))
        object.__setattr__(self, "task_id", require_id(self.task_id, "id"))
        if int(self.version) < 1:
            raise ValueError(f"version must be >= 1, got {self.version!r}")

    @property
    def key(self) -> tuple[str, str]:
        """The registry key: the globally resolvable identity."""
        return (self.plugin_id, self.task_id)
