"""TaskScheduler — admission, pacing, and the terminal trail for outbound work.

The outbound wire's dispatch authority is the Task Runtime (the stage-6
handover): this scheduler admits, orders, and paces; the runner executes.
The pipeline is unchanged in shape:

    submit() -> per-account priority heap (admission + ordering)
             -> admission chain: ONE runner wire execution per account
             -> limiter.acquire(action, account, plugin, priority)
             -> sender(task)                       [AccountManager.send_hook]
             -> audit record + task history        [terminal transition]

Ported discipline (from the audited ``git show HEAD:core/send_engine.py``):
a token bucket paces the RATE of actions but does not prevent two Discord
requests being IN FLIGHT for one account at the same moment — concurrent
API calls are exactly what flags selfbot accounts. Each account therefore
gets ONE serialized admission chain: a task is popped from that account's
priority heap, submitted to the runner as a wire execution, granted, sent,
and only then does the chain admit the next one. The runner's wire bucket
(concurrency scope "wire", one per account) is the serialization backstop.

Worker model (decision):
  * Admission chains are spawned lazily on the first submit for an account
    and live until the heap drains; strong references are kept so no chain
    is ever GC'd mid-flight.
  * Within one account the heap orders by (priority, submission seq), so a
    HIGH task submitted after a LOW one still runs first.

Cross-account fairness (decision):
  * A shared ``_GrantGate`` orders ENTRY into ``limiter.acquire`` globally by
    (priority, seq): when several accounts have runnable work at once, the
    higher-priority task's acquire starts first and the limiter — whose own
    waiter heap is priority-aware — grants it first. The gate batches
    same-tick arrivals with one ``sleep(0)`` hop before releasing the best
    candidate, which is what lets a late-submitted HIGH task overtake an
    already-registered LOW one. It only sequences the *entry*; the acquires
    themselves run concurrently (per-account pacing stays independent), so
    two accounts still send in parallel.

Failure containment (from ``git show HEAD:core/scheduler.py``): workers
swallow every sender exception into a task failure — the scheduler NEVER
crashes. History-repo and audit failures are likewise isolated (try/except
+ log).

Retry classification (INTEGRATION contract): ``ServerRateLimit`` is
reported to the limiter then retried; ``ConnectionError`` retries;
``FlowBlocked`` and everything else fail immediately with the reason.
Timeouts — budget expiry (``asyncio.TimeoutError`` from the outer
``wait_for``) AND sender-internal ``TimeoutError`` alike — are TERMINAL
(status "timed_out", never auto-retried): a timed-out sender may already
have the request on the wire, and cancelling the wait cannot un-send it,
so an automatic retry would DUPLICATE the message (the primary
anti-flag hazard for a selfbot framework). The two sources are not
distinguishable at the scheduler seam, so the safe default applies to
both (documented decision).
Retries carry NO scheduler delay — they re-enter limiter.acquire immediately; the limiter's cooldown + interval own every delay (pacing is exclusively the limiter's job)
through the ``_sleep`` seam (deterministic tests) and are capped at
``1 + max_retries`` total attempts.
"""

from __future__ import annotations

import asyncio
import heapq
import inspect
import itertools
import math
import re
import time
from collections import deque
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from libzentsuite.core._asyncutil import outer_cancel_pending
from libzentsuite.core.errors import FlowBlocked, SchedulerError, ServerRateLimit
from libzentsuite.core.event_bus import (
    Event,
    EventBus,
    TaskCancelled,
    TaskCompleted,
    TaskFailed,
    TaskQueued,
    TaskStarted,
)
from libzentsuite.core.priority import Priority
from libzentsuite.core.task_runtime.context import TaskCancelledError
from libzentsuite.core.task_runtime.definitions import TaskDefinition, TaskExecutionPolicy
from libzentsuite.core.task_runtime.execution import TaskExecutionState

from .tasks import (
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    STATUS_TIMED_OUT,
    TERMINAL_STATUSES,
    Task,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from libzentsuite.core.task_runtime.context import TaskContext

#: how many finished-task rows/dicts we keep in memory for tasks()/history()
_FINISHED_KEEP = 500

#: actions whose terminal transition is mirrored into the audit trail
_AUDITED_ACTIONS = ("message", "dm", "reaction", "button")

#: LOW-priority anti-starvation age threshold (seconds, monotonic).
#: send_message/send_dm default to Priority.LOW while reactions/buttons
#: submit NORMAL, and the strict (priority, seq) heap would starve LOW
#: indefinitely under sustained reaction load. When the OLDEST queued LOW
#: task for an account has waited longer than this, the lane serves it
#: once every ``_LOW_AGING_POP_INTERVAL`` pops instead of the heap head.
#: NORMAL/HIGH strictness is untouched below that age.
LOW_STARVATION_S = 30.0

#: LOW anti-starvation cadence: an aged LOW task is served at most once
#: every this many heap pops (deterministic bound — a LOW task that has
#: waited > LOW_STARVATION_S is guaranteed a slot within this many pops,
#: while NORMAL/HIGH keep strict priority the rest of the time).
_LOW_AGING_POP_INTERVAL = 8

#: compact an account's heap once stale tuples (tasks that went terminal
#: while queued) exceed this many — lazily-skipped entries otherwise
#: accumulate for the process lifetime on dormant accounts.
_HEAP_STALE_COMPACT_THRESHOLD = 16

#: error kinds that PROVABLY occurred before any wire send. The sender
#: (AccountManager.send_hook) validates account existence, run state,
#: channel cache and DM resolution BEFORE its first client.* call; a
#: TERMINAL failure carrying one of these classes never touched the API,
#: so its outbound audit row is suppressed (phantom rows were read by the
#: pacing checks as real send times). Everything else (including
#: ambiguous kinds like AccessDenied, which Discord answers to a request
#: already on the wire) stays audited — over-auditing only delays the
#: next send; under-auditing paces too fast. ConnectionError and
#: TargetGone are therefore NOT listed: the adapter also raises them
#: AFTER the request reached Discord (HTTP 5xx, button-click timeout,
#: NotFound on send), so they are ambiguous.
_PRE_WIRE_ERROR_KINDS = frozenset(
    {
        "AccountError",  # unknown account (sender pre-flight)
        # send_hook's unknown-target raise is this AccountError SUBCLASS
        # (REST answers 404 by it). The match below is by exact class
        # name, on purpose — see TargetGone — so a pre-wire subclass is
        # listed in its own right: unlisted, a message that never left
        # was written to the outbound trail (PR #48 review, 2026-12-20)
        "AccountNotFound",
        "SchedulerError",  # unsupported action (dispatch table miss)
        "FetchRequired",  # DM target unresolvable from cache (pre-wire)
        "CacheInvalid",  # cache validation failed (pre-wire)
    }
)


#: the runner task id for wire actions (stage 6): one definition per
#: plugin, registered lazily by the scheduler's admission chain
WIRE_TASK_ID = "wire.send"


class _AcquireCancelled(Exception):
    """limiter.acquire raised CancelledError without being cancelled by us.

    Distinguished from a lane-level cancellation via ``Task.cancelled()``
    on the acquire child task (available on every Python we support) —
    this keeps the historical FAILED "acquire was cancelled" outcome for
    engines that cancel themselves, without misclassifying real lane
    teardown.
    """


class _GrantGate:
    """Shared priority turnstile ordering ENTRY into limiter.acquire.

    When several account lanes are runnable at once, each must pass through
    this gate before calling ``limiter.acquire``. Waiters are released in
    (priority, submission seq) order — HIGH before NORMAL before LOW, FIFO
    within a priority — so the limiter's waiters register (and are granted)
    in global priority order.

    Mechanics:
      * ``enter()`` parks the caller on a future pushed onto a heap and
        kicks a release cycle.
      * A release cycle waits one event-loop hop (``sleep(0)``) first: all
        lanes that became runnable in the same tick register before the
        best candidate is chosen, which is what makes late-submitted
        higher-priority tasks overtake already-registered lower ones.
      * Exactly ONE waiter is released per cycle; each released waiter
        re-kicks the gate as it proceeds (``finally``), advancing the chain.
        The gate therefore never serializes the acquires themselves — only
        their starting order — keeping per-account pacing independent.
      * Cancelled waiters are skipped (their futures are done) and their
        ``finally`` still kicks, so a stopping scheduler can never wedge the
        chain.
    """

    def __init__(self) -> None:
        self._heap: list[tuple[int, int, asyncio.Future[None]]] = []  # (priority, seq, future)
        self._cycle_pending = False
        self._cycles: set[asyncio.Task[None]] = set()  # strong refs (create_task GC hazard)

    async def enter(self, priority: int, seq: int) -> None:
        """Wait until it is this (priority, seq) pair's turn to acquire."""
        future = asyncio.get_running_loop().create_future()
        heapq.heappush(self._heap, (int(priority), int(seq), future))
        self._kick()
        try:
            await future
        finally:
            # whether I proceed, get cancelled, or raise: advance the chain
            self._kick()

    def _kick(self) -> None:
        """Ensure a release cycle is scheduled while waiters remain."""
        if self._cycle_pending or not self._heap:
            return
        self._cycle_pending = True
        cycle = asyncio.get_running_loop().create_task(self._release_cycle())
        self._cycles.add(cycle)
        cycle.add_done_callback(self._cycles.discard)

    async def _release_cycle(self) -> None:
        """After one loop hop, release the current best waiter."""
        try:
            await asyncio.sleep(0)  # batch same-tick arrivals first
            self._release_min()
        finally:
            self._cycle_pending = False

    def _release_min(self) -> None:
        """Resolve (once) the highest-priority, oldest pending waiter."""
        while self._heap:
            _, _, future = heapq.heappop(self._heap)
            if not future.done():
                future.set_result(None)
                return


class TaskScheduler:
    """Centralized task queue with one serialized worker lane per account.

    Parameters:
        bus: EventBus for Task* events (publish_nowait, fire-and-forget).
        logger: LogService (``.info(source, message)``) or a stdlib logger.
        limiter: duck-typed RateLimitManager — needs async
            ``acquire(action, account, plugin, priority) -> Grant`` (Grant
            exposing ``wait_s``/``jitter_s``) and sync
            ``report_server_limit(account, action, retry_after, global_)``.
        sender: async callable executing one Task (AccountManager.send_hook).
        audit: optional AuditRecorder; terminal 'message'/'dm' tasks are
            recorded exactly once with their grant wait/jitter.
        default_timeout: sender budget per attempt when submit() omits one.
        # (retry pacing moved to the rate limiter — no scheduler delays)
        history_repo: duck-typed TaskHistoryRepository (async
            add/update/recent); one row per terminal task, best-effort —
            written via ``await`` on the worker/stop paths and via a
            scheduled tail from the sync cancel paths (spec §29: no
            synchronous SQLite anywhere).
        task_runner: the Task Runtime's runner (stage 6) — the wire
            dispatch authority. Late-bindable via ``set_task_runner``
            (the bootstrap constructs the scheduler first); without it
            submit() fails closed.
    """

    def __init__(
        self,
        bus: EventBus,
        logger: Any,
        limiter: Any,
        sender: Callable[[Task], Awaitable[Any]],
        audit: Any = None,
        *,
        default_timeout: float = 30.0,
        retry_backoff: float = 0.5,
        max_backoff: float = 30.0,
        history_repo: Any = None,
        dispatch_guard: Callable[[Task], Awaitable[Any]] | None = None,
        task_runner: Any = None,
    ) -> None:
        for label, value in (
            ("default_timeout", default_timeout),
            # retry_backoff/max_backoff retained for API compat — the
            # scheduler no longer sleeps between retries (limiter paces)
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{label} must be a number of seconds, got {value!r}")
            if not math.isfinite(float(value)) or float(value) < 0:
                raise ValueError(f"{label} must be a finite value >= 0, got {value!r}")
        self._bus = bus
        self._logger = logger
        self._log_service_style = self._detect_log_style(logger)
        self._limiter = limiter
        self._sender = sender
        self._audit = audit
        self._default_timeout = float(default_timeout)
        self._retry_backoff = float(retry_backoff)
        self._max_backoff = float(max_backoff)
        self._history_repo = history_repo
        # the dispatch guard (workspace era): optional duck-typed async
        # ``(task) -> decision`` with ``.allowed`` + optional
        # ``.retry_at``. Consulted BEFORE dispatch and revalidated after
        # the limiter grant; a disallowed task PARKS (still queued) —
        # the guard never fails work and never owns pacing.
        self._guard = dispatch_guard

        self._seq = itertools.count(1)
        self._tasks: dict[int, Task] = {}  # live (queued/running) by id
        self._finished_rows: deque[dict[str, Any]] = deque(maxlen=_FINISHED_KEEP)
        self._finished_tasks: deque[Task] = deque(maxlen=_FINISHED_KEEP)
        self._counts: dict[str, int] = {
            STATUS_COMPLETED: 0,
            STATUS_FAILED: 0,
            STATUS_CANCELLED: 0,
            STATUS_TIMED_OUT: 0,
        }
        self._queues: dict[
            str, list[tuple[int, int, Task]]
        ] = {}  # account -> heap of (prio, id, task)
        # LOW anti-starvation bookkeeping (see LOW_STARVATION_S): queued
        # LOW tasks per account in submission order + pops since a LOW
        # task last ran. The heap itself stays the sole ordering authority.
        self._low_lanes: dict[str, deque[Task]] = {}
        self._pops_since_low: dict[str, int] = {}
        self._tail_refs: set[asyncio.Task[None]] = set()  # strong refs to scheduled finish tails
        self._acquire_refs: set[asyncio.Task[None]] = set()  # strong refs to preemptible acquires
        self._inflight_tails = 0  # finish tails running now (drain barrier)
        self._gate = _GrantGate()
        self._started = False
        self._stopping = False
        # STAGE 6 (the handover): the task runtime owns wire DISPATCH -
        # this scheduler admits (the heaps + the aging rule stay: they
        # are pacing policy) and paces; the runner executes. One
        # admission chain per account replaces the lane worker; the
        # runner's wire bucket (concurrency scope 'wire') is the
        # serialization backstop. task_runner may arrive late
        # (set_task_runner, the bootstrap's W4 precedent).
        self._runner = task_runner
        self._wire_defs: dict[str, TaskDefinition] = {}  # plugin -> wire def
        self._admitted: dict[str, int] = {}  # account -> live chains
        self._bridges: dict[str, set[asyncio.Task[None]]] = {}  # account -> chains
        self._execution_of: dict[int, str] = {}  # task id -> execution id
        # FINAL-PHASE (G2/R3): submit-depth observability + soft pressure
        # (NO cap — admission control was evidence-rejected: every producer
        # is an ack-awaiting sequential loop, structurally bounded by the
        # 30s task-ack timeout cancel).
        self._depth_hwm = 0
        self._wait_samples: deque[float] = deque(maxlen=_FINISHED_KEEP)
        self._last_pressure_warn = 0.0
        self._stopped = False
        self._stop_failed = False  # stop owner died mid-teardown: faulted gate
        self._stop_latch: asyncio.Future[None] | None = None  # single-flight stop
        self._sweeping = False  # estop barrier: lanes must not start new sends

    # ----------------------------------------------------------- lifecycle
    @staticmethod
    def _detect_log_style(logger: Any) -> bool:
        """True when logger.info's first parameter is the source (LogService)."""
        info = getattr(logger, "info", None)
        if info is None:
            return False
        try:
            params = list(inspect.signature(info).parameters)
        except (TypeError, ValueError):
            return False
        return bool(params) and params[0] == "source"

    def _log(self, severity: str, source: str, message: str) -> None:
        """Log through either LogService(source, msg) or stdlib logger(msg)."""
        method = getattr(self._logger, severity, None)
        if method is None:
            return
        try:
            if self._log_service_style:
                method(source, message)
            else:
                method("%s: %s", source, message)
        except Exception:  # logging must never break the pipeline
            pass

    async def restore_sequence(self) -> int:
        """Continue task ids AFTER the highest one already in the history.

        Ids used to restart at 1 on every boot and collided with rows of
        earlier runs: the UNIQUE failure was swallowed, so a restarted
        process silently archived NONE of its tasks. Call once at boot
        (before :meth:`start`); returns the next id that will be issued.

        When the high-water mark CANNOT be read, the floor is seeded from
        the wall clock (epoch seconds): a session counter can never reach
        it, so the new ids cannot collide with any row an earlier run
        could have written (restarting at 1 made every add fail its
        UNIQUE constraint for the whole session).
        """
        floor = max(self._tasks, default=0)
        if self._history_repo is not None:
            try:
                floor = max(floor, int(await self._history_repo.max_id()))
            except Exception as exc:
                floor = max(floor, int(time.time()))
                self._log(
                    "warning",
                    "scheduler",
                    f"could not read task history high-water mark "
                    f"({type(exc).__name__}: {exc}); ids seeded from "
                    f"the epoch offset {floor} (collision-proof)",
                )
        self._seq = itertools.count(floor + 1)
        return floor + 1

    def start(self) -> None:
        """Mark the scheduler ready (idempotent; RE-ARMS after stop()).

        Lanes are spawned lazily per account on first submit, so there is no
        central loop to launch here. Re-arming after stop() is the resume
        path for the global emergency stop: stop() already drove every task
        to a terminal state and reaped every lane, so a fresh arm starts
        from clean state (finished-task history is preserved). Attempts,
        counters and audit state are per-task — nothing stale carries over.
        """
        if self._stopping:
            raise SchedulerError("scheduler is stopping; wait for stop() to finish")
        self._stopped = False
        self._stop_failed = False  # explicit re-arm retires a faulted stop
        latch = self._stop_latch
        if latch is not None and latch.done():
            latch.exception()  # retrieve: no GC 'never retrieved' warning
        self._stop_latch = None  # a fresh arm retires any completed latch
        self._sweeping = False
        self._started = True

    @property
    def halted(self) -> bool:
        """The dispatch barrier: an estop sweep in flight, a faulted
        stop, or a stopped scheduler — no new send may start.

        The workspace dispatch guard's framework-safety fact reads this
        (policy check 1: fail closed, always first) — the guard's own
        ``scheduler_halted`` parameter was wired nowhere before (audit
        M3, 2026-12-09), so the check was reachable only from tests."""
        return self._sweeping or self._stop_failed or self._stopped

    def set_dispatch_guard(self, guard: Callable[[Task], Awaitable[Any]] | None) -> None:
        """Attach/replace/clear the dispatch guard (the workspace gate).

        Late-binding on purpose: bootstrap wires the policy engine after
        the account manager exists. The guard is duck-typed and never
        imported from libzentsuite.core.workspace — the scheduler stays generic.
        """
        self._guard = guard

    async def _guard_decision(self, task: Task) -> Any | None:
        """One guard evaluation; None means 'no opinion' (absent guard,
        or the guard itself errored — logged loudly, treated as allowed:
        a broken policy engine must not wedge every dispatch, and the
        limiter still gates the clock afterwards either way)."""
        if self._guard is None:
            return None
        try:
            return await self._guard(task)
        except Exception:
            self._log(
                "warning",
                "workspace",
                f"dispatch guard error for task={task.id} account={task.account} (fail-open)",
            )
            return None

    async def _await_guard(self, task: Task) -> None:
        """Dispatch gate: park the task — still QUEUED — until the guard
        allows dispatch. ``retry_at`` (epoch) bounds each park slice;
        cancels, stops and sweeps preempt the park, and the caller's
        checkpoint finishes the task."""
        if self._guard is None:
            return
        while True:
            decision = await self._guard_decision(task)
            if decision is None or getattr(decision, "allowed", True):
                return
            retry_at = getattr(decision, "retry_at", None)
            delay = 0.25
            if isinstance(retry_at, (int, float)):
                delay = max(0.05, min(float(retry_at) - time.time(), 5.0))
            await asyncio.sleep(delay)
            if (
                task.cancelled
                or self._sweeping
                or task.status not in (STATUS_QUEUED, STATUS_RUNNING)
            ):
                return

    async def stop(self, *, drain: bool = True, timeout: float = 10.0) -> None:
        """Stop the scheduler (idempotent).

        drain=True  waits (bounded by ``timeout``) for queued+running tasks
                    to finish normally, then tears the lanes down.
        drain=False cancels everything immediately: every live task gets a
                    terminal 'cancelled' status + TaskCancelled event and
                    every lane task is cancelled.

        Tasks still alive when a drain times out are cancelled as well —
        stop() never hangs and never leaves a task non-terminal.

        Single-flight: concurrent callers JOIN the in-flight stop instead of
        running overlapping teardowns. Without this, a drain=True stop that
        finishes can be followed by a still-running drain=False stop (e.g.
        estop racing shutdown) re-cancelling tasks submitted to a scheduler
        that start() had already re-armed.

        Failed stops (owner cancelled/died mid-teardown): the teardown is
        aborted BOUNDED — lanes are cancelled and reaped, every still-live
        task is driven terminal 'cancelled', and in-flight finish tails are
        joined — but the scheduler is left FAULTED, not stopped: submit()
        keeps rejecting until a retry stop() completes the teardown or
        start() explicitly re-arms. Without the fault gate a failed estop
        silently re-opened submissions and a respawned lane drained the
        very tasks the estop was cancelling.
        """
        if self._stopped:
            return
        if self._stop_latch is not None:
            failed = self._stop_latch.done() and self._stop_latch.exception() is not None
            if not failed:
                # a stop is already in flight: join it (shielded — cancelling
                # THIS caller must never cancel the underlying teardown). A
                # FAILED latch (owner was cancelled) falls through so this call
                # retries the teardown instead of re-raising the old failure.
                in_flight = self._stop_latch  # local ref: the owner nulls the
                try:  # field
                    # wait_for (not bare wait) so the shield wrapper itself is
                    # awaited: an owner failure surfaces HERE and its exception
                    # is retrieved, never leaked to the gc warning hook
                    await asyncio.wait_for(asyncio.shield(in_flight), timeout=30.0)
                except TimeoutError:
                    # 30s join budget exhausted while the owner still drains:
                    # returning "success" here would let the caller close the
                    # database under a live teardown — fail loudly instead
                    raise SchedulerError(
                        "scheduler stop still in flight after 30s join budget"
                    ) from None
                return
            self._stop_latch.exception()  # mark retrieved: replaced below
        latch = asyncio.get_running_loop().create_future()
        self._stop_latch = latch
        self._stopping = True
        completed = False
        try:
            if drain:
                try:
                    budget = max(0.0, float(timeout))
                except (TypeError, ValueError):
                    budget = 10.0
                deadline = time.monotonic() + budget
                # drain BOTH the live tasks and their in-flight finish tails:
                # _apply_terminal removes the task from _tasks BEFORE the
                # awaited history write lands, so stopping at "no tasks" would
                # cancel the lane mid-write and silently drop the row
                while (self._tasks or self._inflight_tails) and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
            # ESTOP BARRIER: from here on, no lane may start a new send. The
            # per-task sweep below awaits repo writes; without this flag a
            # lane whose current task finished would pop the next QUEUED task
            # and drive it through gate/acquire/sender DURING the sweep —
            # outbound traffic after "halted" was reported.
            self._sweeping = True
            # join in-flight finish tails (estop AND drain-timeout path): a
            # lane cancelled while its task's history write is awaited would
            # silently drop the row AND the terminal event. On a clean drain
            # this is a no-op (the drain loop above already waited for
            # _inflight_tails); only a drain that hit its timeout arrives
            # here with tails still in flight.
            barrier = time.monotonic() + 1.0
            while self._inflight_tails and time.monotonic() < barrier:
                await asyncio.sleep(0.005)
            for task in list(self._tasks.values()):
                await self._finish(task, STATUS_CANCELLED)
                execution_id = self._execution_of.get(task.id)
                if execution_id is not None:
                    # force the wire EXECUTION too (review round): the shim
                    # is terminal, but a sender blocked under timeout=0
                    # holds the account's wire permit — the old lane's
                    # estop force must survive the handover
                    self._runner.cancel(execution_id, force=True)
            for bridge in self._live_bridges():
                if not bridge.done():
                    bridge.cancel()
            live = self._live_bridges()
            if live:
                # bounded: a chain whose finish tail parks on a stuck DB
                # write must not hang stop() forever ("stop() never
                # hangs" contract); the tails below are joined bounded
                _, stuck = await asyncio.wait(live, timeout=5.0)
                for bridge in stuck:
                    label = bridge.get_name() if hasattr(bridge, "get_name") else repr(bridge)
                    self._log(
                        "warning",
                        "scheduler",
                        f"admission chain {label} did not settle within 5s of stop",
                    )
            # join every pending finish tail (sync-cancel, lane and sweep
            # tails alike; bounded — each tail is at most one awaited
            # repo.add) so their history rows land BEFORE the caller
            # proceeds to database.close()
            pending_tails = [t for t in list(self._tail_refs) if not t.done()]
            if pending_tails:
                await asyncio.wait(pending_tails, timeout=5.0)
            completed = True
        except asyncio.CancelledError:
            # the owner was cancelled mid-teardown: still tear the lanes down
            # (bounded, shielded) so nothing keeps sending, but do NOT mark
            # the scheduler stopped — a later stop() must be able to retry
            if not latch.done():
                latch.set_exception(SchedulerError("scheduler stop was cancelled mid-teardown"))
            await self._abort_stop()
            raise
        except BaseException as exc:
            # an unexpected owner failure must not strand a PENDING latch:
            # joiners would park on it for their whole 30s budget while the
            # teardown is dead. Fail the latch so the next stop() retries.
            if not latch.done():
                latch.set_exception(exc)
            await self._abort_stop()
            raise
        finally:
            self._sweeping = False
            if completed:
                # full teardown done: idempotent fast-path from now on
                self._stopped = True
                self._stop_failed = False  # a retry stop healed the fault
            self._stopping = False
            self._stop_latch = None if completed else latch
            if completed and not latch.done():
                latch.set_result(None)

    async def _abort_stop(self) -> None:
        """Bounded teardown for a stop() owner that died mid-way.

        The stop faulted: raise the estop barrier (no new sends may start
        while the abort runs), cancel + reap the lanes, drive every
        still-live task terminal 'cancelled' (the documented contract
        "stop() never leaves a task non-terminal" must survive an owner
        cancel; the terminal mutation itself is synchronous, so this
        cannot hang), then bounded-join the finish tails — a tail the
        dead sweep had already promised must still land its history row,
        audit record and terminal event (torn-tail repair). The scheduler
        stays FAULTED (``_stop_failed``): submit() keeps rejecting until
        a retry stop() or an explicit start() re-arms.
        """
        self._stop_failed = True
        self._sweeping = True  # chains must not start new sends mid-abort
        for bridge in self._live_bridges():
            if not bridge.done():
                bridge.cancel()
        try:
            live = [asyncio.shield(t) for t in self._live_bridges()]
            if live:
                await asyncio.wait(live, timeout=2.0)
        except Exception:
            pass
        for task in list(self._tasks.values()):
            row = self._apply_terminal(task, STATUS_CANCELLED)
            if row is not None:
                self._spawn_finish_tail(task, STATUS_CANCELLED, row)
            execution_id = self._execution_of.get(task.id)
            if execution_id is not None:
                # same force as stop()'s sweep (review round)
                self._runner.cancel(execution_id, force=True)
        pending_tails = [t for t in list(self._tail_refs) if not t.done()]
        if pending_tails:
            await asyncio.wait(pending_tails, timeout=5.0)

    async def cleanup_account(self, account: str) -> None:
        """Tear down ONE account's dispatch bookkeeping (called on removal).

        Cancels + reaps the account's admission chains and drops the
        account's queue entries so a removed account leaves nothing behind
        (isolation audit K1: this method previously did not exist and the
        account manager's tolerant ``getattr`` call silently no-oped,
        leaking a parked worker task plus dict entries per removed account
        for the rest of the process lifetime).

        Idempotent; safe when the account never submitted a task. Other
        accounts' lanes and the global scheduler are untouched — the global
        ``stop()`` remains the process-wide teardown. Callers should
        ``cancel_matching(account=...)`` first so no live task is dropped
        mid-flight.
        """
        self._queues.pop(account, None)
        self._low_lanes.pop(account, None)
        self._pops_since_low.pop(account, None)
        bridges = self._bridges.pop(account, set())
        live = [t for t in bridges if not t.done()]
        if not live:
            return
        for bridge in live:
            bridge.cancel()
        # pragma: no cover - reap is best-effort
        with suppress(Exception):
            await asyncio.wait(live, timeout=2.0)

    # ------------------------------------------------------------- submit
    def submit(
        self,
        account: str,
        plugin: str,
        action: str,
        *,
        channel_id: int | None = None,
        user_id: int | None = None,
        content: str | None = None,
        message_id: int | None = None,
        target_channel_id: int | None = None,
        priority: Priority = Priority.NORMAL,
        name: str | None = None,
        timeout: float | None = None,
        retries: int = 0,
        profile: str = "",
        correlation_id: str = "",
    ) -> Task:
        """Validate, queue and publish one task; returns the live Task.

        Raises SchedulerError when the scheduler is stopped/stopping or any
        argument is invalid (human-readable message per ground rules).
        """
        if self._stopped or self._stopping:
            raise SchedulerError("scheduler is stopped; new tasks are rejected")
        if self._stop_failed:
            raise SchedulerError(
                "scheduler stop was interrupted; new tasks are rejected until "
                "a retry stop() completes or start() re-arms the scheduler"
            )
        for label, value in (("account", account), ("plugin", plugin), ("action", action)):
            if not isinstance(value, str) or not value.strip():
                raise SchedulerError(f"task {label} must be a non-empty string, got {value!r}")
        if content is not None and not isinstance(content, str):
            raise SchedulerError(f"content must be a string or None, got {type(content).__name__}")
        for label, raw in (
            ("channel_id", channel_id),
            ("user_id", user_id),
            ("message_id", message_id),
            ("target_channel_id", target_channel_id),
        ):
            if raw is None:
                continue
            if isinstance(raw, bool) or not isinstance(raw, int):
                raise SchedulerError(f"task {label} must be an int or None, got {raw!r}")
        if name is not None and not isinstance(name, str):
            raise SchedulerError(f"task name must be a string or None, got {name!r}")
        try:
            prio = Priority.coerce(priority)
        except ValueError as exc:
            raise SchedulerError(f"invalid priority: {exc}") from exc
        if timeout is None:
            timeout_s = self._default_timeout
        else:
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                raise SchedulerError(
                    f"timeout must be a number of seconds or None, got {timeout!r}"
                )
            timeout_s = float(timeout)
            if not math.isfinite(timeout_s) or timeout_s < 0:
                raise SchedulerError(
                    f"timeout must be a finite value >= 0 seconds, got {timeout!r}"
                )
        if isinstance(retries, bool) or not isinstance(retries, int):
            raise SchedulerError(f"retries must be an int >= 0, got {retries!r}")
        if retries < 0:
            raise SchedulerError(f"retries must be >= 0, got {retries!r}")

        task = Task(
            id=next(self._seq),
            name=(
                name.strip()
                if isinstance(name, str) and name.strip()
                else f"{plugin.strip()}:{action.strip()}"
            ),
            account=account.strip(),
            plugin=plugin.strip(),
            action=action.strip(),
            channel_id=channel_id,
            user_id=user_id,
            content=content,
            message_id=message_id,
            target_channel_id=target_channel_id,
            priority=int(prio),
            timeout_s=timeout_s,
            max_retries=retries,
            profile=profile if isinstance(profile, str) else "",
            correlation_id=correlation_id if isinstance(correlation_id, str) else "",
        )
        try:
            self._ensure_lane(task.account)  # validates a running loop FIRST:
        except Exception:  # a failed submit must not leave a ghost task
            raise  # queued behind a lane that will never be spawned
        self._tasks[task.id] = task
        heap = self._queues.setdefault(task.account, [])
        heapq.heappush(heap, (int(task.priority), task.id, task))
        if task.priority == Priority.LOW.value:
            self._low_lanes.setdefault(task.account, deque()).append(task)
        # G2: depth HWM must be stamped on ADMISSION too — pressure() is
        # polled, and a burst that fully drains between polls used to be
        # invisible in the high-water mark.
        self._depth_hwm = max(
            self._depth_hwm,
            sum(1 for t in self._tasks.values() if t.status == STATUS_QUEUED),
        )
        self._log(
            "info",
            "scheduler",
            f"queued task {task.id} ({task.name}) account={task.account!r} "
            f"priority={prio.name} retries={task.max_retries}",
        )
        self._emit(
            TaskQueued(
                account=task.account, task_id=task.id, plugin=task.plugin, action=task.action
            )
        )
        return task

    def set_task_runner(self, runner: Any) -> None:
        """Late-bind the Task Runtime (stage 6, the W4 precedent: the
        bootstrap constructs the scheduler before the runner — the
        bind lands right after the runner exists, before start()).
        Without a runner the scheduler is inert: submit() fails closed
        (an unwired wire path must never queue work silently)."""
        self._runner = runner

    def _ensure_lane(self, account: str) -> None:
        """Admit this account's heap head when no admission chain is
        live (the lane spawn's replacement, stage 6): ONE runner
        execution per account at a time — the chain admits the next
        head when the outcome lands, the runner's wire bucket is the
        serialization backstop."""
        if self._admitted.get(account, 0) > 0:
            return
        if self._runner is None:
            raise SchedulerError("the task runtime is not wired: the scheduler cannot dispatch")
        if self._sweeping or self._stopping or self._stopped:
            return  # the estop barrier: no new admissions (the lane's rule)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError as exc:  # pragma: no cover - sync-context misuse
            raise SchedulerError(
                "submit() must be called from a running event loop "
                "(the scheduler drives its admissions with asyncio tasks)"
            ) from exc
        # claim the slot BEFORE the task exists: a second submit in the
        # same tick must find it taken (the lane's spawn was equally
        # synchronous about the "a lane exists" fact)
        self._admitted[account] = self._admitted.get(account, 0) + 1
        bridge = loop.create_task(self._admission_cycle(account), name=f"scheduler-admit-{account}")
        group = self._bridges.setdefault(account, set())
        group.add(bridge)  # strong ref: a chain is never GC'd mid-flight

        def _reap(done: asyncio.Task[None], group: set[asyncio.Task[None]] = group) -> None:
            # ALL release bookkeeping lives HERE, not in the coroutine's
            # finally: a bridge cancelled BEFORE its coroutine first runs
            # never executes the finally (review round) — the account's
            # slot would wedge at 1 forever, silently refusing every
            # later submit. A done-callback runs no matter how the task
            # ended, including never having started.
            group.discard(done)
            if not group:
                self._bridges.pop(account, None)
            remaining = self._admitted.get(account, 0) - 1
            if remaining > 0:
                self._admitted[account] = remaining
            else:
                self._admitted.pop(account, None)
            # work that arrived while this chain drained: admit it (the
            # lane's event-wake semantics — the heap is re-checked after
            # the count drops, so no submission is stranded)
            if (
                self._queues.get(account)
                and self._runner is not None
                and not self._sweeping
                and not self._stopping
                and not self._stopped
            ):
                self._ensure_lane(account)

        bridge.add_done_callback(_reap)

    async def _admission_cycle(self, account: str) -> None:
        """One account's admission chain (the lane worker's
        replacement): pop the heap head — the LOW anti-starvation rule
        rides the pop, unchanged — submit it to the runner as a wire
        execution, await the outcome, admit the next head. The
        per-account serialization is the chain itself (one live
        execution at a time), exactly the lane's model. The account's
        chain slot is claimed at spawn time (``_ensure_lane``) and
        released by the bridge's done-callback — the callback runs for
        every task ending, including one cancelled before it started."""
        try:
            while True:
                heap = self._queues.get(account)
                if not heap or self._sweeping:
                    return  # drained (or the estop barrier holds)
                task = self._pop_next(account, heap)
                if task.status != STATUS_QUEUED or task.cancelled:
                    continue  # cancelled while queued: already terminal
                try:
                    await self._admit_one(account, task)
                except asyncio.CancelledError:
                    # the account teardown or stop() cancelled the chain:
                    # the task in hand lands cancelled (the lane's rule)
                    with suppress(Exception):
                        await self._finish(task, STATUS_CANCELLED)
                    raise
                except Exception as exc:
                    # the chain must never die (the lane's containment):
                    # the stranded task reaches terminal, the next head runs
                    detail = f"{type(exc).__name__}: {exc}"
                    self._log(
                        "error",
                        "scheduler",
                        f"admission chain {account!r} error on task {task.id}"
                        f" (contained): {detail}",
                    )
                    with suppress(Exception):
                        await self._finish(task, STATUS_FAILED, error=detail)
        finally:
            # the slot release and the re-arm live in the bridge's
            # done-callback (_reap) — the single owner of the lifecycle
            pass

    async def _admit_one(self, account: str, task: Task) -> None:
        """Submit one popped task to the runner as a wire execution and
        await its outcome. The callable (``_wire_execute``) drives the
        task's own attempt loop — guard, gate, acquire, sender,
        classification — unchanged; the shim reaches terminal inside
        it, so the outcome needs no translation here."""
        self._wire_definition(task.plugin)  # lazy registration, cached
        submission = await self._runner.submit(
            task.plugin,
            WIRE_TASK_ID,
            account_id=account,
            payload={"scheduler_task_id": task.id, "action": task.action},
            # scale translation at the seam: the scheduler's Priority
            # is lower-value-first (HIGH=0 ... LOW=2 — the account
            # heap, the grant gate, the limiter's waiters), while the
            # runner's queue hint is higher-value-first. Untranslated,
            # a LOW send outranked every HIGH one in the runner's
            # dispatch queue — the facade's urgency inverted at the
            # wire (audit M3, 2026-12-09).
            priority=-int(task.priority),
            requested_by="scheduler",
            correlation_id=task.correlation_id or None,
        )
        if submission.status is TaskExecutionState.REJECTED:
            # TaskSubmission carries no reason (7.3: the verdict rides the
            # response); the runner's log holds the detail
            await self._finish(
                task, STATUS_FAILED, error="the task runtime refused the wire execution"
            )
            return
        execution_id = submission.execution_id
        self._execution_of[task.id] = execution_id
        try:
            outcome = await self._runner.wait(execution_id)
        except asyncio.CancelledError:
            # the chain itself is torn down (stop/account cleanup): the
            # execution follows NOW and by force — the shim lands
            # CANCELLED via the cycle's handler and a sender blocked
            # under timeout=0 must not hold the wire permit
            self._runner.cancel(execution_id, force=True)
            raise
        finally:
            self._execution_of.pop(task.id, None)
        # the runner absorbs the callable's failures into the execution's
        # outcome — the lane's worker-error containment moved HERE: a
        # shim the callable left non-terminal must still land terminal
        if not task.is_terminal:
            if outcome.state is TaskExecutionState.FAILED:
                await self._finish(task, STATUS_FAILED, error=outcome.error)
            elif outcome.state is TaskExecutionState.TIMED_OUT:
                await self._finish(task, STATUS_TIMED_OUT, error=outcome.error)
            elif outcome.state in (TaskExecutionState.CANCELLED, TaskExecutionState.INTERRUPTED):
                await self._finish(task, STATUS_CANCELLED)

    def _wire_definition(self, plugin: str) -> TaskDefinition:
        """The plugin's wire definition (lazy, cached, LIFECYCLE-CHECKED):
        wire-scoped, one lane per account, the account REQUIRED (a send
        without an account is not a send). The cache is verified on
        every admission, because the definition's registry lifecycle is
        not the scheduler's own: a plugin unload DEACTIVATES it with
        everything else under the key, and the plugin's reload
        re-registers its own tasks, never ours (review round: without
        the re-registration every later send for that plugin was
        REJECTED). A foreign task holding the key — a plugin shadowing
        the wire id — fails LOUD: the chain contains it as a task
        failure, never the runner's silent callable substitution."""
        definition = self._wire_defs.get(plugin)
        if definition is not None:
            active = self._runner.resolve_definition(plugin, WIRE_TASK_ID)
            if active is definition:
                return definition
            if active is not None:
                raise SchedulerError(
                    f"task id {WIRE_TASK_ID!r} of plugin {plugin!r} is held by a"
                    " plugin-declared definition - a plugin may not shadow"
                    " the wire lane"
                )
            # deactivated by the plugin's lifecycle: re-activate ours
            self._runner.register_framework_definition(definition)
            return definition
        # first (or forgotten) construction: check for a foreign holder
        # BEFORE registering - the clear failure names the shadow, not
        # the registry's generic duplicate text
        if self._runner.resolve_definition(plugin, WIRE_TASK_ID) is not None:
            raise SchedulerError(
                f"task id {WIRE_TASK_ID!r} of plugin {plugin!r} is held by a"
                " plugin-declared definition - a plugin may not shadow"
                " the wire lane"
            )
        definition = TaskDefinition(
            id=WIRE_TASK_ID,
            name="Wire send",
            callable=self._wire_execute,
            plugin_id=plugin,
            execution_policy=TaskExecutionPolicy(
                concurrency_scope="wire",
                max_concurrency=1,
                requires_account=True,
                # the limiter is the send authority (the pacing invariant);
                # the runner's caps bound plugin-declared work, not the wire
                exempt_from_runner_bounds=True,
                # NO runner-level deadline: the shim's own timeout governs
                # the sender (timeout=0 means unbounded, deliberately), and
                # a policy deadline would cancel a legitimate 429 cooldown
                # park — pacing is the limiter's, never the runner's
                timeout=None,
            ),
        )
        self._runner.register_framework_definition(definition)
        self._wire_defs[plugin] = definition
        return definition

    def _live_bridges(self) -> list[asyncio.Task[None]]:
        """Every live admission chain, flattened (stop/abort teardown)."""
        return [t for group in self._bridges.values() for t in group if not t.done()]

    async def _wire_execute(self, ctx: TaskContext, payload: Mapping[str, Any]) -> Any:
        """One wire action AS a runner execution (stage 6): the task's
        own attempt loop runs unchanged — the scheduler's worker body
        is the callable's body. The runner contributes the queue slot,
        the cancellation token, the execution trail, and its drain;
        the shim's checkpoints and the acquire's preemption machinery
        observe the cancel flags exactly as they did in the lane."""
        task = self._tasks.get(int(payload.get("scheduler_task_id", 0) or 0))
        if task is None or task.status not in (STATUS_QUEUED, STATUS_RUNNING):
            return None  # cancelled while queued: the shim is already terminal
        if task.account != (ctx.account_id or "") or task.plugin != ctx.plugin_id:
            # the wire id is registered under the PLUGIN's key, so a
            # submission through the plugin's own task facade could name
            # any task id it likes (review round): the payload must claim
            # a task THIS execution owns - the account and plugin are the
            # runner-pinned identity, never the payload's say-so. Refuse
            # loudly: never run another account's send under this
            # execution's wire permit.
            raise RuntimeError(
                f"wire execution {ctx.execution_id} does not own task {task.id}"
                f" (task is {task.account!r}/{task.plugin!r}, the execution is"
                f" {ctx.account_id!r}/{ctx.plugin_id!r})"
            )
        ctx.cancellation.raise_if_requested()  # the token checkpoint
        try:
            await self._run_task(task)
        except TaskCancelledError:
            # the runner's cooperative cancellation: the shim lands
            # cancelled, the runner records CANCELLED (the lane's
            # cancel semantics, driven by the token instead)
            with suppress(Exception):
                await self._finish(task, STATUS_CANCELLED)
            raise
        except asyncio.CancelledError:
            # the runner's hard teardown: same landing
            with suppress(Exception):
                await self._finish(task, STATUS_CANCELLED)
            raise
        if task.status == STATUS_CANCELLED:
            # the shim landed CANCELLED inside its own attempt loop (an
            # operator cancel observed at the checkpoints): mirror it -
            # the execution's trail must agree with the shim
            raise TaskCancelledError("the wire task was cancelled")
        if task.status in (STATUS_FAILED, STATUS_TIMED_OUT):
            # same mirroring for the shim's own terminal landings: the
            # runner records FAILED carrying the shim's explanation
            raise RuntimeError(task.error or f"the wire task ended {task.status}")
        return None

    # ------------------------------------------------------------- cancel
    def _flag_cancel(self, task: Task) -> None:
        """Flag a live task cancelled and PREEMPT any parked acquire.

        Setting ``cancel_event`` matters when the lane is parked inside
        ``limiter.acquire`` (429 cooldowns park for up to MAX_INTERVAL =
        86400s): without the wake the flag is only observed after the
        grant, wedging every later task for that account. The raced
        acquire is aborted by the lane, and the engine prunes the
        cancelled waiter and wakes its successors.
        """
        task.cancelled = True
        event = task.cancel_event
        if event is not None:
            event.set()

    def cancel(self, task_id: int) -> bool:
        """Cancel one task by id.

        ``queued`` tasks cancel immediately (no sender call) and emit
        TaskCancelled — including one still parked inside
        ``limiter.acquire``, whose acquire is preempted so the lane
        moves on without waiting out the cooldown; ``running`` tasks set
        the cooperative flag (plus the same preemption event) and the
        worker aborts at its next checkpoint (immediately if parked in
        the acquire, otherwise after the sender returns), finishing the
        task as cancelled.

        Returns:
            False for unknown or already-terminal tasks.
        """
        task = self._tasks.get(task_id)
        if task is None:
            return False
        if task.status == STATUS_QUEUED:
            self._flag_cancel(task)
            self._finish_sync(task, STATUS_CANCELLED)
            return True
        if task.status == STATUS_RUNNING:
            self._flag_cancel(task)  # caught at the next checkpoint
            return True
        return False

    async def forget_account(self, account: str) -> int:
        """Compat alias for cleanup_account (phase-3 name). See K1."""
        await self.cleanup_account(account)
        return 0

    def cancel_matching(
        self,
        *,
        account: str | None = None,
        plugin: str | None = None,
        action: str | None = None,
        profile: str | None = None,
    ) -> int:
        """Cancel every live task matching ALL given filters.

        Counts both immediate (queued) and cooperative (running) cancels.
        No filters cancels every live task; ``profile`` scopes the cancel
        to one profile's work (P4: one profile's estop never touches
        another profile's tasks; profile=None means every profile).
        """
        count = 0
        for task in list(self._tasks.values()):
            if account is not None and task.account != account:
                continue
            if plugin is not None and task.plugin != plugin:
                continue
            if profile is not None and task.profile != profile:
                continue
            if action is not None and task.action != action:
                continue
            if task.status == STATUS_QUEUED:
                self._flag_cancel(task)
                self._finish_sync(task, STATUS_CANCELLED)
            elif task.status == STATUS_RUNNING:
                self._flag_cancel(task)
                # checkpoint catches the flag (no backoff sleeps remain)
            else:
                continue
            count += 1
        return count

    # ------------------------------------------------------------ queries
    def get(self, task_id: int) -> Task | None:
        """The Task object for task_id (live first, then recently finished)."""
        task = self._tasks.get(task_id)
        if task is not None:
            return task
        for finished in reversed(self._finished_tasks):
            if finished.id == task_id:
                return finished
        return None

    def tasks(
        self, *, status: str | None = None, account: str | None = None
    ) -> list[dict[str, Any]]:
        """Live queued/running tasks plus recently finished ones, newest last."""
        rows: list[dict[str, Any]] = [
            t.as_dict() for t in sorted(self._tasks.values(), key=lambda t: t.id)
        ]
        rows.extend(self._finished_rows)
        if status is not None:
            rows = [r for r in rows if r.get("status") == status]
        if account is not None:
            rows = [r for r in rows if r.get("account") == account]
        return rows

    async def history(self, limit: int = 50, account: str | None = None) -> list[dict[str, Any]]:
        """Finished tasks, newest last — repo-backed (awaited), else the
        in-memory tail."""
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 50
        if self._history_repo is not None:
            try:
                return list(await self._history_repo.recent(limit, account))
            except Exception:
                self._log(
                    "warning",
                    "scheduler",
                    "task history read failed; falling back to in-memory tail",
                )
        rows = list(self._finished_rows)
        if account is not None:
            rows = [r for r in rows if r.get("account") == account]
        return rows[-limit:] if limit > 0 else []

    def stats(self) -> dict[str, Any]:
        """Scheduler counters from in-memory tallies (UI Overview page).

        FINAL-PHASE (G2): adds depth/HWM, oldest-queued age, per-priority
        and per-account QUEUED breakdowns, queue-wait percentiles, and the
        soft ``pressure`` signal (NORMAL/ELEVATED/PRESSURED/CRITICAL,
        derived from depth-vs-accounts and age — thresholds grounded in
        the pacing floor and the 30s task-ack budget; see pressure()).
        Purely observational: calling stats() never mutates tasks. At
        >=PRESSURED a rate-limited WARNING is logged (max 1/min) — tasks
        are NEVER expired or rejected by telemetry.
        """
        live = list(self._tasks.values())
        durations = [
            float(r.get("duration_s") or 0.0)
            for r in self._finished_rows
            if r.get("status") == STATUS_COMPLETED
        ]
        queued = [t for t in live if t.status == STATUS_QUEUED]
        pressure = self.pressure()
        rank = {"PRESSURED": 2, "CRITICAL": 3}
        if (
            rank.get(pressure["level"], 0) >= 2
            and time.monotonic() - self._last_pressure_warn >= 60.0
        ):
            self._last_pressure_warn = time.monotonic()
            self._log(
                "warning",
                "scheduler",
                f"scheduler pressure {pressure['level']}: depth="
                f"{pressure['depth']} accounts={pressure['accounts']} "
                f"oldest={pressure['oldest_queued_age_s']:.1f}s "
                f"max_lane={pressure['max_lane_depth']} — watch for "
                "producer backpressure (telemetry only; nothing dropped)",
            )
        waits = sorted(self._wait_samples)
        return {
            "queued": len(queued),
            "running": sum(1 for t in live if t.status == STATUS_RUNNING),
            "completed": self._counts[STATUS_COMPLETED],
            "failed": self._counts[STATUS_FAILED],
            "cancelled": self._counts[STATUS_CANCELLED],
            "timed_out": self._counts[STATUS_TIMED_OUT],
            "avg_duration_s": round(sum(durations) / len(durations), 3) if durations else 0.0,
            # accounts with a live admission chain (the lane count's
            # successor: one chain per account at a time, by construction)
            "workers": len(self._admitted),
            # G2 additions
            "queued_depth_hwm": self._depth_hwm,
            "oldest_queued_age_s": round(pressure["oldest_queued_age_s"], 3),
            "queued_by_priority": {
                p.name: sum(1 for t in queued if t.priority == p.value) for p in Priority
            },
            "queued_by_account": pressure["queued_by_account"],
            "wait_p50_s": round(waits[len(waits) // 2], 4) if waits else 0.0,
            "wait_p95_s": round(waits[int(len(waits) * 0.95)], 4) if waits else 0.0,
            "wait_p99_s": round(waits[min(len(waits) - 1, int(len(waits) * 0.99))], 4)
            if waits
            else 0.0,
            "pressure": pressure["level"],
        }

    def pressure(self) -> dict[str, Any]:
        """Soft pressure signal (FINAL-PHASE G2; pure, no task mutation).

        Threshold grounding: steady-state queued depth ≈ 1 per producing
        (account, plugin) pair ≈ accounts, so 2×/4×/8× the account count
        marks departure/backup/pathological. Age thresholds anchor to the
        30s task-ack budget: 5s ≈ 3 pacing-floor slots, 12s ≈ 40% of the
        budget, 20s ≈ 2/3 (first producer ack-timeout ~10s away). Per-lane
        bounds catch one hot account hiding in benign fleet totals.

        Age math reads ``Task.submitted_mono`` (monotonic): the wall clock
        steps backward on NTP sync, which used to latch the level PRESSURED
        high until an equally-forward step unwound it. ``accounts`` counts
        only accounts that CURRENTLY have queued work — the heaps of
        accounts that ever submitted are never pruned, so counting them
        inflated the 2n/4n/8n thresholds forever after a burst.

        The depth high-water mark is maintained here AND on submit() (a
        burst that fully drains between polls must still be visible).
        """
        now = time.monotonic()
        queued = [t for t in self._tasks.values() if t.status == STATUS_QUEUED]
        depth = len(queued)
        self._depth_hwm = max(self._depth_hwm, depth)
        n = max(1, len({t.account for t in queued}))
        try:
            # ``floor_value`` is a property on RateLimitManager (a method
            # on some doubles): accept both
            raw_floor = getattr(self._limiter, "floor_value", 1.5)
            floor = float(raw_floor() if callable(raw_floor) else raw_floor)  # pyright: ignore[reportArgumentType,reportGeneralTypeIssues,reportAttributeAccessIssue,reportAssignmentType,reportCallIssue,reportIndexIssue,reportOperatorIssue,reportOptionalMemberAccess,reportOptionalOperand,reportReturnType]  # dynamic boundary
        except Exception:
            floor = 1.5
        oldest = max((now - t.submitted_mono for t in queued), default=0.0)
        per_account: dict[str, int] = {}
        for t in queued:
            per_account[t.account] = per_account.get(t.account, 0) + 1
        max_lane = max(per_account.values(), default=0)
        level = "NORMAL"
        if depth > 2 * n or oldest > max(5.0, 3 * floor) or max_lane > 4:
            level = "ELEVATED"
        if depth > 4 * n or oldest > max(12.0, 8 * floor) or max_lane > 8:
            level = "PRESSURED"
        if depth > 8 * n or oldest > max(20.0, 12 * floor) or max_lane > 12:
            level = "CRITICAL"
        return {
            "level": level,
            "depth": depth,
            "accounts": n,
            "pacing_floor_s": floor,
            "oldest_queued_age_s": oldest,
            "max_lane_depth": max_lane,
            "queued_by_account": per_account,
        }

    def _cancel_raced(self, task: Task) -> bool:
        """Race-aware ``task.cancelled`` read for the mid-flight checkpoints.

        The loop-head guards narrow ``task.cancelled`` to False for the
        checker, but estop flips it from ANOTHER task while this worker is
        parked inside the sender try — a method call is the honest read
        (the returned value is never stale-narrowed).
        """
        return task.cancelled

    # ---------------------------------------------------- worker machinery
    def _pop_next(self, account: str, heap: list[tuple[int, int, Task]]) -> Task:
        """Pop the next task for this account's lane.

        Strict (priority, seq) order, EXCEPT the LOW anti-starvation rule:
        once no LOW task has run for ``_LOW_AGING_POP_INTERVAL`` pops and
        the OLDEST queued LOW task has waited > ``LOW_STARVATION_S``
        (monotonic), that LOW task is served instead of the heap head.
        The heap itself is never reordered — the aged entry is lifted out
        (rare, O(n) only when aging actually fires) so NORMAL/HIGH
        strictness is bit-for-bit unchanged whenever the rule is off.
        """
        low_lane = self._low_lanes.get(account)
        if low_lane is not None and self._pops_since_low.get(account, 0) >= _LOW_AGING_POP_INTERVAL:
            while low_lane and (low_lane[0].status != STATUS_QUEUED or low_lane[0].cancelled):
                low_lane.popleft()  # lazily drop stale registrations
            if low_lane and time.monotonic() - low_lane[0].submitted_mono > LOW_STARVATION_S:
                chosen = low_lane.popleft()
                heap[:] = [entry for entry in heap if entry[1] != chosen.id]
                heapq.heapify(heap)
                self._pops_since_low[account] = 0
                return chosen
        _, _, task = heapq.heappop(heap)
        if task.priority == Priority.LOW.value:
            self._pops_since_low[account] = 0
        else:
            self._pops_since_low[account] = self._pops_since_low.get(account, 0) + 1
        return task

    async def _sleep(self, seconds: float) -> None:
        """Retry-backoff seam (patched to instant in unit tests)."""
        await asyncio.sleep(seconds)

    def _outer_cancelled(self) -> bool:
        """Distinguish worker cancellation from sender-internal cancellation.

        True when the scheduler is stopping (we cancelled the lanes) or the
        current asyncio task has a pending outer cancellation. A sender that
        raises CancelledError on its own does NOT count — that is a failure.

        On Python 3.10 (no ``Task.cancelling``) the answer is the FAIL-SAFE
        True: an unattributable cancel re-raises so the lane DIES instead
        of surviving parked forever (one leaked task per removed account —
        cleanup_account()'s lane cancellation used to be misclassified as
        a task failure and suppressed under unknown=False). The event bus
        makes the same call for the same reason.
        """
        if self._stopping:
            return True
        return outer_cancel_pending(unknown=True)

    def _emit(self, event: Event) -> None:
        """Fire-and-forget publish; never breaks the pipeline."""
        try:
            self._bus.publish_nowait(event)
        except RuntimeError:
            self._log("warning", "scheduler", f"no running loop; dropped event {event.name}")
        except Exception:
            self._log("warning", "scheduler", f"event publish failed for {event.name}")

    def _summarize(self, result: Any, task: Task) -> str:
        """Short (< 80 chars) success summary: result type name + channel id."""
        parts = [type(result).__name__] if result is not None else ["ok"]
        result_id = getattr(result, "id", None)
        if isinstance(result_id, int):
            parts.append(f"id={result_id}")
        channel = getattr(result, "channel_id", None)
        if channel is None:
            channel = task.channel_id
        if channel is not None:
            parts.append(f"ch={channel}")
        return " ".join(parts)[:79]

    async def _reap_acquire(self, acquire_task: asyncio.Task[None]) -> None:
        """Bounded-join a cancelled acquire so the engine's waiter cleanup
        (prune + wake successors) lands before we report the lane free."""
        try:
            if not acquire_task.done():
                await asyncio.wait({acquire_task}, timeout=2.0)
        except Exception:  # pragma: no cover - reap is best-effort
            pass

    def _on_acquire_done(self, acquire_task: asyncio.Task[None]) -> None:
        """Drop the strong ref; retrieve any failure (GC hygiene)."""
        self._acquire_refs.discard(acquire_task)
        if not acquire_task.cancelled():
            acquire_task.exception()

    async def _acquire_preemptible(self, task: Task) -> Any | None:
        """limiter.acquire raced against the task's cancellation event.

        Returns the Grant, or ``None`` when the task was cancelled while
        parked inside the limiter (the acquire child is cancelled — the
        engine prunes the cancelled waiter and wakes its successors — and
        the caller finishes the task CANCELLED without having consumed a
        grant or stamped any pacing/group clock: no phantom send delaying
        the next real send).

        Raises ``_AcquireCancelled`` when the acquire child raised
        CancelledError on its own (``Task.cancelled()`` false) — the
        historical "acquire was cancelled" failure. A lane-level
        cancellation propagates as CancelledError with the child already
        cancelled, so cleanup_account()/stop() tear the lane down instead
        of leaving it parked for the rest of a MAX_INTERVAL cooldown.
        """
        loop = asyncio.get_running_loop()
        if task.cancel_event is None:
            task.cancel_event = asyncio.Event()
        acquire_task = loop.create_task(
            self._limiter.acquire(task.action, task.account, task.plugin, task.priority)
        )
        self._acquire_refs.add(acquire_task)
        acquire_task.add_done_callback(self._on_acquire_done)
        waker = loop.create_task(task.cancel_event.wait())
        try:
            await asyncio.wait({acquire_task, waker}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            acquire_task.cancel()  # lane teardown: don't leave a parked child
            raise
        finally:
            if not waker.done():
                waker.cancel()
        if waker.done() and not acquire_task.done():
            # cancelled while parked in the limiter: abort the acquire
            # (never consumes the grant, never stamps pacing clocks)
            acquire_task.cancel()
            await self._reap_acquire(acquire_task)
            return None
        if acquire_task.cancelled():
            # someone cancelled the child without the task being cancelled —
            # nothing in this framework does; treat as the historical
            # self-cancelling-engine failure shape
            raise _AcquireCancelled()
        try:
            return acquire_task.result()
        except asyncio.CancelledError:
            # cancelled() is False here, so the engine raised CancelledError
            # on its own (not a Task.cancel): the historical failure shape
            raise _AcquireCancelled() from None

    async def _run_task(self, task: Task) -> None:
        """Drive one task from grant to terminal status (never raises).

        Attempt loop: grant (through the shared priority gate) -> sender
        under asyncio.wait_for -> classify -> retry with backoff or finish.
        Cooperative-cancel checkpoints sit before the gate, between the
        gate and the acquire (a gate-parked cancel never reaches the
        limiter), after the acquire returns, and after the sender returns
        (a cancel there discards the result and finishes the task as
        cancelled); a cancel landing while the acquire itself is parked
        preempts it (see _acquire_preemptible).
        """
        started_mono: float | None = None
        try:
            while True:
                # checkpoint 0: cancelled (or estop sweeping) before we even
                # ask for a grant
                # (a retry iteration legitimately re-enters here while RUNNING)
                if (
                    self._cancel_raced(task)
                    or self._sweeping
                    or task.status not in (STATUS_QUEUED, STATUS_RUNNING)
                ):
                    await self._finish(task, STATUS_CANCELLED, started_mono=started_mono)
                    return

                # fleet gate (PHASE 9 §4): park — still queued — until the
                # guard allows; never consumes an attempt, never sends
                await self._await_guard(task)
                if (
                    self._cancel_raced(task)
                    or self._sweeping
                    or task.status not in (STATUS_QUEUED, STATUS_RUNNING)
                ):
                    await self._finish(task, STATUS_CANCELLED, started_mono=started_mono)
                    return

                await self._gate.enter(int(task.priority), task.id)
                # checkpoint 0.5: cancelled while parked on the GATE — never
                # reach the limiter (no grant consumed, no clock stamps)
                if (
                    self._cancel_raced(task)
                    or self._sweeping
                    or task.status not in (STATUS_QUEUED, STATUS_RUNNING)
                ):
                    await self._finish(task, STATUS_CANCELLED, started_mono=started_mono)
                    return
                try:
                    grant = await self._acquire_preemptible(task)
                except _AcquireCancelled:
                    await self._finish(
                        task,
                        STATUS_FAILED,
                        error="rate limiter acquire was cancelled",
                        started_mono=started_mono,
                    )
                    return
                except asyncio.CancelledError:
                    # lane-level cancellation (stop()/cleanup_account()):
                    # _acquire_preemptible already cancelled the child; the
                    # outer handler finishes this task as cancelled
                    raise
                except Exception as exc:
                    await self._finish(
                        task,
                        STATUS_FAILED,
                        error=f"rate limiter error: {type(exc).__name__}: {exc}",
                        started_mono=started_mono,
                    )
                    return
                if grant is None:
                    # cancelled while parked INSIDE limiter.acquire: the
                    # acquire was aborted before any grant was consumed
                    await self._finish(task, STATUS_CANCELLED, started_mono=started_mono)
                    return
                task.grant_wait_ms = float(getattr(grant, "wait_s", 0.0) or 0.0) * 1000.0
                task.grant_jitter_ms = float(getattr(grant, "jitter_s", 0.0) or 0.0) * 1000.0

                # checkpoint 1: cancelled while waiting for the grant
                if (
                    self._cancel_raced(task)
                    or self._sweeping
                    or task.status not in (STATUS_QUEUED, STATUS_RUNNING)
                ):
                    await self._finish(task, STATUS_CANCELLED, started_mono=started_mono)
                    return

                # FINAL policy revalidation (PHASE 9 §4): approved at
                # enqueue can still be rejected at dispatch (group paused
                # mid-queue). Disallowed -> release this attempt's turn and
                # re-park at the loop head (no attempt consumed, no sender
                # call; the grant slot is spent — pacing was never bypassed)
                decision = await self._guard_decision(task)
                if decision is not None and not getattr(decision, "allowed", True):
                    continue

                if task.status == STATUS_QUEUED:  # first attempt: queued -> running
                    task.status = STATUS_RUNNING
                    task.started_at = time.time()
                    # G2: queue-wait sample — monotonic (the wall-clock diff
                    # could go negative/absurd on an NTP step)
                    self._wait_samples.append(max(0.0, time.monotonic() - task.submitted_mono))
                    started_mono = time.monotonic()
                    self._emit(
                        TaskStarted(account=task.account, task_id=task.id, action=task.action)
                    )

                timed_out = False
                retryable: BaseException | None = None
                try:
                    task.sender_ran = True  # the API call is going out NOW
                    if task.timeout_s and task.timeout_s > 0:
                        result = await asyncio.wait_for(self._sender(task), task.timeout_s)
                    else:  # timeout=0/None convention: NO per-attempt budget
                        result = await self._sender(task)
                except asyncio.CancelledError:
                    if self._outer_cancelled():
                        raise  # worker cancellation (stop sweep)
                    await self._finish(
                        task,
                        STATUS_FAILED,
                        error="sender was cancelled before completing",
                        started_mono=started_mono,
                    )
                    return
                except TimeoutError:
                    # TERMINAL, never retried: a timed-out sender may already
                    # have the request on the wire (cancelling the wait
                    # cannot un-send it), so an automatic retry would
                    # DUPLICATE the send. Budget expiry and sender-internal
                    # timeouts are not distinguishable at this seam, so the
                    # safe default covers both. wire_sent stays UNKNOWN
                    # (audited: the conservative direction for pacing).
                    timed_out = True
                except ServerRateLimit as exc:
                    try:
                        self._limiter.report_server_limit(
                            task.account, task.action, exc.retry_after, exc.global_
                        )
                    except Exception:
                        self._log(
                            "warning",
                            "scheduler",
                            f"task {task.id}: report_server_limit failed (continuing)",
                        )
                    retryable = exc
                except ConnectionError as exc:
                    retryable = exc
                except FlowBlocked as exc:
                    self._classify_wire(task, exc)
                    if self._cancel_raced(task):  # checkpoint 2 (estop raced the failure)
                        await self._finish(task, STATUS_CANCELLED, started_mono=started_mono)
                        return
                    await self._finish(
                        task,
                        STATUS_FAILED,
                        error=f"{type(exc).__name__}: {exc}",
                        started_mono=started_mono,
                    )
                    return
                except Exception as exc:
                    self._classify_wire(task, exc)
                    if self._cancel_raced(task):  # checkpoint 2 (estop raced the failure)
                        await self._finish(task, STATUS_CANCELLED, started_mono=started_mono)
                        return
                    await self._finish(
                        task,
                        STATUS_FAILED,
                        error=f"{type(exc).__name__}: {exc}",
                        started_mono=started_mono,
                    )
                    return
                else:
                    # checkpoint 2: cancelled while the sender ran -> discard
                    if task.cancelled:
                        await self._finish(task, STATUS_CANCELLED, started_mono=started_mono)
                        return
                    task.wire_sent = True  # the sender returned a result
                    await self._finish(
                        task,
                        STATUS_COMPLETED,
                        summary=self._summarize(result, task),
                        started_mono=started_mono,
                    )
                    return

                if self._cancel_raced(task):
                    await self._finish(task, STATUS_CANCELLED, started_mono=started_mono)
                    return
                if timed_out:
                    # unknown outcome (request may be on the wire) —
                    # TERMINAL, never auto-retried: a retry could duplicate
                    # the message, the primary anti-flag hazard here
                    await self._finish(
                        task,
                        STATUS_TIMED_OUT,
                        error=f"timed out after {task.timeout_s:g}s "
                        f"(outcome unknown; not retried to avoid a "
                        f"duplicate send)",
                        started_mono=started_mono,
                    )
                    return

                # retryable failure (ConnectionError / 429...)
                # Server-provided limits ALWAYS earn at least one retry (spec:
                # the framework respects server rate-limit information) — the
                # limiter cooldown paces the retry after Retry-After seconds.
                retry_budget = task.max_retries
                if isinstance(retryable, ServerRateLimit):
                    retry_budget = max(task.max_retries, 1)
                if task.attempts < retry_budget:
                    task.attempts += 1  # retries used (drives the note)
                    # NO scheduler-owned delay: the retry loops straight
                    # back through gate -> limiter.acquire, and the LIMITER
                    # owns every delay — the 429 cooldown registered by
                    # report_server_limit (ServerRateLimit) and the action
                    # interval pace the retry. Scheduling is pure queue +
                    # lifecycle; pacing is exclusively the limiter's job.
                    continue

                # retries exhausted -> terminal
                final_exc = retryable
                if final_exc is not None:
                    self._classify_wire(task, final_exc)
                await self._finish(
                    task,
                    STATUS_FAILED,
                    error=(
                        f"{type(final_exc).__name__}: {final_exc}"
                        if final_exc is not None
                        else "failed"
                    ),
                    started_mono=started_mono,
                )
                return
        except asyncio.CancelledError:
            # the worker itself was cancelled (stop()); guarantee a terminal
            # status even if the sweep has not reached this task yet
            await self._finish(task, STATUS_CANCELLED, started_mono=started_mono)
            raise

    @staticmethod
    def _classify_wire(task: Task, exc: BaseException) -> None:
        """Post-hoc wire classification for a TERMINALLY failed attempt.

        The sender (AccountManager.send_hook) cannot hand the scheduler a
        wire-sent signal without an interface change (it never writes task
        attributes), so the scheduler classifies from the terminal
        exception: error kinds in ``_PRE_WIRE_ERROR_KINDS`` provably failed
        in the sender's pre-flight (account lookup / run state / channel
        validation / DM resolution — all before the first client.* call),
        so ``wire_sent=False`` suppresses the phantom outbound audit row.
        Every other outcome stays UNKNOWN (``None``) — audited, the safe
        direction for pacing (see the audit gate in _finish_tail).

        First attempts only. A retry means an earlier attempt ran the
        sender and failed retryably (a ConnectionError, a 429) with its
        wire state unknown, and a pre-wire failure on a later attempt
        cannot un-send that one: the task stays UNKNOWN and audited (PR
        #48 review, 2026-12-20).
        """
        if task.attempts:
            return
        if type(exc).__name__ in _PRE_WIRE_ERROR_KINDS:
            task.wire_sent = False

    @staticmethod
    def _error_kind(error: str) -> str:
        """Exception CLASS NAME from an error string, when it has the
        ``"ClassName: message"`` shape every failure site produces.

        Used by the services layer to faithfully re-raise FlowBlocked
        subclasses across the task-ack seam (the flow-abort contract must
        survive: a plugin waiting on send_message receives TargetGone, not
        an opaque SchedulerError). "" when the shape doesn't match.
        """
        match = re.match(r"^([A-Z][A-Za-z0-9_]+): ", error)
        return match.group(1) if match else ""

    def _apply_terminal(
        self,
        task: Task,
        status: str,
        *,
        error: str | None = None,
        summary: str | None = None,
        started_mono: float | None = None,
    ) -> dict[str, Any] | None:
        """Synchronous exactly-once half of a terminal transition.

        Applies the status/error/summary fields, finished-task memory,
        counters and registry removal; returns the history row when THIS
        call performed the transition, else None (already terminal). Runs
        no I/O — safe from any context, and the reason cancel() can still
        promise an immediate terminal status while persistence is async.
        """
        if task.status in TERMINAL_STATUSES:
            return None
        task.status = status  # type: ignore[assignment]
        task.error = error
        task.result_summary = summary
        task.finished_at = time.time()
        if status == STATUS_CANCELLED:
            # the preemption wake (review round): a mid-flight acquire
            # parks on task.cancel_event for up to a MAX_INTERVAL
            # cooldown — the user-cancel path flags this via
            # _flag_cancel, but the estop sweep lands HERE, and without
            # the flag the wire permit stays held long after stop()
            # reported "halted" (a re-armed account would queue behind
            # the zombie). A terminal CANCELLED task WAS cancelled: the
            # flag is the truth, the wake is the consequence.
            task.cancelled = True
            if task.cancel_event is not None:
                task.cancel_event.set()
        if started_mono is not None:
            duration = time.monotonic() - started_mono
        elif task.started_at is not None:
            duration = task.finished_at - task.started_at  # wall-clock fallback
        else:
            duration = 0.0  # never started (cancelled while queued)

        row = task.as_dict()
        row["duration_s"] = round(duration, 3)
        self._tasks.pop(task.id, None)
        self._finished_rows.append(row)
        self._finished_tasks.append(task)
        self._counts[status] = self._counts.get(status, 0) + 1
        self._compact_stale(task.account)
        return row

    def _compact_stale(self, account: str) -> None:
        """Rebuild an account's heap once stale tuples pile up (item: lazy
        skips accumulate for the process lifetime on dormant accounts).

        Cancelled-while-queued tasks leave their ``(prio, id, task)``
        tuples in the heap for the lane to skip lazily; that is O(1) per
        cancel but never frees memory. Once more than
        ``_HEAP_STALE_COMPACT_THRESHOLD`` stale entries sit in ONE
        account's heap, filter them out and re-heapify (O(n), amortized:
        each terminal transition adds at most one stale entry). The LOW
        anti-starvation deque is pruned by the same pass.
        """
        heap = self._queues.get(account)
        if heap is not None:
            stale = sum(1 for _, _, t in heap if t.status != STATUS_QUEUED or t.cancelled)
            if stale > _HEAP_STALE_COMPACT_THRESHOLD:
                heap[:] = [
                    entry
                    for entry in heap
                    if entry[2].status == STATUS_QUEUED and not entry[2].cancelled
                ]
                heapq.heapify(heap)
        low_lane = self._low_lanes.get(account)
        if low_lane is not None:
            live = [t for t in low_lane if t.status == STATUS_QUEUED and not t.cancelled]
            if len(live) != len(low_lane):
                low_lane.clear()
                low_lane.extend(live)

    async def _finish(
        self,
        task: Task,
        status: str,
        *,
        error: str | None = None,
        summary: str | None = None,
        started_mono: float | None = None,
    ) -> None:
        """Apply ONE terminal transition: fields, memory, repo, audit, event.

        Exactly-once by construction (see _apply_terminal). The terminal
        mutation is synchronous; the persistence tail runs as its OWN
        task (strong ref in ``_tail_refs``) awaited through a shield: a
        caller cancelled mid-tail (lane teardown, a stop owner dying)
        loses only its own await, never the row/audit/event — the tail
        keeps running and stop()/_abort_stop bounded-join the refs. This
        method must be called from a coroutine (worker lanes, stop()).
        Synchronous call sites (cancel/cancel_matching) use _finish_sync(),
        which applies the mutation immediately and schedules this same tail
        on the running loop. History and audit failures are swallowed
        (logged) — recording must never break the send pipeline.
        """
        row = self._apply_terminal(
            task, status, error=error, summary=summary, started_mono=started_mono
        )
        if row is not None:
            tail = self._spawn_finish_tail(task, status, row, error=error, summary=summary)
            await asyncio.shield(tail)

    async def _finish_tail(
        self,
        task: Task,
        status: str,
        row: dict[str, Any],
        *,
        error: str | None = None,
        summary: str | None = None,
    ) -> None:
        """Persistence + notification half of a terminal transition.

        Exactly-once by construction: only the caller that won the
        _apply_terminal race reaches this. Order matches the historical
        contract: history row, audit row, terminal events.
        """
        self._inflight_tails += 1
        try:
            if self._history_repo is not None:
                try:
                    await self._history_repo.add(row)
                except Exception as exc:
                    self._log(
                        "warning",
                        "scheduler",
                        f"task {task.id} history write failed (continuing): "
                        f"{type(exc).__name__}: {exc}",
                    )

            # AUDIT INTEGRITY: only record an outbound row when the task
            # actually reached the wire — sender_ran means the sender was
            # invoked, and wire_sent=False means the terminal failure was
            # PROVABLY pre-wire (sender pre-flight: account/run-state/channel
            # validation/DM resolution — see _classify_wire). Both must hold:
            # a cancel while queued/parked on the grant, a limiter error and
            # a pre-flight failure never sent, so none may appear in the
            # trail (the pacing checks read audit timestamps as real send
            # times — a phantom row delayed the next real send).
            auditable = task.sender_ran and task.wire_sent is not False
            if self._audit is not None and auditable and task.action in _AUDITED_ACTIONS:
                note = f"plugin={task.plugin} task={task.id}"
                if task.attempts > 0:
                    note += f" attempts={task.attempts + 1}"
                try:
                    self._audit.record(
                        account=task.account,
                        direction="out",
                        action=task.action,
                        channel_id=task.channel_id,
                        content=task.content,
                        wait_ms=task.grant_wait_ms,
                        jitter_ms=task.grant_jitter_ms,
                        note=note,
                    )
                except Exception:
                    self._log(
                        "warning", "scheduler", f"task {task.id} audit record failed (continuing)"
                    )

            if status == STATUS_COMPLETED:
                self._emit(
                    TaskCompleted(
                        account=task.account,
                        task_id=task.id,
                        duration_s=row["duration_s"],
                        summary=summary or "",
                        plugin=task.plugin,  # W4: the chain trigger's key
                        action=task.action,  # the trigger's second key
                        correlation_id=task.correlation_id,
                    )
                )
            elif status in (STATUS_FAILED, STATUS_TIMED_OUT):
                self._emit(
                    TaskFailed(
                        account=task.account,
                        task_id=task.id,
                        error=error or status,
                        error_kind=self._error_kind(error or ""),
                        plugin=task.plugin,  # W4: the chain trigger's key
                        action=task.action,  # the trigger's second key
                        correlation_id=task.correlation_id,
                    )
                )
            elif status == STATUS_CANCELLED:
                self._emit(
                    TaskCancelled(
                        account=task.account,
                        task_id=task.id,
                        correlation_id=task.correlation_id,
                    )
                )
        finally:
            self._inflight_tails -= 1

    def _spawn_finish_tail(
        self,
        task: Task,
        status: str,
        row: dict[str, Any],
        *,
        error: str | None = None,
        summary: str | None = None,
    ) -> asyncio.Task[None]:
        """Schedule one finish tail as an independent task (strong ref)."""
        tail = asyncio.get_running_loop().create_task(
            self._finish_tail(task, status, row, error=error, summary=summary),
            name="scheduler-finish-tail",
        )
        self._tail_refs.add(tail)
        tail.add_done_callback(self._on_tail_done)
        return tail

    def _on_tail_done(self, tail: asyncio.Task[None]) -> None:
        """Drop the strong ref; retrieve any failure (a shielded owner that
        was cancelled mid-await would otherwise leave it unretrieved)."""
        self._tail_refs.discard(tail)
        if not tail.cancelled():
            tail.exception()

    def _finish_sync(self, task: Task, status: str) -> None:
        """Terminal transition from SYNCHRONOUS call sites (cancel paths).

        The exactly-once mutation (status, memory, counters) happens NOW —
        callers read ``task.status`` immediately after — while the async
        tail (awaited history write + audit row + terminal events) is
        scheduled on the running loop: no SQLite call ever happens
        synchronously (spec §29). Without a running loop the tail is
        dropped with a warning (best-effort, like _emit's no-loop path).
        """
        row = self._apply_terminal(task, status)
        if row is None:
            return
        try:
            self._spawn_finish_tail(task, status, row)
        except RuntimeError:
            self._log(
                "warning", "scheduler", f"task {task.id} history write skipped (no running loop)"
            )


__all__ = ["TaskScheduler"]
