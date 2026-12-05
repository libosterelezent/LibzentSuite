"""PluginTaskService — the plugin-facing task surface (Stage 2).

The seam the plugin toolbox exposes as ``ctx.tasks`` (the integration
addendum, section 11: docs/plans/task-runner-integration-addendum.md).
A plugin passes only the task id, payload, and policies: its identity
resolves from the authenticated plugin context, the callable and
version from the registry (11.1). Every operation delegates to the
ONE :class:`TaskRunner` — there is no second execution authority
(addendum 1.2, rule 1), and no runner internal (queue, semaphores,
worker) is exposed (section 12's approved-services table).

The surface is deliberately gentler than the runner's own, and the
difference is contract, not convenience:

* ``wait`` returns None when its timeout expires instead of raising —
  a plugin budgeting a wait is choosing control flow, not handling an
  exceptional condition, and a raised TimeoutError invites a broad
  ``except`` that swallows real bugs (11.3: handlers submit; whoever
  genuinely needs the result waits).
* ``get`` returns None for an unknown id where the runner's
  ``get_status`` raises KeyError — asking about an execution the
  caller does not hold is a query whose answer is "nothing here",
  not a caller bug.
* rejection stays a response, never an exception (11.2): an unknown
  task id comes back as ``status=REJECTED`` on the shipped
  ``TaskSubmission`` shape, unchanged.

Any caller-supplied ``plugin_id`` is absent — the facade pins
ownership at construction, so submitting as another plugin is
unrepresentable (the registry would fail the resolution closed
anyway; the facade removes the attempt from the surface entirely).
``schedule`` (Stage 3, section 11) creates a recurring schedule for
a recurrence-capable task: the reference pins the CURRENT version at
creation (3.1) and the schedule id is caller-optional (the engine
mints one).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from .definitions import require_id
from .execution import TaskExecutionState, TaskOutcome, TaskSubmission, optional_nonempty

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Any

    from .retry import RetryPolicy
    from .runner import TaskRunner
    from .schedules import (
        Recurrence,
        ScheduleOperationResult,
        ScheduleSubmission,
        TaskSchedule,
        TaskScheduleState,
    )

__all__ = ["PluginTaskService", "RunnerTaskFacade"]


class PluginTaskService(Protocol):
    """The task surface an authenticated plugin context carries.

    The toolbox's ``ctx.tasks`` member (addendum 11.1). The call
    carries task id, payload, and policies only — ``plugin_id`` is
    not a parameter at all, because ownership resolves from the
    authenticated context the facade was built with. Implementations
    delegate to the one runner.
    """

    async def submit(
        self,
        task_id: str,
        *,
        payload: Mapping[str, Any],
        account_id: str | None = None,
        retry_policy: RetryPolicy | None = None,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
    ) -> TaskSubmission:
        """Submit one registered task by id; the answer is admission
        (7.4), never the output.

        The submission's ``status`` is QUEUED or REJECTED — a domain
        refusal (unknown task id, missing required account, stopping
        runner) rides the response (11.2), never an exception. A
        malformed payload raises TypeError: the split between
        programmer error and domain outcome stays the runner's to
        draw.
        """
        ...

    async def wait(self, execution_id: str, *, timeout: float | None = None) -> TaskOutcome | None:
        """Await the execution's terminal outcome; None when the
        timeout budget expires.

        Timeout is a quiet miss here, not a raise (the gentler
        plugin-facing contract). An unknown id still raises KeyError:
        awaiting an id the caller never received from :meth:`submit`
        is a caller bug, not a query — the opposite of :meth:`get`.
        """
        ...

    async def get(self, execution_id: str) -> TaskExecutionState | None:
        """The execution's current state; None when the id is unknown
        — a query, not an exception."""
        ...

    async def cancel(self, execution_id: str) -> bool:
        """Request cooperative cancellation; True when accepted,
        False when the execution is unknown or already terminal."""
        ...


class RunnerTaskFacade:
    """The :class:`PluginTaskService` implementation over the runner.

    The wiring builds one per authenticated plugin context and hands
    it to that cog's toolbox (addendum 11.1). Every submit carries the
    facade's ``plugin_id``; the account scope defaults to the facade's
    ``account_id`` when the call names none, and a call that names an
    account overrides it. Which facades may name which accounts is the
    wiring's authorization question, not this class's — the facade
    moves the scope, it never clears one: None on a call IS the
    unnamed case, so an account-scoped context cannot drop to the
    global scope by passing None.
    """

    def __init__(
        self, runner: TaskRunner, *, plugin_id: str, account_id: str | None = None
    ) -> None:
        """Pin the context every submission resolves from.

        Both fields are validated here, with the registry's own id
        discipline, so a wiring bug fails at construction instead of
        surfacing later as a quietly REJECTED submission (the registry
        resolves by ``(plugin_id, task_id)`` and fails closed).
        """
        self._runner = runner
        self._plugin_id = require_id(plugin_id, "plugin_id")
        self._account_id = optional_nonempty(account_id, "account_id")

    async def submit(
        self,
        task_id: str,
        *,
        payload: Mapping[str, Any],
        account_id: str | None = None,
        retry_policy: RetryPolicy | None = None,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
    ) -> TaskSubmission:
        """Delegate to the runner under the pinned context.

        The account resolves call-first: a named account overrides the
        facade's scope; None — named or defaulted — falls back to it.
        The payload passes through untouched, so the runner's boundary
        stays the single place that decides Mapping-or-None and raises
        TypeError for anything else: no second validation to drift
        out of sync with it.
        """
        return await self._runner.submit(
            self._plugin_id,
            task_id,
            account_id if account_id is not None else self._account_id,
            payload,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            retry_policy=retry_policy,
        )

    async def wait(self, execution_id: str, *, timeout: float | None = None) -> TaskOutcome | None:
        """Await the outcome under the protocol's gentler contract.

        The runner's TimeoutError becomes None — the caller budgeted
        the wait and the budget expired; that is control flow, not an
        error. Everything else propagates unchanged: KeyError for an
        unknown id (it came from this facade's own submission or the
        caller has a bug — the opposite of :meth:`get`'s query
        semantics), and ValueError for a non-positive timeout budget.
        """
        try:
            return await self._runner.wait(execution_id, timeout=timeout)
        except TimeoutError:
            return None

    async def get(self, execution_id: str) -> TaskExecutionState | None:
        """The execution's state, or None when the runner never issued
        the id.

        The distinction from :meth:`wait` is the caller's claim:
        awaiting an id asserts it came from your own submission (a
        miss is a bug and raises), while inspecting one is a query —
        "no such execution" is a value the caller can branch on. The
        runner's KeyError is translated exactly here and nowhere else.
        """
        try:
            return self._runner.get_status(execution_id)
        except KeyError:
            return None

    async def cancel(self, execution_id: str) -> bool:
        """Delegate cancellation; the runner owns the semantics (12).

        True means the request was accepted — QUEUED work lands
        CANCELLED immediately, RUNNING work moves to CANCEL_REQUESTED
        and the token fires. False means there was nothing left to
        cancel: unknown, or already terminal.
        """
        return self._runner.cancel(execution_id)
        return self._runner.cancel(execution_id)

    async def schedule(
        self,
        task_id: str,
        *,
        payload: Mapping[str, Any],
        recurrence: Recurrence,
        retry_policy: RetryPolicy | None = None,
        schedule_id: str | None = None,
    ) -> ScheduleSubmission:
        """Create one recurring schedule (section 4's Protocol shape).

        The account is pinned to this facade's scope; the plugin
        identity is pinned, never supplied. The reference pins the
        CURRENT definition version at creation (3.1) — a later
        replacement never silently changes a live schedule. The await
        IS the durable create (4 + 10.3): the row commits before the
        acceptance; a schedule that cannot be persisted is a refusal
        riding the response, never a silent in-memory-only schedule.
        """
        return await self._runner.schedule(
            self._plugin_id,
            task_id,
            payload=payload,
            recurrence=recurrence,
            account_id=self._account_id,
            retry_policy=retry_policy,
            schedule_id=schedule_id,
        )

    async def cancel_schedule(
        self, schedule_id: str, *, cancel_running: bool = False
    ) -> ScheduleOperationResult:
        """Cancel one schedule (section 6.3): no new occurrences; a
        running execution is left to finish unless ``cancel_running``
        routes the cooperative cancellation. Idempotent — an
        already-terminal schedule returns its state as accepted."""
        return self._runner.cancel_schedule(schedule_id, cancel_running=cancel_running)

    async def pause_schedule(self, schedule_id: str) -> ScheduleOperationResult:
        """Pause one schedule — the timer stops dispatching it."""
        return self._runner.pause_schedule(schedule_id)

    async def resume_schedule(self, schedule_id: str) -> ScheduleOperationResult:
        """Resume a paused or blocked schedule (the operator action,
        6.3 — the rejection counter resets)."""
        return self._runner.resume_schedule(schedule_id)

    async def get_schedule(self, schedule_id: str) -> TaskSchedule | None:
        """One schedule's frozen snapshot, or None (section 4)."""
        return self._runner.get_schedule(schedule_id)

    async def list_schedules(
        self,
        *,
        plugin_id: str | None = None,
        account_id: str | None = None,
        state: TaskScheduleState | None = None,
        limit: int = 100,
    ) -> tuple[TaskSchedule, ...]:
        """The plugin's schedules' snapshots, filtered and bounded
        (section 4) — the facade pins the plugin identity, so a
        foreign ``plugin_id`` filter returns nothing rather than
        leaking another plugin's schedules."""
        return self._runner.list_schedules(
            plugin_id=self._plugin_id if plugin_id is None else plugin_id,
            account_id=account_id,
            state=state,
            limit=limit,
        )
