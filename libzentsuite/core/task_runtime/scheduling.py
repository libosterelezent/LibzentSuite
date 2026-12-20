"""The recurrence engine the runner owns (addendum sections 3-8).

One timer task sleeps to the earliest due occurrence and submits it
through the runner's normal path — the scheduler is a TIMING
authority, never a second execution authority (section 4: it feeds
the existing Task Runner). The schedule decides WHEN an execution
should be requested; the runner decides whether and how it executes
(the contract's central rule).

Policies live here because they are scheduling decisions, not
execution decisions: a rejected occurrence is the runner refusing
admission (section 6's distinction — the schedule's rejection policy
responds with bounded backoff and BLOCKED escalation); a failed
execution is the callable's outcome (the failure policy responds
with CONTINUE/PAUSE/STOP). One occurrence at a time per schedule by
construction — a schedule with an active occurrence holds no heap
entry; the outcome tail computes the next slot, applying the misfire
policy when a callable overruns its fixed-rate slot (section 5.3).

The domain TaskSchedule is a frozen snapshot (section 3.3): the
scheduler's mutable bookkeeping lives on the private _LiveSchedule,
and the public surface builds the snapshot on demand — the domain
type never mutates underneath a caller.

The persistence is event-driven through the repository: every state
change lands as a revision-guarded write (section 9 — optimistic
concurrency: a stale revision refuses rather than clobbering). With
no repository the scheduler runs in memory — deterministic tests
and the unwired stacks stay light.
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import itertools
import logging
import time as _time
from dataclasses import dataclass
from datetime import UTC
from typing import TYPE_CHECKING, Any, Protocol

from .._asyncutil import outer_cancel_pending
from .definitions import TaskReference
from .events import (
    TaskScheduleBlocked,
    TaskScheduleCancelled,
    TaskScheduleCompleted,
    TaskScheduleCreated,
    TaskScheduleDue,
    TaskScheduleOccurrenceRejected,
    TaskScheduleOccurrenceSubmitted,
    TaskSchedulePaused,
    TaskScheduleResumed,
)
from .execution import TaskExecutionState
from .registry import TaskRegistry, TaskRegistryError, VersionMismatch
from .retry import RetryPolicy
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

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from .runner import TaskRunner

__all__ = ["TaskScheduler"]

LOG = logging.getLogger("libzent.tasks")

#: the rejection backoff base (section 6.3): 2 ** count seconds,
#: capped at the recurrence's max_dispatch_backoff_s
_BACKOFF_BASE_S = 1.0


class _ScheduleRepository(Protocol):
    """The persistence seam the scheduler consumes (the task_schedules
    repository — structural typing, the _EventPublisher precedent)."""

    async def create(self, entry: dict[str, Any]) -> None: ...

    async def get(self, schedule_id: str) -> dict[str, Any] | None: ...

    async def list_schedules(
        self,
        *,
        state: str | None = None,
        plugin_id: str | None = None,
        account_id: str | None = None,
        due_before: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]: ...

    async def transition_state(
        self, schedule_id: str, state: str, *, reason: str = "", revision: int
    ) -> None: ...

    async def record_dispatch(
        self,
        schedule_id: str,
        *,
        next_run_at: str,
        occurrence_count: int,
        last_scheduled_at: str,
        revision: int,
    ) -> None: ...

    async def record_outcome(
        self,
        schedule_id: str,
        *,
        last_execution_id: str,
        last_outcome_state: str,
        last_dispatched_at: str,
        next_run_at: str | None,
        consecutive_rejections: int = 0,
        last_rejection_reason: str = "",
        last_error: str = "",
        revision: int,
    ) -> None: ...


#: the revision a schedule row is born with — the table default, and
#: ``_LiveSchedule.revision``'s start. While a row still carries it, no
#: engine write has ever landed on that row.
_BIRTH_REVISION = 1


@dataclass
class _LiveSchedule:
    """The scheduler's private record of one schedule — every mutable
    field the timer drives. The public surface snapshots this into
    the frozen TaskSchedule on demand (the domain type never
    mutates)."""

    schedule_id: str
    reference: TaskReference
    plugin_id: str
    account_id: str | None
    payload: dict[str, Any]
    recurrence: Recurrence
    retry_policy: RetryPolicy | None
    state: TaskScheduleState
    created_at: float
    next_run: float
    occurrence_count: int = 0
    consecutive_rejections: int = 0
    last_execution_id: str | None = None
    last_outcome_state: TaskExecutionState | None = None
    #: the ACTIVE occurrence's execution id (None = idle) — section
    #: 5.3's one-active rule rides this
    execution_id: str | None = None
    #: the optimistic-concurrency revision (every persisted write
    #: carries it; a mismatch means another writer moved first)
    revision: int = _BIRTH_REVISION

    def snapshot(self) -> TaskSchedule:
        """The frozen domain view of this schedule's current state."""
        return TaskSchedule(
            schedule_id=self.schedule_id,
            definition=self.reference,
            plugin_id=self.plugin_id,
            account_id=self.account_id,
            payload=dict(self.payload),
            recurrence=self.recurrence,
            retry_policy=self.retry_policy,
            state=self.state,
            created_at=_dt_from_ts(self.created_at),
            next_run_at=_dt_from_ts(self.next_run),
            occurrence_count=self.occurrence_count,
            consecutive_rejections=self.consecutive_rejections,
            last_execution_id=self.last_execution_id,
            last_outcome_state=self.last_outcome_state,
        )


class TaskScheduler:
    """The recurrence engine (sections 3-8), owned by the TaskRunner.

    The public surface mirrors the addendum's section 4 API;
    ``runner.schedule(...)`` delegates here. ``clock`` injects the
    wall clock (tests inject a fixed one; the default is time.time).
    """

    def __init__(
        self,
        runner: TaskRunner,
        registry: TaskRegistry,
        *,
        repository: _ScheduleRepository | None = None,
        clock: Callable[[], float] = _time.time,
    ) -> None:
        self._runner = runner
        self._registry = registry
        self._repository = repository
        self._clock = clock
        self._schedules: dict[str, _LiveSchedule] = {}
        self._heap: list[tuple[float, int, str]] = []
        self._seq = itertools.count()
        self._timer: asyncio.Task[None] | None = None
        self._awaits: set[asyncio.Task[None]] = set()
        self._wakeup: asyncio.Event = asyncio.Event()
        self._started = False
        self._stopping = False
        # the registry's mutation observer (9.3): a BLOCKED schedule
        # whose definition just registered resumes the moment it
        # happens — schedules never activate before their definitions
        # are registered, and never STAY blocked after
        self._registry.observe(self._on_registry_change)

    # ------------------------------------------------------------ public

    async def schedule(
        self,
        definition: TaskReference,
        *,
        payload: dict[str, Any],
        recurrence: Recurrence,
        retry_policy: RetryPolicy | None = None,
        schedule_id: str | None = None,
        account_id: str | None = None,
    ) -> ScheduleSubmission:
        """Create one recurring schedule (section 4).

        Rejections ride the ScheduleSubmission response: the
        definition missing, its version unavailable, recurrence not
        resolvable, the runner stopping, the id already holding a LIVE
        schedule, or the create not persisting (section 4: a schedule
        that cannot be persisted is a refusal, never a silent
        in-memory-only schedule). An accepted schedule starts ACTIVE
        with its first occurrence at ``starts_at`` or now; an id whose
        previous schedule reached a TERMINAL state is re-created — the
        explicit reactivation path (16.3), never a silent revival of a
        live schedule.
        """
        from dataclasses import asdict

        from .definitions import TaskReference as _Ref

        if not isinstance(definition, _Ref):
            raise TypeError(f"definition must be a TaskReference, got {type(definition).__name__}")
        if schedule_id is not None:
            existing = self._schedules.get(schedule_id)
            if existing is not None and not existing.state.is_terminal:
                return ScheduleSubmission(
                    accepted=False,
                    schedule_id=None,
                    state=None,
                    next_run_at=None,
                    rejection_reason=f"schedule id {schedule_id!r} is already in use",
                )
        try:
            resolved = self._registry.resolve_reference(definition)
        except TaskRegistryError as exc:
            # includes VersionMismatch (a newer-than-registry pin):
            # fail closed, the reason rides the response
            return ScheduleSubmission(
                accepted=False,
                schedule_id=None,
                state=None,
                next_run_at=None,
                rejection_reason=str(exc),
            )
        if self._stopping:
            return ScheduleSubmission(
                accepted=False,
                schedule_id=None,
                state=None,
                next_run_at=None,
                rejection_reason="the scheduler is stopping",
            )
        from .definitions import require_id

        final_id = require_id(
            schedule_id or f"sched-{resolved.plugin_id}-{resolved.id}-{next(self._seq)}",
            "schedule id",
        )
        now = self._clock()
        start = recurrence.starts_at.timestamp() if recurrence.starts_at is not None else now
        live = _LiveSchedule(
            schedule_id=final_id,
            reference=definition,
            plugin_id=resolved.plugin_id,
            account_id=account_id,
            payload=dict(payload),
            recurrence=recurrence,
            retry_policy=retry_policy,
            state=TaskScheduleState.ACTIVE,
            created_at=now,
            next_run=start,
        )
        # CLAIM the id synchronously — the terminal guard above and
        # this write share one synchronous window (no await between
        # them), so a concurrent schedule() for the same id either
        # sees the terminal predecessor (and re-creates) or sees THIS
        # live instance (and is refused) — the double-reconcile race
        # once built two live instances whose occurrence numbering
        # restarted over history, and the duplicate-dispatch guard
        # fired on legitimate rows. A create failure below un-claims.
        self._schedules[final_id] = live
        if self._repository is not None:
            # the durable create (4 + 10.3, the submit precedent): the
            # row commits BEFORE the acceptance response; a terminal
            # predecessor's row is REPLACED (one row per id — its
            # state is the schedule's current truth, the 16.3
            # reactivation)
            entry = {
                "schedule_id": live.schedule_id,
                "plugin_id": live.plugin_id,
                "task_id": live.reference.task_id,
                "definition_version": live.reference.version,
                "account_id": live.account_id,
                "payload": dict(live.payload),
                "recurrence": asdict(live.recurrence),
                "retry_policy": asdict(live.retry_policy)
                if live.retry_policy is not None
                else None,
                "state": live.state.value,
                "created_at": _iso(now),
                "next_run_at": _iso(start),
            }
            try:
                await self._repository.create(entry)
            except Exception as exc:
                # the refusal is total: un-claim, nothing went live
                self._schedules.pop(final_id, None)
                LOG.exception("schedule create failed for %s", live.schedule_id)
                return ScheduleSubmission(
                    accepted=False,
                    schedule_id=None,
                    state=None,
                    next_run_at=None,
                    rejection_reason=f"the schedule could not be persisted: {exc}",
                )
            # m5 (audit 2026-12-10): an operator cancel/pause that raced
            # the create await above fired its fire-and-forget transition
            # BEFORE the row existed — that write found nothing, and the
            # create then committed the PRE-await snapshot: a restart
            # resurrected a cancelled schedule as ACTIVE. The repair lands
            # the live state on the row; _repair_raced_create owns its two
            # interleavings (the review round, 2026-12-20).
            if live.state.value != entry["state"]:
                await self._repair_raced_create(self._repository, final_id, live)
        # the create awaited: the id may no longer be this instance's. A
        # terminal schedule is re-created under the same id, and a
        # replaced instance is history — it must not publish, enter the
        # heap (its earlier due time would dispatch the replacement
        # before the replacement's own start, because _pop_due resolves
        # an entry to whoever owns the id now), or answer as live (PR
        # #48 review, 2026-12-20).
        if self._schedules.get(final_id) is not live:
            return ScheduleSubmission(
                accepted=True,
                schedule_id=final_id,
                state=live.state,
                next_run_at=None,
            )
        self._publish(TaskScheduleCreated, live)
        if live.state is TaskScheduleState.ACTIVE:
            self._push(live)  # may complete instantly: a past window ends it
        self._ensure_timer()
        return ScheduleSubmission(
            accepted=True,
            schedule_id=final_id,
            # the instance's real state: an operator transition that
            # raced the create already moved it (cancel, pause)
            state=live.state,
            next_run_at=_dt_from_ts(start),
        )

    async def _repair_raced_create(
        self, repository: _ScheduleRepository, schedule_id: str, live: _LiveSchedule
    ) -> None:
        """Land a raced operator transition on the row its create outran
        (m5, audit 2026-12-10) — and nothing else.

        A transition that fired before the row existed is lost for good:
        its revision sits ahead of the row forever, so every later write
        of the schedule misses the revision guard too. This is the one
        place the counter is rewound. Two interleavings, found by the
        review round of 2026-12-20, shape the method:

        * A REPLACEMENT may have claimed the id meanwhile: a terminal
          schedule is re-created under the same id, and its
          ``INSERT OR REPLACE`` resets the row. This live instance no
          longer owns the id, so it must not write at all.
        * The decision and the reservation share one synchronous
          section. ``live.revision`` is reserved BEFORE the write is
          awaited (the engine's own ``_transition`` discipline), so a
          transition firing while the write is in flight queues behind
          it at the next revision instead of racing it.

        The row is read once. A row still at its birth revision has
        never been written, so every raced transition was lost and the
        repair is needed. A row past it already tracks memory through
        the engine's own writes (the raced transition's write landed
        after the create): it is left alone, because rewinding a working
        counter is what loses the next transition.
        """
        try:
            row = await repository.get(schedule_id)
        except Exception as exc:
            LOG.warning(
                "post-create state repair could not read %s (%s: %s) — the row"
                " is the recovery truth; reconcile it",
                schedule_id,
                type(exc).__name__,
                exc,
            )
            return
        # the synchronous section: no transition, replacement claim, or
        # competing write can interleave between these checks and the
        # reservation
        if self._schedules.get(schedule_id) is not live:
            return  # a replacement owns the id: the row is its own
        row_revision = (
            int(row.get("revision", _BIRTH_REVISION)) if row is not None else _BIRTH_REVISION
        )
        if row_revision != _BIRTH_REVISION:
            return  # an engine write already landed: the accounting is intact
        live.revision = row_revision + 1  # reserved before the write is awaited
        try:
            await repository.transition_state(
                schedule_id,
                live.state.value,
                reason="operator transition raced the create",
                revision=row_revision,
            )
        except Exception as exc:
            # a transition whose own write landed between the read and
            # this one moved the row past the revision read here: the
            # guard refuses, correctly, and the row already tracks memory
            LOG.warning(
                "post-create state repair for %s did not land (%s: %s) — another"
                " writer moved the row first, or the write failed; the row is the"
                " recovery truth, reconcile it if it disagrees",
                schedule_id,
                type(exc).__name__,
                exc,
            )

    def cancel_schedule(
        self, schedule_id: str, *, cancel_running: bool = False
    ) -> ScheduleOperationResult:
        """Cancel one schedule (section 6.3): no new occurrences, a
        pending retry cancelled, a queued occurrence cancelled if it
        has not started; a running execution is NOT force-stopped
        unless ``cancel_running`` — which routes through the runner's
        cooperative cancellation."""
        live = self._schedules.get(schedule_id)
        if live is None:
            return ScheduleOperationResult(
                accepted=False, schedule_id=schedule_id, state=None, reason="unknown schedule"
            )
        if live.state.is_terminal:
            return ScheduleOperationResult(
                accepted=True,
                schedule_id=schedule_id,
                state=live.state,
                reason="already terminal",
            )
        self._transition(live, TaskScheduleState.CANCELLED, reason="operator cancel")
        self._publish(TaskScheduleCancelled, live, reason="operator cancel")
        if cancel_running and live.execution_id is not None:
            self._runner.cancel(live.execution_id)
        self._wakeup.set()
        return ScheduleOperationResult(
            accepted=True, schedule_id=schedule_id, state=TaskScheduleState.CANCELLED
        )

    def pause_schedule(self, schedule_id: str) -> ScheduleOperationResult:
        """Pause one schedule: the timer stops dispatching it; the
        schedule keeps its position (resume continues from the next
        due time, not from scratch)."""
        live = self._schedules.get(schedule_id)
        if live is None:
            return ScheduleOperationResult(
                accepted=False, schedule_id=schedule_id, state=None, reason="unknown schedule"
            )
        if live.state is not TaskScheduleState.ACTIVE:
            return ScheduleOperationResult(
                accepted=False,
                schedule_id=schedule_id,
                state=live.state,
                reason=f"cannot pause a {live.state.value} schedule",
            )
        self._transition(live, TaskScheduleState.PAUSED, reason="operator pause")
        self._publish(TaskSchedulePaused, live, reason="operator pause")
        self._wakeup.set()
        return ScheduleOperationResult(
            accepted=True, schedule_id=schedule_id, state=TaskScheduleState.PAUSED
        )

    def resume_schedule(self, schedule_id: str) -> ScheduleOperationResult:
        """Resume a PAUSED schedule from its next due time; a BLOCKED
        schedule resumes too (section 6.3: resumption is an explicit
        operator action, and the rejection counter resets); a
        terminal one cannot."""
        live = self._schedules.get(schedule_id)
        if live is None:
            return ScheduleOperationResult(
                accepted=False, schedule_id=schedule_id, state=None, reason="unknown schedule"
            )
        if live.state.is_terminal:
            return ScheduleOperationResult(
                accepted=False,
                schedule_id=schedule_id,
                state=live.state,
                reason=f"cannot resume a {live.state.value} schedule",
            )
        if live.state is TaskScheduleState.BLOCKED:
            live.consecutive_rejections = 0  # the reset (6.3)
        live.next_run = max(live.next_run, self._clock())
        self._transition(live, TaskScheduleState.ACTIVE, reason="operator resume")
        self._publish(TaskScheduleResumed, live, reason="operator resume")
        self._push(live)
        return ScheduleOperationResult(
            accepted=True, schedule_id=schedule_id, state=TaskScheduleState.ACTIVE
        )

    def get_schedule(self, schedule_id: str) -> TaskSchedule | None:
        """One schedule's frozen snapshot, or None."""
        live = self._schedules.get(schedule_id)
        return live.snapshot() if live is not None else None

    def list_schedules(
        self,
        *,
        plugin_id: str | None = None,
        account_id: str | None = None,
        state: TaskScheduleState | None = None,
        limit: int = 100,
    ) -> tuple[TaskSchedule, ...]:
        """The live schedules' snapshots, filtered and bounded by
        ``limit`` (section 4), id-sorted for stable output."""
        out = [
            live
            for live in self._schedules.values()
            if (plugin_id is None or live.plugin_id == plugin_id)
            and (account_id is None or live.account_id == account_id)
            and (state is None or live.state is state)
        ]
        snapshots = sorted((live.snapshot() for live in out), key=lambda s: s.schedule_id)
        return tuple(snapshots[: max(0, int(limit))])

    def schedule_counts(self) -> tuple[int, int]:
        """(total, blocked): the health snapshot's cheap counts (14) —
        live schedules and the BLOCKED ones needing operator eyes."""
        blocked = 0
        for live in self._schedules.values():
            if live.state is TaskScheduleState.BLOCKED:
                blocked += 1
        return len(self._schedules), blocked

    # ------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """Start the timer and recover the persisted schedules
        (section 9.3): load EVERY row — terminal ones stay terminal
        and visible (9.2), PAUSED stays paused, BLOCKED stays blocked;
        the ACTIVE ones heap at their due time, and an overdue slot
        pops immediately: the misfire policy applies, COALESCE runs
        once, never a burst (5.4). A schedule whose definition is
        unavailable at load BLOCKs (9.3: schedules never activate
        before their definitions are registered) and resumes through
        the registry observer the moment the definition appears. With
        no repository this is the plain timer start. Idempotent."""
        if self._started:
            return
        self._started = True
        if self._repository is not None:
            for row in await self._repository.list_schedules(limit=10_000):
                try:
                    live = _live_from_row(row)
                except Exception:
                    # m11 (audit 2026-12-10): one malformed row (a bad
                    # state string, an unexpected field, a bad stamp) must
                    # never take the whole recovery — and with it the
                    # runner's start() and the boot — down. Skip the row
                    # loudly; the rest recover.
                    LOG.exception(
                        "schedule recovery skipped a malformed row: %r",
                        {k: row.get(k) for k in ("schedule_id", "plugin_id", "state")},
                    )
                    continue
                if live.schedule_id in self._schedules:
                    continue  # already live (a schedule() call preceded start)
                if live.state is TaskScheduleState.ACTIVE:
                    try:
                        resolved = self._registry.resolve_reference(live.reference)
                        if resolved.version != live.reference.version:
                            # 8.2: the registry moved past the pin while
                            # the process was down — BLOCK, the operator
                            # re-pins deliberately
                            live.state = TaskScheduleState.BLOCKED
                            self._publish(
                                TaskScheduleBlocked,
                                live,
                                reason=(
                                    f"task {live.reference.task_id!r} was replaced while"
                                    f" the process was down: the schedule pins"
                                    f" v{live.reference.version}, the registry holds"
                                    f" v{resolved.version}"
                                ),
                            )
                    except TaskRegistryError:
                        # 9.3: the definition is unavailable — BLOCK,
                        # never activate, never cancel: the observer
                        # resumes it when the definition registers
                        live.state = TaskScheduleState.BLOCKED
                self._schedules[live.schedule_id] = live
                if live.state is TaskScheduleState.ACTIVE:
                    self._push(live)
        self._ensure_timer()

    def _on_registry_change(self) -> None:
        """The registry mutated (a definition registered, replaced, or
        deactivated): every BLOCKED schedule re-resolves — one whose
        definition is available again, at its pinned version, resumes
        (9.3's dynamic half: never activated before registration,
        never left blocked after it)."""
        resumed = False
        for live in self._schedules.values():
            if live.state is not TaskScheduleState.BLOCKED:
                continue
            try:
                resolved = self._registry.resolve_reference(live.reference)
            except TaskRegistryError:
                continue
            if resolved.version != live.reference.version:
                continue  # 8.2: the pin still does not match
            self._transition(live, TaskScheduleState.ACTIVE, reason="definition registered")
            self._publish(TaskScheduleResumed, live, reason="definition registered")
            self._push(live)
            resumed = True
        if resumed:
            self._wakeup.set()

    async def stop(self, timeout: float = 5.0) -> None:
        """Stop the timer within the budget; the persisted state
        stands (a restart recovers). In-flight occurrences keep their
        runner-owned outcomes — the runner's own stop handles them."""
        self._stopping = True
        self._wakeup.set()
        timer, self._timer = self._timer, None
        if timer is not None and not timer.done():
            timer.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(timer), timeout=timeout)
            except TimeoutError:
                pass  # the timer ignored its cancellation within the budget
            except asyncio.CancelledError:
                # the INNER timer's own cancellation arrives through the
                # shield (expected — we cancelled it above); a
                # cancellation of THIS coroutine is the CALLER's and
                # must propagate. The old suppress(CancelledError) ate
                # both (audit m4, 2026-12-10); outer_cancel_pending
                # attributes the source, read-only.
                if outer_cancel_pending():
                    raise
        # the outcome tails are this engine's bookkeeping; the
        # runner's own stop owns the in-flight executions and their
        # trail (13.2) — cancel the tails within the same budget
        tails = list(self._awaits)
        for tail in tails:
            tail.cancel()
        if tails:
            await asyncio.gather(*tails, return_exceptions=True)

    # ------------------------------------------------------------ timer

    def _ensure_timer(self) -> None:
        """Lazily spawn the single timer task (the dispatch worker's
        lazy-lane precedent): nothing exists until the first schedule,
        and a timer that died to a bug is replaced."""
        if self._stopping:
            return
        if self._timer is None or self._timer.done():
            self._timer = asyncio.get_running_loop().create_task(
                self._timer_loop(), name="task-schedule-timer"
            )

    async def _timer_loop(self) -> None:
        """Sleep to the earliest due occurrence, dispatch it, repeat.

        The wakeup event shortens every sleep: a schedule created,
        paused, resumed, or cancelled mid-sleep re-evaluates the heap
        immediately. Never busy-waits — the sleep is the gap to the
        next due time (15.1), or a park when nothing is scheduled.
        """
        try:
            while True:
                self._wakeup.clear()
                delay = self._next_delay()
                if delay is None:
                    await self._wakeup.wait()
                    continue
                # the timeout IS the arrival: the due time came
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wakeup.wait(), timeout=max(0.0, delay))
                await self._pop_due()
        except asyncio.CancelledError:
            raise

    def _next_delay(self) -> float | None:
        """Seconds until the earliest ACTIVE schedule is due (None when
        nothing is scheduled)."""
        if not self._heap:
            return None
        return self._heap[0][0] - self._clock()

    async def _pop_due(self) -> None:
        """Dispatch every schedule whose due time has passed."""
        now = self._clock()
        while self._heap and self._heap[0][0] <= now:
            _, _, schedule_id = heapq.heappop(self._heap)
            live = self._schedules.get(schedule_id)
            if live is None or live.state is not TaskScheduleState.ACTIVE:
                continue  # cancelled/paused while queued on the heap
            if live.execution_id is not None:
                # one occurrence at a time (5.3): a busy schedule
                # holds no heap entry by construction — a stale entry
                # here means a resume raced the active occurrence,
                # and the outcome tail owns the next slot
                continue
            await self._dispatch(live)

    # ------------------------------------------------------------ dispatch

    async def _dispatch(self, live: _LiveSchedule) -> None:
        """Submit one occurrence through the runner's normal path.

        The submission await IS the admission boundary (7.4 + 10.3:
        the durable create rides it); the outcome tail spawned below
        records the result and owns the next slot. A refused admission
        applies the schedule's rejection policy here.
        """
        try:
            resolved = self._registry.resolve_reference(live.reference)
        except VersionMismatch as exc:
            # 8.2: the pinned version no longer resolves — BLOCKED,
            # never a silent substitution
            self._transition(live, TaskScheduleState.BLOCKED, reason=str(exc))
            self._publish(TaskScheduleBlocked, live, reason=str(exc))
            return
        except TaskRegistryError as exc:
            # 8.3/9.3: the definition is unavailable — BLOCK, the
            # operator-visible resumable stop (the registry observer
            # resumes it if the definition registers again)
            self._transition(live, TaskScheduleState.BLOCKED, reason=str(exc))
            self._publish(TaskScheduleBlocked, live, reason=str(exc))
            return
        if resolved.version != live.reference.version:
            # 8.2: the registry moved past the pin (resolve() rolls
            # stale references forward for the trail — a live schedule
            # never substitutes silently; the operator re-pins by
            # creating a schedule against the new version)
            reason = (
                f"task {live.reference.task_id!r} of plugin"
                f" {live.reference.plugin_id!r} was replaced: the"
                f" schedule pins v{live.reference.version}, the"
                f" registry holds v{resolved.version}"
            )
            self._transition(live, TaskScheduleState.BLOCKED, reason=reason)
            self._publish(TaskScheduleBlocked, live, reason=reason)
            return
        live.occurrence_count += 1
        # the Due event carries the occurrence ABOUT to run (17.3:
        # the schedule events carry the id AND the occurrence number)
        self._publish(TaskScheduleDue, live)
        submission = await self._runner.submit(
            resolved.plugin_id,
            resolved.id,
            account_id=live.account_id,
            payload=dict(live.payload),
            correlation_id=f"schedule:{live.schedule_id}",
            retry_policy=live.retry_policy,
            schedule_id=live.schedule_id,
            occurrence_number=live.occurrence_count,
        )
        if submission.status is TaskExecutionState.REJECTED:
            self._on_rejection(live, "the runner refused the occurrence")
            return
        live.execution_id = submission.execution_id
        live.last_execution_id = submission.execution_id
        self._publish(TaskScheduleOccurrenceSubmitted, live)
        # the outcome tail owns the next slot for BOTH modes (5.1,
        # 5.2): a schedule with an active occurrence holds no heap
        # entry, so one-at-a-time is by construction — the timer never
        # dispatches a busy schedule and never blocks on a callable
        tail = asyncio.get_running_loop().create_task(
            self._await_outcome(live),
            name=f"schedule-await-{live.schedule_id}",
        )
        self._awaits.add(tail)
        tail.add_done_callback(self._awaits.discard)
        tail.add_done_callback(self._log_tail_failure)

    @staticmethod
    def _log_tail_failure(tail: asyncio.Task[None]) -> None:
        """Retrieve + log a dead outcome tail at the task boundary — an
        unretrieved failure is invisible except as a GC-time warning
        (the nursery's reaper discipline; audit m2, 2026-12-10)."""
        if tail.cancelled():
            return
        exc = tail.exception()
        if exc is not None:
            LOG.error("schedule outcome tail died: %s", exc, exc_info=exc)

    async def _await_outcome(self, live: _LiveSchedule) -> None:
        """The outcome tail of one dispatched occurrence: record the
        result, apply the failure policy, and compute the next slot.

        FIXED_DELAY: the next occurrence is ``outcome_time + every_s``
        (5.1). FIXED_RATE: the next occurrence follows the schedule's
        own slot timeline (5.2); when the callable overran its slot,
        the misfire policy applies (5.3) — SKIP advances past the
        missed slots, COALESCE runs the missed occurrence once,
        immediately (never a burst).
        """
        execution_id = live.execution_id
        if execution_id is None:
            return
        try:
            outcome = await self._runner.wait(execution_id)
        except asyncio.CancelledError:
            # stop() cancels the tails deliberately: the slot releases
            # below and the persisted state stands — a restart recovers
            raise
        except Exception:
            # the tail's own death — an engine-internal failure, never
            # the callable's (those arrive as FAILED outcomes). The
            # re-arm keeps the recurrence alive; the done callback
            # re-retrieves the exception at the task boundary
            LOG.exception("schedule outcome tail failed for %s", live.schedule_id)
            self._release_dead_tail(live, execution_id)
            return
        finally:
            # the one-active rule: whatever happens to the tail — the
            # runner's outcome, stop's cancellation, or the tail's own
            # death — the slot releases. A wedged execution_id meant
            # no heap entry AND no tail: the schedule recurred nothing,
            # forever, in state ACTIVE (audit m2, 2026-12-10)
            live.execution_id = None
        live.last_execution_id = execution_id
        live.last_outcome_state = outcome.state
        if self._stopping or live.state is not TaskScheduleState.ACTIVE:
            # the operator moved the schedule (cancel/pause while the
            # occurrence ran) or the scheduler is stopping: record
            # only — resume re-pushes a paused schedule, stop stands
            return
        policy = live.recurrence.failure_policy
        if outcome.state is TaskExecutionState.SUCCEEDED:
            next_state = TaskScheduleState.ACTIVE  # success never pauses (7.2)
        elif policy is ScheduleFailurePolicy.CONTINUE:
            next_state = TaskScheduleState.ACTIVE
        elif policy is ScheduleFailurePolicy.PAUSE:
            next_state = TaskScheduleState.PAUSED
        else:  # STOP
            next_state = TaskScheduleState.CANCELLED
        if next_state is TaskScheduleState.CANCELLED:
            self._transition(live, TaskScheduleState.CANCELLED, reason="failure policy: stop")
            self._publish(TaskScheduleCancelled, live, reason="failure policy: stop")
            return
        if next_state is TaskScheduleState.PAUSED:
            self._transition(live, TaskScheduleState.PAUSED, reason="failure policy: pause")
            self._publish(TaskSchedulePaused, live, reason="failure policy: pause")
            return
        now = self._clock()
        if live.recurrence.mode is RecurrenceMode.FIXED_DELAY:
            live.next_run = now + live.recurrence.every_s
        else:  # FIXED_RATE: the slot timeline (5.2)
            slot = live.next_run + live.recurrence.every_s
            if slot <= now:
                # the callable overran its slot — the misfire policy
                # (5.3): SKIP advances past the missed slots, COALESCE
                # runs the missed occurrence once, now
                if live.recurrence.misfire_policy is MisfirePolicy.SKIP:
                    while slot <= now:
                        slot += live.recurrence.every_s
                else:
                    slot = now
            live.next_run = slot
        # 17.4's durable advance: the outcome record carries the row's
        # operational fields — the last execution, its outcome, the
        # next slot — so the persisted schedule stays the recovery
        # truth, not a creation-time snapshot. Fire-and-forget (15.2);
        # the revision guard refuses a concurrent write (the state
        # transition stream) rather than clobbering, and the NEXT
        # occurrence's record lands at the fresh revision — the
        # at-least-once posture (9.4)
        if self._repository is not None:
            revision = live.revision
            live.revision += 1
            outcome_write = self._repository.record_outcome(
                live.schedule_id,
                last_execution_id=execution_id,
                last_outcome_state=outcome.state.value,
                last_dispatched_at=_iso(now),
                next_run_at=_iso(live.next_run),
                consecutive_rejections=live.consecutive_rejections,
                revision=revision,
            )
            asyncio.get_running_loop().create_task(_swallow(outcome_write, live.schedule_id))
        self._push(live)

    def _release_dead_tail(self, live: _LiveSchedule, execution_id: str) -> None:
        """Re-arm a schedule whose outcome tail DIED (audit m2,
        2026-12-10): the slot is released by the caller's finally; the
        next slot advances at the interval so the recurrence continues
        instead of idling an ACTIVE schedule that holds no heap entry
        and no tail — recurring nothing, forever, silently.

        GUARDED on the execution itself (review wave round, 2026-12-10):
        the real wait() raises only for records the runner no longer
        holds (evicted = terminal); a wait that raised while the record
        is still LIVE is a runner bug, and re-arming then would let the
        timer dispatch a SECOND occurrence while the first runs — the
        schedule stays idle instead of double-running the work."""
        if self._stopping or live.state is not TaskScheduleState.ACTIVE:
            return
        try:
            state = self._runner.get_status(execution_id)
        except Exception:
            state = None  # unknown: evicted or never issued — gone
        if state is not None and not state.is_terminal:
            LOG.warning(
                "schedule %s: outcome tail died while execution %s is still %s;"
                " NOT re-arming (a double dispatch would run the work twice)",
                live.schedule_id,
                execution_id,
                state.value,
            )
            return
        live.next_run = self._clock() + live.recurrence.every_s
        self._push(live)

    def _on_rejection(self, live: _LiveSchedule, reason: str) -> None:
        """A refused admission (section 6.3): RETRY with bounded
        exponential backoff and the BLOCKED escalation; PAUSE/STOP as
        declared."""
        live.execution_id = None
        live.consecutive_rejections += 1
        self._publish(TaskScheduleOccurrenceRejected, live, rejection_reason=reason)
        policy = live.recurrence.rejection_policy
        if policy is ScheduleRejectionPolicy.PAUSE:
            self._transition(live, TaskScheduleState.PAUSED, reason=reason)
            self._publish(TaskSchedulePaused, live, reason=reason)
            return
        if policy is ScheduleRejectionPolicy.STOP:
            self._transition(live, TaskScheduleState.CANCELLED, reason=reason)
            self._publish(TaskScheduleCancelled, live, reason=reason)
            return
        if live.consecutive_rejections > live.recurrence.max_consecutive_rejections:
            self._transition(live, TaskScheduleState.BLOCKED, reason=reason)
            self._publish(TaskScheduleBlocked, live, reason=reason)
            return
        backoff = min(
            _BACKOFF_BASE_S * (2**live.consecutive_rejections),
            live.recurrence.max_dispatch_backoff_s,
        )
        live.next_run = self._clock() + backoff
        self._push(live)

    # ------------------------------------------------------------ helpers

    def _push(self, live: _LiveSchedule) -> None:
        """(Re)heap one schedule at its next run time — or complete it
        when that time falls outside the recurrence window (ends_at
        closes the schedule; every push site shares this one check)."""
        ends = live.recurrence.ends_at
        if ends is not None and live.next_run > ends.timestamp():
            self._transition(live, TaskScheduleState.COMPLETED, reason="recurrence window ended")
            self._publish(TaskScheduleCompleted, live, reason="recurrence window ended")
            return
        heapq.heappush(self._heap, (live.next_run, next(self._seq), live.schedule_id))
        self._wakeup.set()

    def _transition(self, live: _LiveSchedule, state: TaskScheduleState, *, reason: str) -> None:
        """Apply one schedule state change: the live record moves, the
        persisted row transitions under its revision."""
        live.state = state
        if self._repository is not None:
            try:
                await_persist = self._repository.transition_state(
                    live.schedule_id, state.value, reason=reason, revision=live.revision
                )
                live.revision += 1
                # fire-and-forget persistence: the scheduler's truth
                # is live, the row is its projection — a slow write
                # never stalls the timer (15.2's discipline)
                asyncio.get_running_loop().create_task(_swallow(await_persist, live.schedule_id))
            except Exception:
                LOG.exception("schedule state persistence failed for %s", live.schedule_id)

    def _publish(self, event_type: Any, live: _LiveSchedule, **extra: Any) -> None:
        """Emit one schedule event on the runner's bus seam (15.2's
        discipline: fire-and-forget, never the payload).

        Guarded like the runner's own _publish_state_event ("a
        publication failure must never strand a transition"): an
        unguarded raise propagated _dispatch → _pop_due → the timer
        task, killing recurrence for EVERY schedule until some later
        _ensure_timer call respawned it (audit m3, 2026-12-10)."""
        try:
            self._runner._bus.publish_nowait(
                event_type(
                    schedule_id=live.schedule_id,
                    plugin_id=live.plugin_id,
                    task_id=live.reference.task_id,
                    account_id=live.account_id or "",
                    occurrence_number=live.occurrence_count,
                    **extra,
                )
            )
        except Exception:
            LOG.exception("schedule event publication failed for %s", live.schedule_id)


def _dt_from_ts(ts: float) -> datetime:
    """Epoch seconds -> an aware UTC datetime (the domain type)."""
    from datetime import datetime

    return datetime.fromtimestamp(ts, tz=UTC)


def _iso(ts: float) -> str:
    """Epoch seconds -> the UTC ISO-8601 string the repository stores."""
    return _dt_from_ts(ts).isoformat()


def _live_from_row(row: dict[str, Any]) -> _LiveSchedule:
    """A repository row -> the live schedule (the recovery read)."""
    from datetime import datetime

    next_run = row.get("next_run_at")
    created = row.get("created_at")
    return _LiveSchedule(
        schedule_id=str(row["schedule_id"]),
        reference=TaskReference(
            plugin_id=str(row["plugin_id"]),
            task_id=str(row["task_id"]),
            version=int(row.get("definition_version", 1)),
        ),
        plugin_id=str(row["plugin_id"]),
        account_id=row.get("account_id") or None,
        payload=dict(row.get("payload") or {}),
        recurrence=Recurrence(**dict(row.get("recurrence") or {})),
        retry_policy=RetryPolicy(**dict(row["retry_policy"])) if row.get("retry_policy") else None,
        state=TaskScheduleState(str(row.get("state", "active"))),
        created_at=datetime.fromisoformat(str(created)).timestamp() if created else 0.0,
        next_run=datetime.fromisoformat(str(next_run)).timestamp() if next_run else 0.0,
        occurrence_count=int(row.get("occurrence_count", 0)),
        consecutive_rejections=int(row.get("consecutive_rejections", 0)),
        last_execution_id=row.get("last_execution_id") or None,
        last_outcome_state=TaskExecutionState(str(row["last_outcome_state"]))
        if row.get("last_outcome_state")
        else None,
        revision=int(row.get("revision", 1)),
    )


async def _swallow(coro: Any, schedule_id: str) -> None:
    """Await one persistence write, logging its failure — the
    projection never takes the scheduler down."""
    try:
        await coro
    except Exception:
        LOG.exception("schedule persistence failed for %s", schedule_id)
