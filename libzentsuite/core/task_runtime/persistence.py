"""Task execution persistence — the bounded writer (addendum §10.2, §10.3).

Stage 1 of the integration rollout (docs/plans/
task-runner-integration-addendum.md §19): the runner's transitions
leave the dispatch path and land in the task_executions trail through
ONE bounded queue with ONE drain worker. The protected invariant
(§10.3) is two-sided:

* DURABLE ACCEPTANCE — ``create`` awaits the repository's initial-row
  insert directly on the submission path. The acceptance a caller
  receives is backed by a committed row; a create that cannot commit
  rejects the submission before anything dispatches.
* EVENTUAL PERSISTENCE — every later transition is an
  :class:`ExecutionPersistenceCommand` enqueued without waiting
  (``enqueue_nowait``). No repository call ever runs on the dispatch
  worker: the single drain worker owns them all (the §18.1
  event-loop-stall budget — zero, by construction — is the queued
  pattern bench_db.py proved against inline sqlite3).

The failure posture is fail-closed (§10.3): the queue is bounded
(default 10_000 commands, the §18.1 writer bound), and a queue that
fills flips :attr:`healthy` to False — new commands are refused —
until the drain brings the depth back below half capacity (hysteresis:
a recovered writer resumes, a flapping one does not). A transition
that raises is logged and dropped with a counter: the drain never
stalls on a bad row, and the loss is never hidden.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from typing import Any

__all__ = [
    "ExecutionPersistenceCommand",
    "TaskExecutionPersistence",
    "TaskExecutionWriter",
]

LOG = logging.getLogger("libzent.tasks")

#: the default command bound — the §18.1 writer bound. Distinct from
#: the runner's submission bound (§18.2, 1_000 executions): one
#: accepted execution produces several transition commands.
DEFAULT_MAX_QUEUED = 10_000

#: how long ``stop()`` reaps an over-budget drain worker: a repository
#: that swallows ``CancelledError`` must not hold shutdown hostage
#: (the runner's reap precedent, contract §12.3 — stop never hangs).
_REAP_BUDGET_S = 0.5


@dataclass(frozen=True, slots=True)
class ExecutionPersistenceCommand:
    """One queued transition write — the drain worker's work unit.

    Field names mirror the repository's ``transition`` keyword
    signature, so the drain call is a straight pass-through. ``state``
    is the TaskExecutionState WIRE value ("running"… — StrEnum: the
    member and its value are one string); ``result`` and the
    timestamps keep the repository's COALESCE semantics — the first
    non-None write sticks.
    """

    execution_id: str
    state: str
    error: str = ""
    result: Any = None
    attempt_count: int | None = None
    started_at: float | None = None
    completed_at: float | None = None


class TaskExecutionPersistence(Protocol):
    """The persistence seam the runner consumes (§10.2, §10.3).

    :class:`TaskExecutionWriter` is the shipped implementation; the
    runner's tests substitute a fake. The contract in one breath:
    ``create`` is the durable acceptance write the submit path
    AWAITS; every later transition is ``enqueue_nowait`` (never
    awaited, never blocking); ``flush``/``stop`` are the drain
    barriers; ``queue_depth`` and ``healthy`` are the Overseer's cheap
    in-memory view of the writer (the fail-closed latch).
    """

    async def create(self, entry: dict[str, Any]) -> None:
        """The durable acceptance write: await the initial row directly.

        Raises when the row cannot be committed — the caller (the
        runner's submit) turns that into a rejected submission, so
        nothing dispatches without a durable record (§10.3).
        """
        ...

    def enqueue_nowait(self, command: ExecutionPersistenceCommand) -> bool:
        """Queue one transition command; True when accepted.

        False — the fail-closed signal — when the queue is full or the
        writer is closed. A full queue also flips :attr:`healthy`.
        """
        ...

    async def flush(self, timeout: float) -> bool:
        """Await the queued commands' writes; True when drained in budget."""
        ...

    @property
    def queue_depth(self) -> int:
        """Commands currently queued (the approach-to-bound signal)."""
        ...

    @property
    def healthy(self) -> bool:
        """False once the queue has overflowed (the fail-closed latch)."""
        ...

    async def wait_recovered(self) -> None:
        """Await the fail-closed latch clearing (10.3's dispatch pause).

        Returns immediately when the writer is healthy; parks on the
        recovery wake otherwise — the runner's dispatch worker calls
        this instead of polling, so the pause costs nothing while it
        holds and reacts the instant the hysteresis clears.
        """
        ...

    async def start(self) -> None:
        """Spawn the drain worker; idempotent."""
        ...

    async def stop(self, timeout: float) -> bool:
        """Close the queue and drain within the budget; True when fully
        drained."""
        ...


class _DrainStop:
    """The drain worker's exit token — ``stop``'s wake-up sentinel.

    It rides the command queue's own FIFO, behind every pending
    command (exactly where an exit signal must sit), so ``stop`` wakes
    a worker parked on an empty ``get()`` without disturbing live
    commands. A plain ``None`` would collide with nothing, but a named
    sentinel keeps the queue's type honest.
    """


_DRAIN_STOP = _DrainStop()


class _ExecutionRepository(Protocol):
    """The repository seam the writer drains into (the runner's
    ``_EventPublisher`` precedent): the shipped TaskExecutionRepository
    satisfies it structurally; tests and the bench substitute fakes."""

    async def create(self, entry: dict[str, Any]) -> None: ...

    async def transition(
        self,
        execution_id: str,
        state: str,
        *,
        error: str = "",
        result: Any = None,
        started_at: float | None = None,
        completed_at: float | None = None,
        attempt_count: int | None = None,
    ) -> None: ...


class TaskExecutionWriter:
    """The bounded, single-worker persistence writer over the execution
    trail repository (§10.2).

    One :class:`asyncio.Queue` bounded by ``max_queued`` (default
    10_000, the §18.1 writer bound) and exactly one drain worker task
    applying commands one at a time. A failing transition is logged
    and dropped — counted in :attr:`dropped_commands` — so the drain
    never stalls on a bad row and never hides the loss.

    Fail-closed (§10.3): when the queue fills, ``enqueue_nowait``
    returns False and the :attr:`healthy` latch flips to False until
    the drain brings the depth back below half capacity — hysteresis,
    so a recovered writer resumes accepting work. The worker is lazy
    (spawned by the first ``start``/``flush``/``stop``) and replaces
    itself if it dies to an external cancellation; it is never spawned
    once the writer is closed.
    """

    def __init__(
        self, repository: _ExecutionRepository, *, max_queued: int = DEFAULT_MAX_QUEUED
    ) -> None:
        if int(max_queued) < 1:
            raise ValueError(f"max_queued must be >= 1, got {max_queued!r}")
        self._repository = repository
        self._max_queued = int(max_queued)
        #: the hysteresis threshold: the latch clears strictly below
        #: half capacity, and never shallower than one command deep
        #: (a bound of 1 still recovers once fully drained)
        self._recovery_depth = max(1, self._max_queued // 2)
        self._queue: asyncio.Queue[ExecutionPersistenceCommand | _DrainStop] = asyncio.Queue(
            maxsize=self._max_queued
        )
        self._worker: asyncio.Task[None] | None = None
        self._closed = False
        self._overflowed = False
        #: the recovery wake: set while healthy, cleared when the latch
        #: trips, set again when the hysteresis clears — the runner's
        #: dispatch worker parks on it (10.3), never polls it
        self._recovered = asyncio.Event()
        self._recovered.set()
        self._wake_sent = False
        self._dropped_commands = 0

    async def create(self, entry: dict[str, Any]) -> None:
        """The durable acceptance write (§10.3): await the repository's
        initial-row insert DIRECTLY — never queued — so the acceptance
        a caller receives is backed by a committed row. Raises when the
        row cannot be committed; the submission then rejects and
        nothing dispatches.
        """
        await self._repository.create(entry)

    def enqueue_nowait(self, command: ExecutionPersistenceCommand) -> bool:
        """Queue one transition command without waiting (§10.2's rule:
        the dispatch path only enqueues, it never awaits a
        transaction). True when accepted.

        False — fail-closed (§10.3) — when the writer is closed, when
        the overflow latch is set (hysteresis: capacity may exist, the
        latch still refuses until the drain recovers it), or when the
        queue is full; a full queue sets the latch and fires the
        critical diagnostic.
        """
        if self._closed or self._overflowed:
            return False
        try:
            self._queue.put_nowait(command)
        except asyncio.QueueFull:
            self._overflowed = True
            self._recovered.clear()  # park the dispatch pause (10.3)
            LOG.critical(
                "task persistence writer queue is full (%d commands);"
                " failing closed until drained below %d",
                self._max_queued,
                self._recovery_depth,
            )
            return False
        # the lazy lane (the flush's own "never started still drains"
        # intent, completed): the first queued command spawns the drain
        # worker — no stack can enqueue transitions that then sit
        # undrained because nobody called start() (the canary's 17.4
        # caught exactly that: rows stuck 'queued' until shutdown)
        self._ensure_worker()
        return True

    async def flush(self, timeout: float) -> bool:
        """Await the drain of everything queued, bounded by ``timeout``;
        True when fully drained in budget (writes attempted — a
        dropped command still counts as drained; see
        :attr:`dropped_commands`).

        Lazily ensures the drain worker, so a writer that was never
        started still drains what was enqueued.
        """
        self._ensure_worker()
        try:
            async with asyncio.timeout(max(0.0, float(timeout))):
                await self._queue.join()
        except TimeoutError:
            return False
        return True

    @property
    def queue_depth(self) -> int:
        """Commands currently queued (the approach-to-bound signal)."""
        return self._queue.qsize()

    @property
    def healthy(self) -> bool:
        """True while the writer accepts commands (the fail-closed
        latch: False once the queue has overflowed, until hysteresis
        recovers it below half capacity)."""
        return not self._overflowed

    @property
    def dropped_commands(self) -> int:
        """Transition commands dropped after their write raised (or was
        cancelled mid-write) — the visible cost of never stalling the
        drain on a bad row."""
        return self._dropped_commands

    async def wait_recovered(self) -> None:
        """The recovery wake (10.3): parks until the hysteresis latch
        clears — the dispatch worker's pause, event-driven, never a
        poll. Returns immediately when healthy.

        The drain worker is ENSURED here (audit m7, 2026-12-10): an
        overflowed latch whose worker died left every later
        enqueue_nowait refusing BEFORE its own _ensure_worker — nothing
        respawned the drain, _recover_latch was unreachable, and the
        runner's dispatch worker parked on THIS wake forever, silently."""
        self._ensure_worker()  # self-guards once closed
        await self._recovered.wait()

    async def start(self) -> None:
        """Spawn the single drain worker; idempotent (the runner's
        lazy-worker precedent: a worker that died to an external
        cancellation is replaced here)."""
        self._ensure_worker()

    async def stop(self, timeout: float) -> bool:
        """Close the queue, drain within ``timeout``, retire the worker;
        True when fully drained.

        Idempotent and bounded: after the budget expires the worker is
        cancelled and reaped (an in-flight write lands in
        :attr:`dropped_commands`) — stop never hangs, and a writer that
        missed its budget reports False honestly instead of pretending
        it drained.
        """
        self._ensure_worker()
        self._closed = True
        worker = self._worker
        drained = True
        if worker is not None and not worker.done():
            self._signal_stop()
            try:
                async with asyncio.timeout(max(0.0, float(timeout))):
                    await worker
            except TimeoutError:
                drained = await self._reap(worker)
            except Exception:
                LOG.exception("task persistence drain worker failed during stop")
                drained = False
        return drained and self._queue.empty()

    # ------------------------------------------------------------- internals

    def _ensure_worker(self) -> None:
        """Spawn the single drain worker when absent or dead — the
        runner's lazy-lane precedent. Never spawns once closed."""
        if self._closed:
            return
        if self._worker is None or self._worker.done():
            self._worker = asyncio.get_running_loop().create_task(
                self._drain_loop(), name="task-execution-persist"
            )

    async def _drain_loop(self) -> None:
        """The single drain worker: pop one command, apply it, repeat.

        Never stalls on a bad row (a failing write is dropped and
        counted) and never busy-waits: it sleeps on ``queue.get``. It
        exits through ``stop``'s FIFO sentinel, or — when the queue was
        full at signal time — through the drained-and-closed check
        after each command. ``CancelledError`` propagates, but only
        after the in-flight command is completed (``task_done``) and
        counted dropped, so ``flush`` never hangs on a half-processed
        queue.
        """
        while True:
            item: ExecutionPersistenceCommand | _DrainStop = await self._queue.get()
            if isinstance(item, _DrainStop):
                self._queue.task_done()
                return
            try:
                await self._repository.transition(
                    item.execution_id,
                    item.state,
                    error=item.error,
                    result=item.result,
                    attempt_count=item.attempt_count,
                    started_at=item.started_at,
                    completed_at=item.completed_at,
                )
            except asyncio.CancelledError:
                self._dropped_commands += 1
                self._queue.task_done()
                LOG.warning(
                    "task persistence drain cancelled mid-write; command dropped: %s",
                    item.execution_id,
                )
                raise
            except Exception:
                self._dropped_commands += 1
                self._queue.task_done()
                LOG.exception(
                    "task execution transition %s -> %s failed; command dropped",
                    item.execution_id,
                    item.state,
                )
            else:
                self._queue.task_done()
                self._recover_latch()
            if self._closed and self._queue.empty():
                return

    def _recover_latch(self) -> None:
        """Hysteresis (§10.3): once the drain brings the queue below
        half capacity, the fail-closed latch clears and the writer
        accepts commands again. The latch never flaps on the boundary —
        it clears strictly below half, not at it."""
        if self._overflowed and self._queue.qsize() < self._recovery_depth:
            self._overflowed = False
            self._recovered.set()  # wake the parked dispatch pause
            LOG.info(
                "task persistence writer drained below %d commands; accepting again",
                self._recovery_depth,
            )

    def _signal_stop(self) -> None:
        """Wake a worker parked on an empty ``get()`` exactly once: the
        sentinel rides the FIFO behind any pending commands. When the
        queue is full the worker is mid-drain — no wake needed, it
        exits through the drained-and-closed check."""
        if self._wake_sent:
            return
        self._wake_sent = True
        # the queue being full here is fine: the worker is mid-drain and
        # will exit through the drained-and-closed check instead
        with contextlib.suppress(asyncio.QueueFull):
            self._queue.put_nowait(_DRAIN_STOP)

    async def _reap(self, worker: asyncio.Task[None]) -> bool:
        """Cancel and await an over-budget worker — bounded by the reap
        budget so shutdown never hangs on a repository that swallows
        cancellation. The in-flight command, if any, lands in
        :attr:`dropped_commands` through the drain loop's cancellation
        handler. Always False: the budget was missed."""
        worker.cancel()
        try:
            async with asyncio.timeout(_REAP_BUDGET_S):
                # return_exceptions=True: the worker's OWN cancellation
                # comes back as a result, while a cancellation of THIS
                # caller still propagates — CancelledError is never
                # swallowed here
                outcome = await asyncio.gather(worker, return_exceptions=True)
        except TimeoutError:
            LOG.error("task persistence drain worker ignored stop cancellation; abandoned")
            return False
        failure: BaseException | None = outcome[0] if outcome else None
        if isinstance(failure, BaseException) and not isinstance(failure, asyncio.CancelledError):
            LOG.error("task persistence drain worker exited with %r", failure)
        return False
