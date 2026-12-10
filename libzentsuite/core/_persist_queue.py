"""Shared queued-persistence engine for the log and audit sinks.

``LogService`` and ``AuditRecorder`` previously carried ~100 duplicated
lines each of drain-worker machinery. This is the one implementation.

Contract (spec §29 — the record path never touches SQLite):

* :meth:`put` is thread-safe, never blocks, never raises. Above
  ``max_inflight`` queued items new ones are DROPPED from persistence only
  (and counted) so a wedged database can't balloon memory.
* ONE asyncio drain worker pulls up to ``batch`` items and writes them with
  the repository's ``add_many`` (ONE transaction + ONE prune per batch)
  when it has one, else item-by-item ``add``. If a batch write fails it is
  retried item-by-item so a single bad row cannot take its neighbours down;
  failures are counted and surface as one raw stderr line per burst
  (never through the logging machinery itself — that is the feedback loop
  this design exists to avoid).
* :meth:`stop` finishes the in-flight batch (bounded join), cancels a
  stuck worker, then drains whatever is left INLINE in original order
  (bounded by ``timeout``). A batch interrupted by cancellation is kept
  and written first, so shutdown loses nothing it had already dequeued.
"""

from __future__ import annotations

import asyncio
import contextlib
import queue
import sys
import threading
from typing import Any

from ._asyncutil import outer_cancel_pending

#: default cap on queued-but-undrained items
MAX_INFLIGHT = 10_000


class PersistQueue:
    """Thread-safe producer queue + one async batching drain worker."""

    def __init__(self, label: str, *, max_inflight: int = MAX_INFLIGHT) -> None:
        if int(max_inflight) < 1:
            raise ValueError(f"max_inflight must be >= 1, got {max_inflight!r}")
        self._label = label
        self._max = int(max_inflight)
        self._q: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._worker: asyncio.Task[None] | None = None
        self._stopping = False
        self._stopped = False
        self._draining: asyncio.Future[None] | None = None
        self._repo: Any = None
        self._batch = 50
        self._interval = 0.25  # floor below: 0 would busy-spin the loop
        self._carry: list[dict[str, Any]] = []  # dequeued, not yet written
        self._notified = False
        self.db_failures = 0
        self.dropped = 0

    # ----------------------------------------------------------- producers
    @property
    def active(self) -> bool:
        """True while a live worker is accepting records."""
        worker = self._worker
        return worker is not None and not worker.done()

    @property
    def stopped(self) -> bool:
        """True once a stop() completed: puts are counted dropped from then."""
        return self._stopped

    def put(self, item: dict[str, Any]) -> bool:
        """Enqueue one dict; check+put run under the lock so the cap and
        the stop flag are exact, not advisory.

        Returns True when the item was enqueued, False when it was
        counted dropped — the drop-detecting callers read this instead
        of taking stats() twice (one lock acquisition fewer on the
        recording path; audit 7.1, 2026-12-10)."""
        with self._lock:  # stop() flips _stopped under this lock then sweeps
            # the queue: every item either drains or is counted dropped
            if self._stopped:
                self.dropped += 1  # post-stop arrivals can never drain
                return False
            if self._q.qsize() >= self._max:
                self.dropped += 1
                return False
            self._q.put(item)
            return True

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"db_failures": self.db_failures, "dropped": self.dropped}

    # ----------------------------------------------------------- lifecycle
    async def start(
        self, repo: Any, *, batch: int = 50, interval: float = 0.25
    ) -> asyncio.Task[None] | None:
        """Spawn the worker (idempotent: a live worker is returned as-is)."""
        if repo is None:
            return self._worker
        if self.active:
            return self._worker
        if self._stopping:
            # a stop is still draining: wait it out, else clearing _stopping
            # here would RESURRECT the old worker's loop and two workers
            # would share the queue/_carry (order + duplication bugs).
            # Loop until the teardown actually finished — bailing after one
            # bounded join resurrected a second drainer whenever the drain
            # outlived the join budget (stop() is itself budget-bounded, so
            # this wait cannot hang on a sane repository).
            while self._stopping:
                draining = self._draining
                if draining is None:
                    break
                await asyncio.wait({asyncio.shield(draining)}, timeout=5.0)
            self._stopping = False
        self._stopped = False
        self._repo = repo
        self._batch = max(1, int(batch))
        self._interval = max(0.05, float(interval))
        self._worker = asyncio.get_running_loop().create_task(
            self._run(), name=f"{self._label}-persistence"
        )
        return self._worker

    async def stop(self, timeout: float = 5.0) -> None:
        """Stop accepting, finish the in-flight batch, drain the rest.
        Single-flight: a concurrent stop JOINS instead of returning early
        while the first still drains (an early return let callers close the
        DB under the live drainer).

        The joiner re-joins until the owner's teardown actually finishes,
        bounded by its own overall ``timeout`` budget (one bounded join
        used to return while the owner still drained — the caller then
        closed the DB under the drainer). If even the budgeted re-join
        loop expires, a LOUD raw-stderr warning is emitted and stop()
        returns WITHOUT raising: raising would abort the caller's own
        framework-cleanups (the next steps of Framework.shutdown still
        must run), so the warning is the contract — callers that see it
        must not close the database.

        Every remaining batch write is bounded by the time still left on
        the overall ``timeout`` budget — a slow/locked repository cannot
        stretch shutdown past it. Items still queued when the budget runs
        out are counted in ``dropped`` (visible via stats()).
        """
        if self._stopping:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + max(0.0, float(timeout))
            while self._stopping:
                draining = self._draining
                if draining is None:
                    break
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                await asyncio.wait({asyncio.shield(draining)}, timeout=remaining)
            if self._stopping:
                # judged: warn, don't raise (see docstring) — but make the
                # hazard impossible to miss on the console
                with contextlib.suppress(Exception):
                    sys.stderr.write(
                        f"[libzent] {self._label} persistence: stop"
                        f"() join timed out after {timeout:g}s while the "
                        f"owner's drain is still running — do NOT close "
                        f"the database under it (queued rows may be lost)"
                        "\n"
                    )
            return
        worker = self._worker
        if worker is None:
            # never started (or a previous stop already finished): still
            # flip the flags and sweep, so post-stop puts are counted
            # dropped instead of silently queueing forever
            with self._lock:
                self._stopped = True
                leftover = self._q.qsize()
                if leftover:
                    self.dropped += leftover
            if leftover:
                self._drain_counted()
            return
        self._worker = None  # put() callers stop enqueueing from now on
        self._stopping = True
        self._draining = asyncio.get_running_loop().create_future()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(timeout))
        try:
            # EVERYTHING that awaits sits inside the try: a stop() that is
            # itself cancelled mid-wait must still resolve ``_draining`` and
            # clear ``_stopping`` (a later stop joined a never-resolved
            # future and returned without draining; a later start() spun
            # forever on ``while self._stopping``) — and must not ORPHAN
            # the worker: the stop owns it until it terminates
            try:
                await asyncio.wait({worker}, timeout=min(0.5, max(0.0, float(timeout))))
            except asyncio.CancelledError:
                # asyncio.wait does not cancel the worker, and a retried
                # stop() finds ``_worker`` cleared and no-ops — cancel,
                # join, then propagate the caller's cancellation
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                raise
            worker.cancel()  # no-op when it already exited gracefully
            await asyncio.gather(worker, return_exceptions=True)
            await self._drain_inline(loop, deadline)
        finally:
            if not self._draining.done():
                self._draining.set_result(None)
            with self._lock:
                self._stopping = False
                self._stopped = True
                leftover = self._q.qsize()
                if leftover:
                    # stragglers that raced the inline drain can never be
                    # written now: count them, never lose them silently
                    self.dropped += leftover
            if leftover:
                self._drain_counted()

    async def _drain_inline(self, loop: asyncio.AbstractEventLoop, deadline: float) -> None:
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            batch = self._next_batch()
            if not batch:
                return
            try:
                await asyncio.wait_for(self._write(batch), timeout=remaining)
            except asyncio.CancelledError:
                # budget-exhaustion cancels the batch task; an OUTER cancel
                # (this stop() call itself being cancelled) must propagate —
                # swallowing it breaks asyncio.timeout/TaskGroup semantics
                with self._lock:  # count what never landed either way
                    self.dropped += len(self._carry) + self._q.qsize()
                self._drain_counted()
                self._carry = []
                if not outer_cancel_pending():
                    return  # our own wait_for timeout: clean stop
                raise
            except TimeoutError:
                with self._lock:
                    self.dropped += len(self._carry) + self._q.qsize()
                self._drain_counted()
                self._carry = []
                return
            await asyncio.sleep(0)  # yield between batches (big drains)
        leftover = len(self._carry) + self._q.qsize()
        if leftover:
            with self._lock:
                self.dropped += leftover
            self._drain_counted()
            self._carry = []

    # --------------------------------------------------------------- drain
    def _next_batch(self) -> list[dict[str, Any]]:
        """Carry-over first (order!), then up to ``batch`` queued items."""
        batch = self._carry
        self._carry = []
        while len(batch) < self._batch:
            try:
                batch.append(self._q.get_nowait())
            except queue.Empty:
                break
        return batch

    async def _run(self) -> None:
        while not self._stopping:
            batch = self._next_batch()
            if batch:
                await self._write(batch)
                await asyncio.sleep(0)
            else:
                await asyncio.sleep(self._interval)

    async def _write(self, batch: list[dict[str, Any]]) -> None:
        """Persist one batch; never raises except to propagate cancellation
        (the batch is then kept in ``_carry`` for the inline drain)."""
        repo = self._repo
        self._carry = batch  # visible to stop() if we are cancelled mid-write
        try:
            add_many = getattr(repo, "add_many", None)
            # no size gate: a single-row batch rides the same ONE-transaction
            # add_many — per-row add() paid BEGIN+INSERT+prune+COMMIT each,
            # and with a sub-second interval the steady state IS batches of
            # exactly one (audit 3.1, 2026-12-10)
            if add_many is not None:
                try:
                    await add_many(batch)
                    self._notified = False  # burst over: next failure logs
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await self._write_each(repo, batch)  # isolate the bad row
            else:
                await self._write_each(repo, batch)
            self._carry = []
        except asyncio.CancelledError:
            raise

    async def _write_each(self, repo: Any, batch: list[dict[str, Any]]) -> None:
        while batch:
            item = batch[0]
            try:
                await repo.add(item)
                self._notified = False
            except asyncio.CancelledError:
                raise  # batch[0] never landed: it stays for the re-drain
            except Exception as exc:
                with self._lock:
                    self.db_failures += 1
                self._notify(exc)
            # remove ONLY after add() returned/failed-for-good: a cancellation
            # mid-batch must not leave committed rows in _carry (the inline
            # drain would re-write them -> duplicate rows)
            batch.pop(0)

    def _drain_counted(self) -> None:
        """Empty the queue after counting it dropped (restart hygiene:
        a restarted worker must not re-write rows already counted lost)."""
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                return

    def _notify(self, exc: BaseException) -> None:
        """One raw stderr one-liner per failure BURST (reset on success)."""
        if self._notified:
            return
        self._notified = True
        # even stderr must never break the drain
        with contextlib.suppress(Exception):
            sys.stderr.write(
                f"[libzent] {self._label} persistence failing: "
                f"{type(exc).__name__}: {exc} "
                "(further errors counted silently)\n"
            )


__all__ = ["MAX_INFLIGHT", "PersistQueue"]
