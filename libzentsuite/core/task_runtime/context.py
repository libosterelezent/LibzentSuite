"""TaskContext and cooperative cancellation (sections 9 and 12).

Python cannot safely force-stop arbitrary running coroutine code at
any instruction — so cancellation is a CHECKPOINT, not a force-stop,
the same shape as the account-stop fencing: the runner sets the
token, the callable observes it. Task callables must cooperate
(section 12): call ``raise_if_requested()`` between await points,
``await wait()`` at blocking boundaries, and prefer the
cancellation-aware services the context will expose.

TaskContext is the execution-scoped view the callable receives (9):
one context per execution, never a shared mutable object reused
between concurrent executions. The approved services facade is
deliberately absent — the runner wires it at dispatch time (phase
D); the field arrives with the runner.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Protocol

from .definitions import require_id
from .execution import optional_nonempty

__all__ = [
    "CancellationToken",
    "TaskCancelledError",
    "TaskContext",
    "TaskEventSink",
    "TaskSendSink",
    "TaskServices",
]


class TaskCancelledError(Exception):
    """Raised at a cooperative cancellation checkpoint (section 12).

    The runner reads it as the callable HONORING a requested
    cancellation — the CANCELLED terminal state, not a failure.
    Retrying it requires ``cancellation_retryable=True`` (section 13),
    off by default: a cancellation is an operator decision, not a
    transient fault.
    """


class CancellationToken:
    """Cooperative cancellation for one execution (section 12).

    The runner calls :meth:`request` (the section 12 order:
    transition to CANCEL_REQUESTED, then signal); the callable
    observes it through :attr:`is_requested`, :meth:`wait`, or
    :meth:`raise_if_requested`. Requesting never interrupts code by
    itself — it only wakes waiters and arms the checkpoints. Single
    event loop: the runner, the callable, and every waiter share one
    loop (the suite's runtime model).
    """

    def __init__(self) -> None:
        # asyncio.Event binds no loop until wait() (3.10+): the runner
        # may construct the token before dispatch and the callable's
        # first await binds it.
        self._requested = asyncio.Event()

    @property
    def is_requested(self) -> bool:
        """True once cancellation has been requested."""
        return self._requested.is_set()

    def request(self) -> None:
        """Request cancellation; wake every current and future waiter.

        Idempotent — the section 12 flow may fan in from a user
        cancel, a plugin unload, and application shutdown, and a
        second request must not re-arm or restart anything.
        """
        self._requested.set()

    async def wait(self) -> None:
        """Return as soon as cancellation has been requested.

        The checkpoint for awaiting callables: parks the coroutine on
        the runner's signal instead of polling, yielding the loop
        while it waits.
        """
        await self._requested.wait()

    def raise_if_requested(self) -> None:
        """Raise :class:`TaskCancelledError` once cancellation was
        requested — the synchronous checkpoint between awaits."""
        if self._requested.is_set():
            raise TaskCancelledError("task execution cancellation was requested")

    def __repr__(self) -> str:
        return f"{type(self).__name__}(is_requested={self.is_requested!r})"


@dataclass(frozen=True, slots=True)
class TaskContext:
    """The execution-scoped context one callable receives (section 9).

    Built by the runner per execution: identity (execution, plugin,
    task, account), correlation, and the live cancellation token. The
    dataclass is frozen so identity never drifts mid-run; the TOKEN
    is mutable on purpose — it is the runner's live signal into the
    running callable, not a snapshot. Account identity is explicit
    (9.2): never silently inherited from a shared context, and None
    only for definitions that declared ``requires_account=False``.
    """

    execution_id: str
    plugin_id: str
    task_id: str
    cancellation: CancellationToken

    #: the validated account scope (9.2)
    account_id: str | None = None

    #: ties the execution to an external conversation or workflow
    correlation_id: str | None = None

    #: the workspace run this execution belongs to, when composed (10)
    workspace_execution_id: str | None = None

    #: the approved services facade (9): the callable's ONLY sanctioned
    #: I/O — the bus-backed event seam and the paced send pipeline for
    #: this execution's (account, plugin) scope. None when the runner
    #: wired no resolver (fail-closed, never a raw client)
    services: TaskServices | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "execution_id", require_id(self.execution_id, "execution_id"))
        object.__setattr__(self, "plugin_id", require_id(self.plugin_id, "plugin_id"))
        object.__setattr__(self, "task_id", require_id(self.task_id, "task_id"))
        if not isinstance(self.cancellation, CancellationToken):
            raise ValueError(
                "task context cancellation must be a CancellationToken,"
                f" got {type(self.cancellation).__name__}"
            )
        for field_name in ("account_id", "correlation_id", "workspace_execution_id"):
            object.__setattr__(
                self,
                field_name,
                optional_nonempty(getattr(self, field_name), f"task context {field_name}"),
            )


class TaskEventSink(Protocol):
    """The approved event seam for a running callable (16.2): publish
    a plugin-owned event. Subscriber failures are the bus's to
    isolate (17.8) — a raising subscriber never fails the execution
    that published."""

    async def publish(self, event: Any) -> Any: ...


class TaskSendSink(Protocol):
    """The approved send seam for a running callable: the SAME
    per-(account, plugin) paced pipeline the plugin's cog face rides
    — a callable never touches a raw client (the plugin contract)."""

    async def send_message(self, channel_id: int, text: str) -> Any: ...


@dataclass(frozen=True, slots=True)
class TaskServices:
    """The approved services facade (design contract 9, wired at
    dispatch): the callable's ONLY sanctioned I/O.

    ``events`` is the bus-backed publisher; ``sends`` is the paced
    pipeline resolved for the execution's (account, plugin) scope —
    None when the execution carries no account scope (a global-scope
    execution has no lane to ride: local-only, the canary's posture)
    or when the stack wired no resolver (fail-closed, never a raw
    client)."""

    events: TaskEventSink
    sends: TaskSendSink | None = None
