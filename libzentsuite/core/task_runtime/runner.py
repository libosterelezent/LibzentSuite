"""TaskRunner — the one central execution authority (phase D).

Plugins register definitions (phase B) and submit requests; the
runner resolves, validates, admits, dispatches, runs, and terminates
every execution. There is no second execution path: the services
facade (a later phase) delegates here, and the runner sits ABOVE the
paced pipeline — a callable's Discord actions still pace through the
scheduler through its context services, never through the runner.

Design contract: docs/plans/task-runner-design-contract.md (sections
3, 7, 8, 11, 12, 14, 15).

Shape (section 3.1 — centralized does not mean sequential):

* ONE dispatch worker sleeps on an :class:`asyncio.PriorityQueue`;
  there is no per-plugin loop, no per-task scheduler, no busy-wait
  (15.1). Dispatch order is the definition's priority hint, higher
  first, FIFO among equals (8.3's predictable fairness).
* Bounded execution: the worker acquires EVERY applicable scope
  permit before spawning one asyncio task per execution, so the
  running set is bounded by construction (15.1 — no unbounded
  ``create_task``). Scope bounds combine by ALL applying (the
  section 18 concurrency answer): the definition's policy bound in
  its declared scope, the runner's plugin and account bounds, and
  the global bound. A scope that fills parks the dispatch — the
  submission stays QUEUED; admission never rejects (8.3).
* The runner owns every state transition (11.2) through the phase-C
  ``LEGAL_TRANSITIONS`` law; terminal history stays append-only.
* Cancellation is cooperative (12): ``cancel()`` transitions and
  signals the token; the callable observes it through its context
  and raises ``TaskCancelledError`` at a checkpoint.
* Lifecycle events ride the existing bus through the phase-C
  ``TaskExecution*`` family via ``publish_nowait`` (14 — the house
  emit pattern). The family defines no Rejected or CancelRequested
  events: the rejection verdict rides the submission response (7.3)
  and CANCEL_REQUESTED is a checkpoint observable via
  ``get_status``.
* Shutdown is bounded (12.3): submissions close, the worker is
  cancelled (its in-hand entry lands CANCELLED with the rest of the
  queue), active executions are signalled through their tokens,
  drained within the budget, and whatever survives is marked
  INTERRUPTED and hard cancelled.

Deliberate phase boundaries: the context services facade, bootstrap
wiring, persistence, and Overseer integration are later phases; the
queue itself is unbounded (queue-depth policy belongs with the
persistence/recovery phase, which owns what happens to parked work);
retries are an explicit per-submission opt-in (13 — never automatic).
The runner is not reentrant: a callable that submits a nested
execution and awaits its outcome shares the SAME admission bounds —
a saturated scope parks the nested dispatch behind the callable's
own permit, so such tasks must declare a timeout policy (the stall
bound) or restructure the fan-out at the workspace layer.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import time
import uuid
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

from .context import CancellationToken, TaskCancelledError, TaskContext, TaskServices
from .definitions import TaskReference
from .events import (
    TaskExecutionCancelled,
    TaskExecutionFailed,
    TaskExecutionInterrupted,
    TaskExecutionQueued,
    TaskExecutionStarted,
    TaskExecutionSubmitted,
    TaskExecutionSucceeded,
    TaskExecutionTimedOut,
)
from .execution import (
    ERROR_BEARING_STATES,
    LEGAL_TRANSITIONS,
    TaskExecutionState,
    TaskOutcome,
    TaskRequest,
    TaskSubmission,
)
from .health import TaskRunnerHealth
from .persistence import ExecutionPersistenceCommand
from .registry import TaskRegistry, TaskRegistryError
from .schedules import (
    Recurrence,
    ScheduleOperationResult,
    ScheduleSubmission,
    TaskSchedule,
    TaskScheduleState,
)
from .scheduling import TaskScheduler

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any, TypedDict

    from libzentsuite.core.event_bus import Event

    from .definitions import TaskDefinition
    from .persistence import TaskExecutionPersistence
    from .retry import RetryPolicy

    class _EventIdentity(TypedDict):
        """The identity kwargs every TaskExecution* event constructor takes
        (the base Event's account/ts fields stay defaulted)."""

        execution_id: str
        plugin_id: str
        task_id: str
        account_id: str
        correlation_id: str


__all__ = ["TaskRunner"]

LOG = logging.getLogger("libzent.tasks")

#: how long ``stop()`` reaps hard-cancelled execution tasks before
#: abandoning them: a callable that swallows ``CancelledError`` must
#: not hold the shutdown hostage (12.3 — stop never hangs).
_REAP_BUDGET_S = 0.5
#: the snapshot's queue-like and run-like state groups (14):
#: CANCEL_REQUESTED is still a running execution — the cooperative
#: cancellation handshake has not landed the terminal state yet
_QUEUED_LIKE_STATES = frozenset({TaskExecutionState.SUBMITTED, TaskExecutionState.QUEUED})
_RUNNING_LIKE_STATES = frozenset({TaskExecutionState.RUNNING, TaskExecutionState.CANCEL_REQUESTED})


def _wall_datetime(ts: float | None) -> datetime | None:
    """Epoch seconds -> the aware UTC datetime the snapshot reports."""
    return datetime.fromtimestamp(ts, tz=UTC) if ts is not None else None


class _BusEventSink:
    """The context's events seam: the bus's own publish, isolated per
    subscriber (17.8) — a raising subscriber never fails the execution
    that published."""

    __slots__ = ("_bus",)

    def __init__(self, bus: Any) -> None:
        self._bus = bus

    async def publish(self, event: Any) -> list[Any] | None:
        """Await the bus's subscriber delivery (the diagnostics the
        callable may want); isolation is the bus's contract."""
        return await self._bus.publish(event)


class _EventPublisher(Protocol):
    """The bus seam the runner consumes (14): fire-and-forget publish.

    The concrete ``EventBus`` satisfies this structurally; tests
    record events with a plain fake. ``publish_nowait`` is the house
    emit pattern — a slow subscriber never stalls a state transition,
    including the synchronous ones (``cancel``).
    """

    def publish_nowait(self, event: Event) -> asyncio.Task[None] | None: ...


@dataclass
class _Execution:
    """The runner's private record of one execution — all mutable state.

    The public contract types stay frozen; the runner's bookkeeping
    lives exactly here: the live state, the token, the attempt count,
    the outcome once terminal, and the scope permits the dispatch
    acquired (released by the execution task's ``finally``).
    """

    execution_id: str
    request: TaskRequest

    #: resolved at admission; None only for records rejected before
    #: resolution (unknown task, missing account, stopping runner)
    definition: TaskDefinition | None = None

    #: the explicit per-submission retry declaration (13), if any
    retry: RetryPolicy | None = None
    #: the durable acceptance committed (10.3): set once the trail row
    #: exists — a submission that dies after this lands CANCELLED so
    #: the row never reads "queued" forever, while one that dies
    #: before it lands REJECTED (no row was created)
    durable_row: bool = False

    token: CancellationToken = field(default_factory=CancellationToken)
    state: TaskExecutionState = TaskExecutionState.SUBMITTED

    #: attempts that have started — the outcome's ``attempts`` (13.1)
    attempts: int = 0

    #: when dispatch moved the execution to RUNNING (duration_ms)
    started_monotonic: float | None = None
    #: when admission queued the execution - the health snapshot's
    #: oldest-queued age (monotonic: durations, never wall display)
    queued_monotonic: float | None = None

    #: published once, at the terminal transition — never rewritten
    outcome: TaskOutcome | None = None

    #: set together with the outcome — ``wait()`` parks on it
    done: asyncio.Event = field(default_factory=asyncio.Event)

    #: the execution task once dispatched
    task: asyncio.Task[None] | None = None

    #: scope buckets this execution holds a permit of: acquired by
    #: the dispatch worker before the spawn, released by the
    #: execution task
    permits: list[_ScopeBucket] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _QueueEntry:
    """One admission-parked execution awaiting dispatch.

    Ordering: the definition's priority hint first (higher
    dispatches earlier — a hint, never a bypass), then the submission
    sequence (FIFO among equals, 8.3's predictable fairness).
    """

    priority: int
    seq: int
    record: _Execution

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, _QueueEntry):
            return NotImplemented
        return (-self.priority, self.seq) < (-other.priority, other.seq)


@dataclass
class _ScopeBucket:
    """One shared concurrency bucket and its lifecycle.

    The semaphore is the capacity; ``holders`` counts outstanding
    permits (the runner performs every acquire and release, so the
    count is exact). ``stale_bound`` is the capacity the ACTIVE
    declarations name when it no longer matches this bucket's: a
    live semaphore cannot shrink underneath its holders, so new
    entries park until the bucket drains, and the last release
    rebuilds the bucket at the new bound — a stale bucket never
    outlives the declaration that set it (review round 3's finding).
    """

    key: tuple[str, str | tuple[str, str]]
    capacity: int
    semaphore: asyncio.Semaphore = field(init=False)
    holders: int = 0
    stale_bound: int | None = None
    parked: list[_QueueEntry] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.semaphore = asyncio.Semaphore(self.capacity)


def _error_text(exc: Exception) -> str:
    """The outcome's failure explanation: class and message, a stable
    string for events and persisted records (14 — exception objects
    never ride events)."""
    return f"{type(exc).__name__}: {exc}"


def _policy_scope_key(scope: str, record: _Execution) -> tuple[str, str | tuple[str, str]]:
    """The resource key a definition's ``max_concurrency`` bounds (8.1).

    The scope name rides the key so a plugin-scoped bound and a
    definition-scoped bound on the same resource stay distinct
    buckets. An account-scoped bound over an account-less execution
    falls back to the empty-account bucket: no account is one scope,
    not an unbounded one.
    """
    if scope == "definition":
        return ("definition", (record.request.plugin_id, record.request.task_id))
    if scope == "plugin":
        return ("plugin", record.request.plugin_id)
    if scope == "account":
        return ("account", record.request.account_id or "")
    if scope == "wire":
        # the outbound send lane: one bucket per ACCOUNT, never merged
        # with the account-scope task buckets — a task holding its
        # account bucket and a wire execution holding the lane are
        # independent resources (the deadlock the separate scope
        # exists to prevent)
        return ("wire", record.request.account_id or "")
    return ("plugin_account", (record.request.plugin_id, record.request.account_id or ""))


class TaskRunner:
    """The one central task execution authority (section 3).

    Takes the definition registry, the event bus, and the runner-owned
    concurrency configuration: a global bound on concurrently RUNNING
    executions plus optional plugin and account bounds. Definition
    bounds come from each definition's execution policy. Every bound
    applies simultaneously — strictest wins, because each scope's
    semaphore must grant before dispatch and a shared bucket carries
    the strictest bound any active definition declares for it. A full
    scope parks only its own entry (the worker never blocks on
    admission): unrelated accounts and plugins keep dispatching
    (review 2026-12-04, the head-of-line fix).
    """

    def __init__(
        self,
        registry: TaskRegistry,
        bus: _EventPublisher,
        *,
        max_running: int = 8,
        max_per_plugin: int | None = None,
        max_per_account: int | None = None,
        persistence: TaskExecutionPersistence | None = None,
        schedule_repository: Any = None,
        max_retained_records: int = 1000,
    ) -> None:
        if int(max_running) < 1:
            raise ValueError(f"max_running must be >= 1, got {max_running!r}")
        if max_per_plugin is not None and int(max_per_plugin) < 1:
            raise ValueError(f"max_per_plugin must be >= 1 or None, got {max_per_plugin!r}")
        if max_per_account is not None and int(max_per_account) < 1:
            raise ValueError(f"max_per_account must be >= 1 or None, got {max_per_account!r}")
        if int(max_retained_records) < 1:
            raise ValueError(f"max_retained_records must be >= 1, got {max_retained_records!r}")
        self._registry = registry
        self._bus = bus
        self._persistence = persistence
        self._max_per_plugin = max_per_plugin
        self._max_per_account = max_per_account
        self._global_bucket = _ScopeBucket(("runner-global", "global"), max_running)
        self._plugin_buckets: dict[str, _ScopeBucket] = {}
        self._account_buckets: dict[str, _ScopeBucket] = {}
        self._policy_buckets: dict[tuple[str, str | tuple[str, str]], _ScopeBucket] = {}
        self._records: dict[str, _Execution] = {}
        # bounded terminal retention (review round: the wire lane
        # multiplies record creation by the send volume — an unbounded
        # dict is a slow leak): the newest N terminal records stay
        # resolvable for late waiters; older ids evict from memory. The
        # durable trail lives in the writer, not here.
        self._max_retained_records = int(max_retained_records)
        self._finished_order: deque[str] = deque()
        self._queue: asyncio.PriorityQueue[_QueueEntry] = asyncio.PriorityQueue()
        self._seq = itertools.count()
        self._worker: asyncio.Task[None] | None = None
        self._stopping = False
        self._stopped = False
        # the health snapshot's cheap stamps (14): wall clock for the
        # report; the monotonic arithmetic rides the record fields
        self._last_event_at: float | None = None
        self._last_dispatch_at: float | None = None
        self._last_completion_at: float | None = None
        self._consecutive_rejections = 0
        # the (account, plugin) -> paced-services resolver, late-bound
        # by the bootstrap once the plugin manager exists (the W4
        # late-binding precedent): None leaves callables without
        # sends — fail-closed, never a raw client
        self._services_factory: Callable[[str, str], Any] | None = None
        self._stop_task: asyncio.Task[None] | None = None
        # declaration changes reconcile the buckets the moment they
        # happen: the registry's mutation observer (round 5's finding
        # — a reverted declaration must wake its parked entries
        # without waiting for a dispatch to notice)
        self._registry.observe(self._reconcile_buckets)
        #: the recurrence engine (sections 3-8): a TIMING authority
        #: feeding this runner — never a second execution authority.
        #: With no schedule repository it runs in memory (unwired
        #: stacks and deterministic tests stay light).
        self._scheduler = TaskScheduler(self, registry, repository=schedule_repository)

    async def submit(
        self,
        plugin_id: str,
        task_id: str,
        account_id: str | None = None,
        payload: Mapping[str, Any] | None = None,
        *,
        requested_by: str | None = None,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        retry_policy: RetryPolicy | None = None,
        schedule_id: str | None = None,
        occurrence_number: int | None = None,
        priority: int | None = None,
    ) -> TaskSubmission:
        """Submit one request; the answer is ADMISSION, never the output (7.4).

        Malformed input — a non-Mapping payload, a whitespace id — is a
        programmer error and raises at request construction (the
        phase-C distinction). Domain refusals — unknown task, missing
        required account, stopping runner — come back as
        ``status=REJECTED`` submissions, not exceptions: the caller
        checks the status (7.3). An accepted request is QUEUED and
        fire-and-forget; the caller awaits the outcome separately
        through :meth:`wait`.
        """
        if payload is None:
            payload_snapshot: Mapping[str, Any] = {}
        elif isinstance(payload, Mapping):
            # a shallow snapshot: later caller mutation cannot drift
            # the execution's view; nested values stay shared (the
            # steps.py freeze-mapping precedent)
            payload_snapshot = dict(payload)
        else:
            # a list of pairs is not a payload and an empty list is
            # not an empty mapping: the boundary rejects it here as
            # the programmer error it is (review round 2, 2026-12-04)
            raise TypeError(f"payload must be a Mapping or None, got {type(payload).__name__}")
        request = TaskRequest(
            plugin_id=plugin_id,
            task_id=task_id,
            account_id=account_id,
            payload=payload_snapshot,
            requested_by=requested_by,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            priority=priority,
        )
        record = _Execution(
            execution_id=uuid.uuid4().hex,
            request=request,
            retry=retry_policy,
        )
        self._records[record.execution_id] = record
        self._publish_state_event(record, TaskExecutionState.SUBMITTED)
        try:
            return await self._accept(record, schedule_id, occurrence_number)
        except asyncio.CancelledError:
            # the caller was torn down mid-submission (a cancelled
            # admission bridge, review round): the record exists but was
            # never queued — land it terminal so no zombie record
            # survives on a runner that never dispatches it. A durable
            # row that already committed lands CANCELLED (the trail
            # never shows a queued zombie either); one that never
            # created a row lands REJECTED — a refused execution has
            # no row to transition
            if not record.state.is_terminal:
                if record.durable_row:
                    self._apply_state(record, TaskExecutionState.QUEUED)
                    self._apply_state(
                        record,
                        TaskExecutionState.CANCELLED,
                        error="the submission was abandoned after its durable create",
                    )
                else:
                    self._reject(record, "the submission was abandoned before acceptance")
            raise

    async def _accept(
        self,
        record: _Execution,
        schedule_id: str | None,
        occurrence_number: int | None,
    ) -> TaskSubmission:
        """The acceptance half of submit (validation, durable create,
        enqueue) — a separate method so the CancelledError guard above
        wraps exactly the window between the record's creation and its
        enqueue."""
        if self._stopping:
            return self._reject(record, "the runner is stopping")
        try:
            definition = self._registry.resolve(record.request.plugin_id, record.request.task_id)
        except TaskRegistryError as exc:
            # ownership is structural: the registry is keyed by
            # (plugin_id, task_id), so guessing another plugin's task
            # id fails to resolve (5.2) — fail closed
            return self._reject(record, str(exc))
        if definition.execution_policy.requires_account and record.request.account_id is None:
            return self._reject(
                record,
                f"task {record.request.task_id!r} requires an account scope"
                " (requires_account=True)",
            )
        record.definition = definition
        if self._persistence is not None:
            # durable acceptance (10.3): the initial trail row commits
            # BEFORE the acceptance response — a create failure rejects
            # the submission and nothing dispatches; an unhealthy
            # writer rejects fail-closed
            if not self._persistence.healthy:
                return self._reject(record, "persistence is unhealthy: submissions are fail-closed")
            try:
                await self._persistence.create(
                    self._trail_entry(
                        record,
                        definition,
                        schedule_id=schedule_id,
                        occurrence_number=occurrence_number,
                    )
                )
            except Exception as exc:
                LOG.exception("durable acceptance failed for %s", record.execution_id)
                return self._reject(record, f"persistence refused the execution: {exc}")
            record.durable_row = True
        if self._stopping:
            # the create awaited across a stop(): teardown's queue
            # drain (step 2) has already run, so an enqueue here would
            # land a QUEUED zombie no later step ever touches — its
            # wait() parks forever, the record never evicts, and the
            # scheduler's admission chain wedges on it (audit M1,
            # 2026-12-09). The durable row committed, so land the
            # record through the legal sequence (QUEUED, matching the
            # row the create wrote, then CANCELLED) — the trail never
            # shows a queued zombie — and answer REJECTED: nothing
            # dispatched, a fresh runner accepts the retry.
            self._apply_state(record, TaskExecutionState.QUEUED)
            self._apply_state(
                record, TaskExecutionState.CANCELLED, error="the runner stopped during submission"
            )
            LOG.info("task submission landed after the runner stopped: %s", record.execution_id)
            return TaskSubmission(
                execution_id=record.execution_id,
                status=TaskExecutionState.REJECTED,
            )
        entry = _QueueEntry(
            priority=record.request.priority
            if record.request.priority is not None
            else definition.execution_policy.priority,
            seq=next(self._seq),
            record=record,
        )
        # the admission streak resets and the queue clock starts (14)
        self._consecutive_rejections = 0
        record.queued_monotonic = time.monotonic()
        self._apply_state(record, TaskExecutionState.QUEUED)
        self._queue.put_nowait(entry)
        self._ensure_worker()
        return TaskSubmission(
            execution_id=record.execution_id,
            status=TaskExecutionState.QUEUED,
        )

    def _trail_entry(
        self,
        record: _Execution,
        definition: TaskDefinition,
        *,
        schedule_id: str | None = None,
        occurrence_number: int | None = None,
    ) -> dict[str, Any]:
        """The repository's create() entry for one accepted execution
        (the durable acceptance write, 13.2's shape). The occurrence
        identity rides the schedule's dispatches: NULL for manual
        submissions, the (schedule_id, occurrence_number) pair for
        scheduled ones — the duplicate-dispatch guard (9.5)."""
        return {
            "id": record.execution_id,
            "plugin_id": record.request.plugin_id,
            "task_id": record.request.task_id,
            "definition_version": definition.version,
            "account_id": record.request.account_id,
            "state": TaskExecutionState.QUEUED.value,
            "payload": dict(record.request.payload),
            "correlation_id": record.request.correlation_id,
            "workspace_execution_id": None,
            "requested_by": record.request.requested_by,
            "idempotency_key": record.request.idempotency_key,
            "created_at": time.time(),
            "schedule_id": schedule_id,
            "occurrence_number": occurrence_number,
        }

    def get_status(self, execution_id: str) -> TaskExecutionState:
        """The execution's current state (17.3 inspection).

        Raises ``KeyError`` for an unknown id — inspecting a reference
        the runner never issued is a caller bug, not a domain outcome.
        """
        record = self._records.get(execution_id)
        if record is None:
            raise KeyError(f"unknown task execution {execution_id!r}")
        return record.state

    def cancel(self, execution_id: str, *, force: bool = False) -> bool:
        """Request cancellation of one execution (12); True when accepted.

        QUEUED work transitions to CANCELLED immediately — it never
        dispatches. RUNNING work transitions to CANCEL_REQUESTED and
        the token is signalled; the callable cooperates through its
        context and the terminal CANCELLED lands when it does. Returns
        False for an unknown or already-terminal execution — there is
        nothing left to cancel.

        ``force`` (the scheduler's wire lane only, never the plugin
        facade): additionally hard-cancel the execution's task after the
        cooperative request. The wire callable IS the scheduler's own
        attempt loop, whose CancelledError handling is exactly the old
        lane's estop semantics — without it, a sender blocked under
        ``timeout=0`` holds the account's wire permit long after the
        estop reported 'halted'. Plugin callables never receive force:
        their cancellation is the checkpoint contract (12), and a
        hard-cancel could kill a plugin mid-write.
        """
        record = self._records.get(execution_id)
        if record is None:
            return False
        state = record.state
        if state is TaskExecutionState.QUEUED:
            # queued work is wholly runner-owned: transition, then
            # signal (12's order) — the dispatch drops terminal entries
            self._apply_state(record, TaskExecutionState.CANCELLED)
            record.token.request()
            return True
        if state is TaskExecutionState.RUNNING:
            self._apply_state(record, TaskExecutionState.CANCEL_REQUESTED)
            record.token.request()
            if force and record.task is not None:
                record.task.cancel()
            return True
        if state is TaskExecutionState.CANCEL_REQUESTED:
            record.token.request()
            if force and record.task is not None:
                record.task.cancel()
            return True
        return False

    async def wait(self, execution_id: str, timeout: float | None = None) -> TaskOutcome:
        """Await the execution's terminal outcome (7.4).

        Terminal executions return immediately; in-flight ones park on
        the execution's completion event — no polling. ``timeout``
        bounds the wait itself and raises ``TimeoutError``; it is an
        await deadline, unrelated to the policy's execution timeout.
        Unknown ids raise ``KeyError``.
        """
        record = self._records.get(execution_id)
        if record is None:
            raise KeyError(f"unknown task execution {execution_id!r}")
        if timeout is None:
            await record.done.wait()
        else:
            if float(timeout) <= 0:
                raise ValueError(f"wait timeout must be > 0 seconds or None, got {timeout!r}")
            async with asyncio.timeout(float(timeout)):
                await record.done.wait()
        outcome = record.outcome
        if outcome is None:  # unreachable: done is set only with an outcome
            raise RuntimeError(f"execution {execution_id!r} completed without an outcome")
        return outcome

    async def schedule(
        self,
        plugin_id: str,
        task_id: str,
        *,
        payload: Mapping[str, Any],
        recurrence: Recurrence,
        account_id: str | None = None,
        retry_policy: RetryPolicy | None = None,
        schedule_id: str | None = None,
    ) -> ScheduleSubmission:
        """Create one recurring schedule (the addendum's section 4).

        The definition resolves NOW and the reference pins its
        version (3.1): a later replacement never silently changes a
        live schedule's behavior (8.2 — the mismatch BLOCKS). The
        definition must declare ``recurrence_allowed`` (2.2:
        scheduling is a capability, off by default). Rejections ride
        the ScheduleSubmission response, the TaskSubmission pattern.
        """
        try:
            definition = self._registry.resolve(plugin_id, task_id)
        except TaskRegistryError as exc:
            return ScheduleSubmission(
                accepted=False,
                schedule_id=None,
                state=None,
                next_run_at=None,
                rejection_reason=str(exc),
            )
        if not definition.recurrence_allowed:
            return ScheduleSubmission(
                accepted=False,
                schedule_id=None,
                state=None,
                next_run_at=None,
                rejection_reason=(
                    f"task {task_id!r} does not permit recurrence (recurrence_allowed=False)"
                ),
            )
        reference = TaskReference(plugin_id=plugin_id, task_id=task_id, version=definition.version)
        return await self._scheduler.schedule(
            reference,
            payload=dict(payload),
            recurrence=recurrence,
            retry_policy=retry_policy,
            schedule_id=schedule_id,
            account_id=account_id,
        )

    def cancel_schedule(
        self, schedule_id: str, *, cancel_running: bool = False
    ) -> ScheduleOperationResult:
        """Cancel one schedule (section 6.3); delegates to the engine."""
        return self._scheduler.cancel_schedule(schedule_id, cancel_running=cancel_running)

    def pause_schedule(self, schedule_id: str) -> ScheduleOperationResult:
        """Pause one schedule; delegates to the engine."""
        return self._scheduler.pause_schedule(schedule_id)

    def resume_schedule(self, schedule_id: str) -> ScheduleOperationResult:
        """Resume one schedule (PAUSED or BLOCKED — 6.3's explicit
        operator action, the rejection counter resets)."""
        return self._scheduler.resume_schedule(schedule_id)

    def get_schedule(self, schedule_id: str) -> TaskSchedule | None:
        """One schedule's frozen snapshot, or None."""
        return self._scheduler.get_schedule(schedule_id)

    def list_schedules(
        self,
        *,
        plugin_id: str | None = None,
        account_id: str | None = None,
        state: TaskScheduleState | None = None,
        limit: int = 100,
    ) -> tuple[TaskSchedule, ...]:
        """The live schedules' snapshots, filtered and bounded by
        ``limit`` (section 4), id-sorted."""
        return self._scheduler.list_schedules(
            plugin_id=plugin_id, account_id=account_id, state=state, limit=limit
        )

    def register_definition(self, definition: TaskDefinition) -> None:
        """Register one PLUGIN-declared task definition into the
        runtime's registry (the plugin-manager enable path). The
        scheduler's registry observer unblocks recovered schedules the
        moment their definitions appear (9.3). Idempotent for an
        identical re-registration — a second account's instance of the
        same plugin registers the same class-level definition; a
        different version under a live key raises through the registry's
        rules.

        ``exempt_from_runner_bounds`` is refused here: the exemption is
        reserved for the framework's own wire definitions
        (:meth:`register_framework_definition`) — a plugin may not lift
        itself out of the runner's bounds."""
        if definition.execution_policy.exempt_from_runner_bounds:
            raise TaskRegistryError(
                "exempt_from_runner_bounds is reserved for the framework's"
                f" wire definitions (task {definition.id!r} of plugin"
                f" {definition.plugin_id!r} declares it)"
            )
        try:
            self._registry.register(definition)
        except TaskRegistryError:
            resolved = self._registry.resolve(definition.plugin_id, definition.id)
            if resolved.version != definition.version:
                raise
            LOG.debug(
                "task %s of plugin %s already registered at v%d (another account's instance)",
                definition.id,
                definition.plugin_id,
                definition.version,
            )

    def register_framework_definition(self, definition: TaskDefinition) -> None:
        """Register one FRAMEWORK-owned definition (the scheduler's
        wire lane, stage 6): strict — a foreign task already holding the
        key raises through the registry's rules, never the idempotent
        swallow (a plugin shadowing the wire id must surface as a
        dispatch failure, not a silent callable substitution), and a
        deactivated key re-activates (the wire definition shares the
        plugin's lifecycle but must outlive it — the plugin's own reload
        re-registers its tasks, never ours)."""
        self._registry.register(definition)

    def resolve_definition(self, plugin_id: str, task_id: str) -> TaskDefinition | None:
        """The ACTIVE definition for a key, or None when absent or
        deactivated — the scheduler's per-admission wire-lane lifecycle
        check."""
        try:
            return self._registry.resolve(plugin_id, task_id)
        except TaskRegistryError:
            return None

    def bind_services(self, factory: Callable[[str, str], Any] | None) -> None:
        """Late-bind the (account, plugin) -> paced-services resolver
        the callable contexts consume (9's approved services facade):
        the runner is constructed before the plugin manager, the
        manager's services exist after — the bootstrap binds the
        resolver once both sides exist. None (or never called) leaves
        callables without sends, fail-closed."""
        self._services_factory = factory

    def deactivate_plugin_tasks(self, plugin_id: str) -> tuple[TaskDefinition, ...]:
        """Deactivate one plugin's definitions (the unload path): the
        entries stay registered but resolve closed until the plugin
        registers again — the registry's own semantics. The
        scheduler BLOCKs their live schedules (8.3)."""
        return self._registry.deactivate_plugin(plugin_id)

    async def start(self) -> None:
        """Recover the persisted schedules and start the timers
        (9.3/13.1 — the bootstrap calls this after wiring: a schedule
        whose definition is unavailable BLOCKs and resumes through the
        registry observer when the plugin registers). Idempotent."""
        await self._scheduler.start()

    def health_source(self) -> TaskRunnerHealth:
        """The read-only health snapshot (section 14) — the Overseer's
        binding point, cheap by contract: counters and stamps read
        from memory, no repository call, no queue mutation. The
        lifecycle ``state`` is the runner's own truth (the
        intentional states); the degraded/critical verdicts over
        these metrics are the Overseer adapter's derivation, never
        re-derived here.
        """
        now_monotonic = time.monotonic()
        queue_depth = 0
        running_count = 0
        oldest_queued_age_s: float | None = None
        oldest_running_age_s: float | None = None
        for record in self._records.values():
            if record.state in _QUEUED_LIKE_STATES:
                queue_depth += 1
                if record.queued_monotonic is not None:
                    age = now_monotonic - record.queued_monotonic
                    if oldest_queued_age_s is None or age > oldest_queued_age_s:
                        oldest_queued_age_s = age
            elif record.state in _RUNNING_LIKE_STATES:
                running_count += 1
                if record.started_monotonic is not None:
                    age = now_monotonic - record.started_monotonic
                    if oldest_running_age_s is None or age > oldest_running_age_s:
                        oldest_running_age_s = age
        scheduled_count, blocked_schedule_count = self._scheduler.schedule_counts()
        if self._stopped:
            state = "stopped"
        elif self._stopping:
            state = "stopping"
        else:
            state = "running"
        persistence = self._persistence
        return TaskRunnerHealth(
            state=state,
            queue_depth=queue_depth,
            running_count=running_count,
            scheduled_count=scheduled_count,
            blocked_schedule_count=blocked_schedule_count,
            consecutive_dispatch_rejections=self._consecutive_rejections,
            persistence_queue_depth=persistence.queue_depth if persistence is not None else 0,
            persistence_healthy=True if persistence is None else persistence.healthy,
            last_event_at=_wall_datetime(self._last_event_at),
            last_dispatch_at=_wall_datetime(self._last_dispatch_at),
            last_completion_at=_wall_datetime(self._last_completion_at),
            oldest_queued_age_s=oldest_queued_age_s,
            oldest_running_age_s=oldest_running_age_s,
            observed_at=datetime.fromtimestamp(time.time(), tz=UTC),
        )

    async def stop(self, timeout: float = 10.0) -> None:
        """Bounded shutdown (12.3); idempotent and single-flight.

        Submissions close; dispatching stops (the worker is cancelled —
        its in-hand entry lands CANCELLED with the rest of the queue);
        active executions are signalled through their tokens and
        drained within ``timeout``; whatever survives is marked
        INTERRUPTED and hard cancelled. A second call joins the
        in-flight teardown instead of running a second one, and
        cancelling a caller never cancels the shared teardown.
        """
        if self._stop_task is not None:
            await asyncio.shield(self._stop_task)
            return
        self._stopping = True
        self._stop_task = asyncio.get_running_loop().create_task(
            self._teardown(timeout), name="task-runner-stop"
        )
        # the fault gate (audit m1, 2026-12-10): a teardown that FAILED
        # left _stop_task holding the stale exception — every later
        # stop() joined it and re-RAISED it, and submissions rejected
        # forever: a runner wedged half-torn-down with no recovery. A
        # failed teardown now clears the latch (a retry stop() runs a
        # fresh one, like TaskScheduler's own fault gate); the failure
        # still surfaces once, at the caller that drove it.
        stop_task = self._stop_task

        def _latch_failure(task: asyncio.Task[None]) -> None:
            if task.exception() is not None and self._stop_task is task:
                self._stop_task = None  # retryable: a fresh stop() re-runs

        stop_task.add_done_callback(_latch_failure)
        await asyncio.shield(stop_task)

    # ------------------------------------------------------------- internals

    async def _teardown(self, timeout: float) -> None:
        """The bounded shutdown steps (12.3), in order."""
        deadline = time.monotonic() + max(0.0, float(timeout))

        # 0. stop the recurrence timers FIRST (13.2's order: no new
        # occurrences may be created once stopping begins); the
        # persisted schedule state stands — a restart recovers (9.3)
        await self._scheduler.stop(timeout=max(0.0, timeout * 0.5))

        # 1. stop dispatching: the worker's cancellation abandons the
        # entry in hand as CANCELLED (it never dispatched)
        worker, self._worker = self._worker, None
        if worker is not None and not worker.done():
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass  # the expected exit: the worker's cleanup already ran
            except Exception:
                LOG.exception("task dispatch worker failed during shutdown")

        # 2. queued work never dispatches now: every entry lands CANCELLED
        while True:
            try:
                entry = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not entry.record.state.is_terminal:
                self._apply_state(entry.record, TaskExecutionState.CANCELLED)
        # 2b. parked work too: it never dispatched either
        for bucket in self._live_buckets():
            for entry in bucket.parked:
                if not entry.record.state.is_terminal:
                    self._apply_state(entry.record, TaskExecutionState.CANCELLED)
            bucket.parked.clear()

        # 3. signal active executions (12's order: transition, then token)
        active = [
            record
            for record in self._records.values()
            if record.state in (TaskExecutionState.RUNNING, TaskExecutionState.CANCEL_REQUESTED)
        ]
        for record in active:
            if record.state is TaskExecutionState.RUNNING:
                self._apply_state(record, TaskExecutionState.CANCEL_REQUESTED)
            record.token.request()

        # 4. bounded graceful drain: cooperative callables finish inside
        # the budget and keep the outcome they earned
        pending = [
            record.task for record in active if record.task is not None and not record.task.done()
        ]
        if pending and deadline > time.monotonic():
            await asyncio.wait(pending, timeout=deadline - time.monotonic())

        # 5. survivors are unrecoverable: INTERRUPTED, then hard cancelled
        survivors = [record for record in active if not record.state.is_terminal]
        for record in survivors:
            self._apply_state(record, TaskExecutionState.INTERRUPTED)
        stranded = [
            record.task
            for record in survivors
            if record.task is not None and not record.task.done()
        ]
        for task in stranded:
            task.cancel()
        if stranded:
            await asyncio.wait(stranded, timeout=_REAP_BUDGET_S)
            for task in stranded:
                if not task.done():
                    LOG.error(
                        "execution task ignored shutdown cancellation; abandoned: %s",
                        task.get_name(),
                    )

        # 6. the persistence writer drains within the remaining budget
        # (13.2's order: final states persisted above, then the flush —
        # the writer never outlives the runner that owns it)
        if self._persistence is not None:
            remaining = max(0.0, deadline - time.monotonic())
            if not await self._persistence.stop(remaining):
                LOG.error("task persistence writer did not drain before shutdown")
        # the runner is stopped: the snapshot's lifecycle truth (14)
        self._stopped = True

    def _ensure_worker(self) -> None:
        """Lazily spawn the single dispatch worker — the scheduler's
        lazy-lane precedent: no background task exists until the first
        submission, and a worker that died to a bug is replaced by the
        next one."""
        if self._stopping:
            return
        if self._worker is None or self._worker.done():
            self._worker = asyncio.get_running_loop().create_task(
                self._dispatch_loop(), name="task-runner-dispatch"
            )

    async def _dispatch_loop(self) -> None:
        """The single dispatch worker: pop one entry, admit it, spawn it.

        The worker sleeps on the queue — never busy-waits (15.1). A
        cancellation from :meth:`stop` abandons the entry in hand as
        CANCELLED and propagates.
        """
        entry: _QueueEntry | None = None
        try:
            while True:
                entry = await self._queue.get()
                await self._dispatch_one(entry)
                entry = None
        except asyncio.CancelledError:
            if entry is not None:
                self._abandon_entry(entry)
            raise

    def _abandon_entry(self, entry: _QueueEntry) -> None:
        """Stop cancelled the worker with this entry in hand: it never
        dispatched, so it lands CANCELLED like every other queued
        entry, with any partially-acquired permits returned."""
        record = entry.record
        self._release_permits(record)
        if not record.state.is_terminal:
            self._apply_state(record, TaskExecutionState.CANCELLED)

    async def _dispatch_one(self, entry: _QueueEntry) -> None:
        """Admit and dispatch one dequeued entry.

        Never raises for domain reasons: an unexpected dispatch error
        rejects the entry (QUEUED -> REJECTED is the legal path)
        instead of stranding a waiter. ``CancelledError`` propagates —
        it is stop's signal, handled by the loop.
        """
        record = entry.record
        if record.state.is_terminal:
            return  # cancelled while queued: terminal work never dispatches
        if self._persistence is not None and not self._persistence.healthy:
            # fail-closed dispatch pause (10.3): an unhealthy writer
            # means transitions are being dropped — new dispatch would
            # produce untracked executions. The entry returns to the
            # queue and the worker parks on the writer's recovery wake —
            # the poll retired for the event (15.1's no-busy-wait holds
            # on the exceptional path too; the wake fires the instant
            # the hysteresis clears)
            self._queue.put_nowait(entry)
            await self._persistence.wait_recovered()
            return
        definition = record.definition
        if definition is None:  # unreachable: only accepted records enqueue
            self._apply_state(record, TaskExecutionState.REJECTED)
            return
        try:
            if self._reconcile_record_buckets(record):
                # the reconciliation woke parked entries: this entry
                # goes back into the queue so the PRIORITY order — not
                # the dispatch order — grants the freed permit (round
                # 6's finding: no one-cycle inversion)
                self._queue.put_nowait(entry)
                return
            full_scope = await self._try_acquire_permits(record)
            if full_scope is not None:
                # a full or stale scope parks THIS entry (8.3) —
                # never the worker: unrelated scopes keep dispatching
                full_scope.parked.append(entry)
                return
            if record.state.is_terminal:
                # cancelled between admission and start
                self._release_permits(record)
                return
            record.started_monotonic = time.monotonic()
            if not self._apply_state(record, TaskExecutionState.RUNNING):
                self._release_permits(record)
                return
            self._last_dispatch_at = time.time()  # the health stamp (14)
            record.task = asyncio.get_running_loop().create_task(
                self._run_execution(record, definition),
                name=f"task-execution-{record.execution_id}",
            )
        except Exception:
            self._release_permits(record)
            if not record.state.is_terminal:
                self._apply_state(record, TaskExecutionState.REJECTED)
            LOG.exception("dispatch failed for execution %s", record.execution_id)

    async def _try_acquire_permits(self, record: _Execution) -> _ScopeBucket | None:
        """Take one permit of every applicable scope, never blocking.

        The dispatch worker is the ONLY permit acquirer, so a miss is
        a fact, not a race: what is full stays full until a completing
        execution releases it. A full scope parks its own entry (8.3)
        — never the worker — and so does a STALE bucket: its capacity
        no longer matches the active declarations, but live
        executions still hold permits, and a live semaphore cannot
        shrink underneath them — the bucket rebuilds at the new bound
        when its last holder releases (review round 3's finding).
        Awaiting acquire on the not-locked fast path never yields, so
        the take is atomic on the event loop.
        """
        full: _ScopeBucket | None = None
        for bucket in self._buckets_for(record):
            if bucket.stale_bound is not None or bucket.semaphore.locked():
                full = bucket
                break
            await bucket.semaphore.acquire()
            bucket.holders += 1
            record.permits.append(bucket)
        if full is not None:
            self._release_permits(record)
        return full

    def _release_permits(self, record: _Execution) -> None:
        """Return every permit this record still holds (idempotent),
        then wake what the freed capacity serves: the entries parked
        on the bucket, or — when the last holder drains a stale
        bucket — the rebuild that swaps it to the active bound."""
        permits, record.permits = record.permits, []
        for bucket in permits:
            bucket.semaphore.release()
            bucket.holders -= 1
            if bucket.holders == 0 and bucket.stale_bound is not None:
                self._rebuild_bucket(bucket)
            elif bucket.parked:
                # take the list: a later release must not re-queue
                # entries the first re-offer already dispatched
                parked, bucket.parked = bucket.parked, []
                self._reoffer(parked)

    def _rebuild_bucket(self, bucket: _ScopeBucket) -> bool:
        """Swap a drained, stale bucket for a fresh one at the bound
        the active declarations name; its parked entries were waiting
        for exactly this. True when parked entries were woken."""
        bound = bucket.stale_bound
        if bound is None:  # unreachable: the caller checked
            return False
        fresh = _ScopeBucket(bucket.key, bound)
        if self._policy_buckets.get(bucket.key) is bucket:
            self._policy_buckets[bucket.key] = fresh
        parked, bucket.parked = bucket.parked, []
        bucket.stale_bound = None
        self._reoffer(parked)
        return bool(parked)

    def _reoffer(self, parked: list[_QueueEntry]) -> None:
        """Queue the parked entries that are still alive."""
        for entry in parked:
            if not entry.record.state.is_terminal:
                self._queue.put_nowait(entry)

    def _live_buckets(self) -> list[_ScopeBucket]:
        """Every bucket the runner tracks (the teardown drains them
        all)."""
        return [
            self._global_bucket,
            *self._plugin_buckets.values(),
            *self._account_buckets.values(),
            *self._policy_buckets.values(),
        ]

    def _reconcile_buckets(self) -> None:
        """Registry-mutation observer: reconcile every policy bucket
        against the ACTIVE declarations the moment they change.

        The wake must not wait for a dispatch to notice — a reverted
        declaration with parked entries and a free permit would
        deadlock against a holder waiting on those entries (round
        5's finding). Bound-matching buckets with a stale marker
        clear it and wake their parked entries; changed bounds mark
        (and rebuild when drained) exactly as the dispatch path
        does. Keys no active declaration names are left to the
        plugin lifecycle (8.3) — their parked entries' fate is the
        unload policy's, not a capacity question.
        """
        for key, bucket in list(self._policy_buckets.items()):
            bound = self._bound_for_key(key)
            if bound is None:
                continue
            self._reconcile_policy_bucket(bucket, bound)

    def _reconcile_policy_bucket(self, bucket: _ScopeBucket, bound: int) -> bool:
        """Reconcile one bucket against a bound; True when parked
        entries were woken (the dispatch uses it to requeue its
        entry for priority-fair competition — round 6's finding)."""
        if bound == bucket.capacity:
            if bucket.stale_bound is not None:
                bucket.stale_bound = None
                parked, bucket.parked = bucket.parked, []
                self._reoffer(parked)
                return bool(parked)
            return False
        bucket.stale_bound = bound
        if bucket.holders == 0:
            return self._rebuild_bucket(bucket)
        return False

    def _reconcile_record_buckets(self, record: _Execution) -> bool:
        """Reconcile the record's own policy bucket before admission.

        Returns True when parked entries were woken: the caller then
        requeues its entry so the freed permit is granted by priority
        order, not by which dispatch happened to be in flight (round
        6's finding — the one-cycle inversion)."""
        definition = record.definition
        if definition is None:  # unreachable: only accepted records dispatch
            return False
        policy = definition.execution_policy
        if policy.max_concurrency is None:
            return False
        key = _policy_scope_key(policy.concurrency_scope, record)
        bound = self._strictest_bound(definition, record)
        bucket = self._policy_buckets.get(key)
        if bound is None or bucket is None:
            return False  # no bound applies, or the bucket is not built yet
        return self._reconcile_policy_bucket(bucket, bound)

    def _bound_for_key(self, key: tuple[str, str | tuple[str, str]]) -> int | None:
        """The strictest bound the ACTIVE declarations name for one
        policy bucket, computed from the key alone (the observer has
        no dispatching definition to consult)."""
        scope = key[0]
        strictest: int | None = None
        for other in self._registry.list():
            other_policy = other.execution_policy
            bound = other_policy.max_concurrency
            if bound is None or other_policy.concurrency_scope != scope:
                continue
            if scope == "definition":
                if (other.plugin_id, other.id) != key[1]:
                    continue
            elif scope == "plugin":
                if other.plugin_id != key[1]:
                    continue
            elif scope == "plugin_account":
                pair = key[1]
                assert isinstance(pair, tuple)
                if other.plugin_id != pair[0]:
                    continue
            # scope == "account": every account-scoped definition
            # shares the bucket, whichever account it targets
            value = int(bound)
            strictest = value if strictest is None else min(strictest, value)
        return strictest

    def _buckets_for(self, record: _Execution) -> list[_ScopeBucket]:
        """Every scope bound applying to this execution, in fixed order.

        Section 8.1's combination rule: each scope's bound applies
        independently — the policy's ``max_concurrency`` in its
        DECLARED scope, the runner's plugin and account bounds, and
        the global bound. Account-scoped bounds apply only to
        executions that carry an account: no account means no account
        scope to bound, not an unbounded one.

        The policy bucket's capacity follows the ACTIVE declarations:
        a dispatch that finds the bucket naming a different capacity
        marks it stale, rebuilds it immediately when nothing holds
        it, and parks new entries until the last holder releases
        otherwise — a stale bucket never outlives the declaration
        that set it, and a live semaphore never shrinks underneath
        running executions (review round 3's finding: unregister,
        deactivate, and cross-plugin redeclarations all land here).
        """
        definition = record.definition
        if definition is None:  # unreachable: only accepted records dispatch
            return []
        policy = definition.execution_policy
        buckets: list[_ScopeBucket] = []
        if policy.max_concurrency is not None:
            key = _policy_scope_key(policy.concurrency_scope, record)
            bound = self._strictest_bound(definition, record)
            if bound is None:
                # no active declaration names this scope: the plugin
                # lifecycle (8.3) owns the entry — the policy bucket
                # does not apply, and the runner-level bounds still do
                buckets.extend(self._runner_level_buckets(record))
                return buckets
            bucket = self._policy_buckets.get(key)
            if bucket is None:
                bucket = _ScopeBucket(key, bound)
                self._policy_buckets[key] = bucket
            elif bucket.capacity != bound:
                bucket.stale_bound = bound
                if bucket.holders == 0:
                    # nothing holds the stale capacity: swap now
                    self._rebuild_bucket(bucket)
                    bucket = self._policy_buckets[key]
            elif bucket.stale_bound is not None:
                # the declarations came BACK to this bucket's capacity:
                # the stale marker is void — clear it and wake the
                # entries it parked, or a holder waiting on that work
                # would deadlock against a free permit (review round
                # 4's finding: a stale marker must never outlive the
                # mismatch that set it)
                bucket.stale_bound = None
                parked, bucket.parked = bucket.parked, []
                self._reoffer(parked)
            buckets.append(bucket)
        buckets.extend(self._runner_level_buckets(record))
        return buckets

    def _runner_level_buckets(self, record: _Execution) -> list[_ScopeBucket]:
        """The runner-owned bounds: the plugin bound, the account
        bound, and the global — fixed at construction, never stale.

        ``exempt_from_runner_bounds`` skips all three: the framework's
        wire lane (stage 6) declares it because its pacing authority
        is the outbound limiter, not the runner's caps — and a wire
        execution counted against the global bound would deadlock a
        plugin task holding the last slot while awaiting the send ack
        that needs it. The policy scope's own bound still applies.
        """
        definition = record.definition
        assert definition is not None  # the caller checked
        if definition.execution_policy.exempt_from_runner_bounds:
            return []
        buckets: list[_ScopeBucket] = []
        if self._max_per_plugin is not None:
            bucket = self._plugin_buckets.get(definition.plugin_id)
            if bucket is None:
                bucket = _ScopeBucket(("runner-plugin", definition.plugin_id), self._max_per_plugin)
                self._plugin_buckets[definition.plugin_id] = bucket
            buckets.append(bucket)
        account_id = record.request.account_id
        if self._max_per_account is not None and account_id is not None:
            bucket = self._account_buckets.get(account_id)
            if bucket is None:
                bucket = _ScopeBucket(("runner-account", account_id), self._max_per_account)
                self._account_buckets[account_id] = bucket
            buckets.append(bucket)
        buckets.append(self._global_bucket)
        return buckets

    def _strictest_bound(self, definition: TaskDefinition, record: _Execution) -> int | None:
        """The minimum ``max_concurrency`` the ACTIVE declarations name
        for this execution's policy scope bucket, or None when no
        active declaration names it.

        The record's own definition counts only while it is still
        ACTIVE: a retired declaration must not seed the bound (round
        5's lesson — an observer-woke entry carries a definition the
        registry no longer holds, and seeding from it re-stales the
        bucket the observer just cleared). The definition-scope
        bucket is private (one live version per key), so its bound
        stands while active; the shared plugin, plugin_account, and
        account buckets take the strictest declaration among every
        active definition that can join them (an account bucket can
        host ANY account-scoped definition, whichever account the
        submission names).
        """
        policy = definition.execution_policy
        scope = policy.concurrency_scope
        strictest: int | None = None
        plugin_id = record.request.plugin_id
        for other in self._registry.list():
            other_policy = other.execution_policy
            bound = other_policy.max_concurrency
            if bound is None or other_policy.concurrency_scope != scope:
                continue
            if scope == "definition":
                if other.plugin_id != plugin_id or other.id != record.request.task_id:
                    continue
            elif scope in ("plugin", "plugin_account") and other.plugin_id != plugin_id:
                continue
            value = int(bound)
            strictest = value if strictest is None else min(strictest, value)
        return strictest

    async def _run_execution(self, record: _Execution, definition: TaskDefinition) -> None:
        """Run the callable to a terminal outcome, owning every state
        transition (11.2: plugins return results or raise — they never
        mark their own executions).

        One asyncio task per execution; attempts are the retry loop's
        iterations (13.1). The dispatch's permits are released here —
        the execution owns them for its whole life. Backoff between
        attempts is a cancellation checkpoint (12): a request landing
        mid-wait ends the execution instead of feeding the callable an
        attempt the operator asked to stop, and one deadline context
        keeps the policy's timeout distinguishable from a TimeoutError
        the callable itself raised (review 2026-12-04).
        """
        policy = definition.execution_policy
        retry = record.retry
        context = TaskContext(
            execution_id=record.execution_id,
            plugin_id=definition.plugin_id,
            task_id=definition.id,
            cancellation=record.token,
            account_id=record.request.account_id,
            correlation_id=record.request.correlation_id,
            services=TaskServices(
                events=_BusEventSink(self._bus),
                sends=(
                    self._services_factory(record.request.account_id, definition.plugin_id)
                    if self._services_factory is not None and record.request.account_id is not None
                    else None
                ),
            ),
        )
        try:
            while True:
                record.attempts += 1
                # one deadline context per attempt: None means no
                # policy deadline, and its expired() is the only
                # policy-timeout truth — a TimeoutError the callable
                # itself raised stays an ordinary failure
                deadline = asyncio.timeout(policy.timeout)
                try:
                    async with deadline:
                        result = await definition.callable(context, record.request.payload)
                except TaskCancelledError:
                    if retry is not None and self._retryable_cancel(record, retry):
                        if not await self._attempt_backoff(record, retry):
                            # cancellation landed mid-backoff: CANCELLED
                            # outranks the retry the policy promised
                            self._land_cancelled(record)
                            return
                        continue
                    self._land_cancelled(record)
                    return
                except TimeoutError as exc:
                    if deadline.expired():
                        # the POLICY deadline fired
                        if retry is not None and self._retryable_timeout(record, retry):
                            if not await self._attempt_backoff(record, retry):
                                self._apply_state(record, TaskExecutionState.CANCELLED)
                                return
                            continue
                        self._apply_state(
                            record,
                            TaskExecutionState.TIMED_OUT,
                            error=f"execution exceeded its {policy.timeout}s deadline",
                        )
                        return
                    # the callable's OWN TimeoutError: an ordinary
                    # failure — retry_on decides, and FAILED is the
                    # honest outcome, never TIMED_OUT
                    if retry is not None and self._retryable_failure(exc, record, retry):
                        if not await self._attempt_backoff(record, retry):
                            self._apply_state(record, TaskExecutionState.CANCELLED)
                            return
                        continue
                    self._apply_state(record, TaskExecutionState.FAILED, error=_error_text(exc))
                    return
                except Exception as exc:
                    if retry is not None and self._retryable_failure(exc, record, retry):
                        if not await self._attempt_backoff(record, retry):
                            self._apply_state(record, TaskExecutionState.CANCELLED)
                            return
                        continue
                    self._apply_state(record, TaskExecutionState.FAILED, error=_error_text(exc))
                    return
                self._apply_state(record, TaskExecutionState.SUCCEEDED, result=result)
                return
        except asyncio.CancelledError:
            # never swallow a cancellation — wherever it lands: in
            # the callable, in a retry backoff wait (review round
            # 3's finding: it used to escape the attempt's own try
            # and strand the record), or as teardown's hard cancel
            # after the drain already published INTERRUPTED (the
            # record is terminal and stays untouched). Any other
            # landing still completes the record — INTERRUPTED is
            # the honest terminal — so wait() can never hang on a
            # RUNNING ghost
            if not record.state.is_terminal:
                self._apply_state(record, TaskExecutionState.INTERRUPTED)
            raise
        finally:
            self._release_permits(record)

    async def _attempt_backoff(self, record: _Execution, retry: RetryPolicy) -> bool:
        """The interruptible backoff between attempts (12).

        Returns True when another attempt may start; False when a
        cancellation request landed during the wait — the caller then
        lands the CANCELLED outcome, so an operator's stop is never
        outlived by backoff (review 2026-12-04).
        """
        # suppress: the full delay elapsing without the token firing is
        # the normal outcome, not an error
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                record.token.wait(), timeout=retry.delay_for_attempt(record.attempts)
            )
        # whether the wait expired or the token fired, the record's
        # state decides: only RUNNING may attempt again — a request
        # recorded while the deadline itself was firing ends the
        # execution too (review round 2's TLA+ finding: cancel can
        # land between expiry and resume)
        return record.state is TaskExecutionState.RUNNING

    def _land_cancelled(self, record: _Execution) -> None:
        """Land the CANCELLED outcome on the only legal path.

        RUNNING -> CANCELLED is not in the transition table: a
        spontaneous TaskCancelledError (the callable cancelled itself
        without an operator request) hops through CANCEL_REQUESTED
        first — the same shape the operator path takes — so the
        record always reaches a terminal state and wait() always
        returns (review round 2, 2026-12-04).
        """
        if record.state is TaskExecutionState.RUNNING:
            self._apply_state(record, TaskExecutionState.CANCEL_REQUESTED)
        self._apply_state(record, TaskExecutionState.CANCELLED)

    def _retryable_cancel(self, record: _Execution, retry: RetryPolicy) -> bool:
        """A cancelled attempt is worth another only when the policy
        says so (13: an operator decision is not a transient fault by
        default), an attempt is left, and NO cancellation has been
        requested against the execution: a requested cancel is final,
        never retry fuel (review 2026-12-04)."""
        return (
            record.state is TaskExecutionState.RUNNING
            and retry.cancellation_retryable
            and record.attempts < retry.max_attempts
        )

    def _retryable_timeout(self, record: _Execution, retry: RetryPolicy) -> bool:
        """A timed-out attempt is worth another only when the policy
        says so, an attempt is left, and no cancellation was requested
        (a requested cancel outranks the retry policy)."""
        return (
            record.state is TaskExecutionState.RUNNING
            and retry.timeout_retryable
            and record.attempts < retry.max_attempts
        )

    def _retryable_failure(self, exc: Exception, record: _Execution, retry: RetryPolicy) -> bool:
        """A raised failure is worth another attempt only when its class
        is declared retryable (13: never automatic), an attempt is
        left, and no cancellation was requested: the operator's stop
        outranks the policy."""
        if record.state is not TaskExecutionState.RUNNING:
            return False
        if record.attempts >= retry.max_attempts:
            return False
        return any(isinstance(exc, exc_type) for exc_type in retry.retry_on)

    def _reject(self, record: _Execution, reason: str) -> TaskSubmission:
        """Record a rejection and build its response (7.3: the verdict
        rides the submission, never an exception)."""
        self._apply_state(record, TaskExecutionState.REJECTED)
        self._consecutive_rejections += 1  # the admission streak (14)
        LOG.info("task submission rejected: %s (%s)", reason, record.execution_id)
        return TaskSubmission(
            execution_id=record.execution_id,
            status=TaskExecutionState.REJECTED,
        )

    def _apply_state(
        self,
        record: _Execution,
        to_state: TaskExecutionState,
        *,
        result: Any = None,
        error: str = "",
    ) -> bool:
        """One legal state transition (11.2 — the runner is the only
        transitioner), emitting the state's event and, for terminal
        states, publishing the immutable outcome and waking waiters.

        Returns False — without transitioning — when the move is
        illegal: that is the late-completion case (a task outliving
        its INTERRUPTED publication), and terminal history is
        append-only (11.1), so the stale completion is dropped with a
        log instead of rewriting the record.
        """
        if to_state not in LEGAL_TRANSITIONS[record.state]:
            LOG.warning(
                "illegal task execution transition %s -> %s dropped for %s",
                record.state.value,
                to_state.value,
                record.execution_id,
            )
            return False
        record.state = to_state
        # the persistence command enqueues BEFORE the event publishes
        # (15.2: the trail write is part of accepting the transition;
        # the event is its diagnostic echo). QUEUED is the create's
        # own write (10.3 — the durable acceptance IS the queued row);
        # REJECTED rides the submission response (7.3): a refused
        # execution never created a row to transition
        if self._persistence is not None and to_state not in (
            TaskExecutionState.QUEUED,
            TaskExecutionState.REJECTED,
        ):
            command = ExecutionPersistenceCommand(
                execution_id=record.execution_id,
                state=to_state.value,
                error=error,
                result=result if to_state is TaskExecutionState.SUCCEEDED else None,
                attempt_count=record.attempts,
                started_at=time.time() if to_state is TaskExecutionState.RUNNING else None,
                completed_at=time.time() if to_state.is_terminal else None,
            )
            if not self._persistence.enqueue_nowait(command):
                LOG.error(
                    "persistence dropped the %s transition for %s (fail-closed)",
                    to_state.value,
                    record.execution_id,
                )
        self._publish_state_event(record, to_state, error=error)
        if to_state.is_terminal:
            self._last_completion_at = time.time()
            record.outcome = TaskOutcome(
                execution_id=record.execution_id,
                state=to_state,
                result=result if to_state is TaskExecutionState.SUCCEEDED else None,
                error=error if to_state in ERROR_BEARING_STATES else "",
                attempts=record.attempts,
            )
            record.done.set()
            # bounded retention: the record enters the eviction order at
            # terminal, waiters already woken; parked waiters hold the
            # object itself, so eviction never strands one
            self._finished_order.append(record.execution_id)
            while len(self._finished_order) > self._max_retained_records:
                evicted_id = self._finished_order.popleft()
                if self._records.pop(evicted_id, None) is not None:
                    LOG.debug("evicted terminal execution record %s (retention)", evicted_id)
        return True

    def _publish_state_event(
        self, record: _Execution, state: TaskExecutionState, *, error: str = ""
    ) -> None:
        """Emit the state's TaskExecution* event on the bus (14).

        The family defines no Rejected or CancelRequested events: the
        rejection verdict rides the submission response (7.3), and
        CANCEL_REQUESTED is a checkpoint on the way to the terminal
        event, observable via :meth:`get_status`. Events carry the
        execution's identity fields — never payloads or credentials.
        """
        ids: _EventIdentity = {
            "execution_id": record.execution_id,
            "plugin_id": record.request.plugin_id,
            "task_id": record.request.task_id,
            "account_id": record.request.account_id or "",
            "correlation_id": record.request.correlation_id or "",
        }
        event: Event | None = None
        if state is TaskExecutionState.SUBMITTED:
            event = TaskExecutionSubmitted(**ids)
        elif state is TaskExecutionState.QUEUED:
            event = TaskExecutionQueued(**ids)
        elif state is TaskExecutionState.RUNNING:
            event = TaskExecutionStarted(**ids)
        elif state is TaskExecutionState.SUCCEEDED:
            duration_ms = 0.0
            if record.started_monotonic is not None:
                duration_ms = (time.monotonic() - record.started_monotonic) * 1000.0
            event = TaskExecutionSucceeded(**ids, duration_ms=duration_ms)
        elif state is TaskExecutionState.FAILED:
            event = TaskExecutionFailed(**ids, error=error)
        elif state is TaskExecutionState.CANCELLED:
            event = TaskExecutionCancelled(**ids)
        elif state is TaskExecutionState.TIMED_OUT:
            event = TaskExecutionTimedOut(**ids)
        elif state is TaskExecutionState.INTERRUPTED:
            event = TaskExecutionInterrupted(**ids)
        if event is not None:
            self._last_event_at = time.time()
            try:
                self._bus.publish_nowait(event)
            except Exception:
                # the one choke point every caller shares (review
                # 2026-12-04): a publication failure must never strand
                # a transition — the state stands, the outcome and the
                # waiters' wake survive it, because the event is
                # diagnostic and the outcome is the contract
                LOG.exception("task execution event publication failed for %s", record.execution_id)
