"""Overseer telemetry — bounded ingestion with a priority critical lane.

The data-flow contract (docs/plans/overseer-future-planned-lifecycle-
upgrade.md, "Performance and reliability"): bounded queues, observable
backpressure, prioritized CRITICAL security records, controlled
persistence writes, graceful degradation.

Two lanes, deliberately different backpressure contracts:

* ORDINARY records (``record``) ride the EXISTING ``PersistQueue``
  machinery — drop-newest above the cap, counted, exactly like the
  log/audit sinks. Every drop is additionally MARKED: one loss marker
  enters the critical lane so the persisted trail itself carries the
  loss (a marker only, never the dropped content).
* CRITICAL records (``record_critical``) enter a SMALL owned deque that
  NEVER silently drops: at capacity it raises :class:`TelemetryOverflow`
  (the EventBus control-plane discipline — pressure escalates to the
  caller instead of vanishing). A dedicated drain worker flushes the
  critical lane with the repository's batch write; persistence
  failures are counted and reported on raw stderr (the PersistQueue
  burst discipline), never swallowed.

Records accepted before ``start()`` stay queued and persist on the
first start (the boot-security-findings case: the Overseer constructs
before the database drain is armed). Loop-confined by design (the
tree's single-event-loop constraint): the guards are plain counters;
only the PersistQueue brings its own thread safety. Payloads are small
summaries the overseer itself builds — counters, ids, state names —
never message content or credentials.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
import time
from collections import deque
from typing import TYPE_CHECKING, Any

from libzentsuite.core._asyncutil import outer_cancel_pending
from libzentsuite.core._persist_queue import PersistQueue
from libzentsuite.core.errors import TelemetryOverflow

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["CRITICAL_LANE_CAP", "LOSS_MARKER_KIND", "OverseerTelemetry"]

LOG = logging.getLogger("libzent.overseer")

#: default capacity of the never-dropped critical lane (security
#: records are rare by construction: auth failures, identity drift)
CRITICAL_LANE_CAP = 256

#: the persisted loss marker's kind (source stays "overseer")
LOSS_MARKER_KIND = "telemetry_loss"

#: slots the critical lane keeps FREE for security records: loss
#: markers (ordinary-lane drop visibility) are lower-priority evidence
#: and must never take the last slot an auth failure needs
MARKER_RESERVE = 1


class OverseerTelemetry:
    """Bounded two-lane telemetry ingestion + write-through persistence."""

    def __init__(
        self,
        *,
        max_inflight: int = 10_000,
        critical_cap: int = CRITICAL_LANE_CAP,
        batch: int = 50,
        interval: float = 0.25,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if int(critical_cap) < 1:
            raise ValueError(f"critical_cap must be >= 1, got {critical_cap!r}")
        self._clock = clock
        self._batch = max(1, int(batch))
        self._interval = max(0.05, float(interval))
        self._critical_cap = int(critical_cap)
        self._ordinary = PersistQueue("overseer-telemetry", max_inflight=int(max_inflight))
        self._critical: deque[dict[str, Any]] = deque()
        self._repo: Any = None
        self._worker: asyncio.Task[None] | None = None
        self._stop_evt: asyncio.Event | None = None
        self._stopping = False
        #: visible-loss counters (stats() is the read surface)
        self._critical_refused = 0
        self._critical_lost = 0
        self._critical_written = 0
        self._marker_failures = 0
        #: one drain owner at a time — the worker and stop() both flush
        #: the critical lane; two concurrent flushers would peek the same
        #: batch (duplicate writes, interleaved pops)
        self._flush_lock = asyncio.Lock()

    # ----------------------------------------------------------- producers
    def record(self, entry: dict[str, Any]) -> None:
        """Queue one ORDINARY record; never blocks, never raises.

        Above the lane's cap the record is dropped from persistence and
        the loss becomes observable twice: the PersistQueue's
        ``dropped`` counter and a loss MARKER enqueued best-effort into
        the critical lane (the marker carries the counter, never the
        dropped content; a full critical lane counts ``marker_failures``
        instead).
        """
        stamped = {**entry, "ts": entry.get("ts", self._clock())}
        # put() reports the drop itself: the old shape took stats()
        # twice — two lock acquisitions per record, on the hot path
        # every component observation pays (audit 7.1, 2026-12-10)
        if not self._ordinary.put(stamped):
            if len(self._critical) < self._critical_cap - MARKER_RESERVE:
                self._critical.append(
                    {
                        "source": "overseer",
                        "kind": LOSS_MARKER_KIND,
                        "payload": {"ordinary_dropped": int(self._ordinary.dropped)},
                        "ts": self._clock(),
                    }
                )
            else:
                self._marker_failures += 1

    def record_critical(self, entry: dict[str, Any]) -> None:
        """Queue one CRITICAL record (security evidence); never drops.

        Raises :class:`TelemetryOverflow` when the critical lane is at
        capacity — the designed, visible backpressure. Callers surface
        the pressure (an incident, a log line); they never swallow it.
        """
        if len(self._critical) >= self._critical_cap:
            self._critical_refused += 1
            raise TelemetryOverflow(
                f"overseer telemetry critical lane is full "
                f"({self._critical_cap} records queued, "
                f"{self._critical_refused} refused total) — security "
                "records are being produced faster than they persist"
            )
        self._critical.append({**entry, "ts": entry.get("ts", self._clock())})

    def stats(self) -> dict[str, int]:
        """The observability surface: lane depths + every loss counter."""
        ordinary = self._ordinary.stats()
        return {
            "ordinary_dropped": int(ordinary["dropped"]),
            "ordinary_db_failures": int(ordinary["db_failures"]),
            "critical_queued": len(self._critical),
            "critical_refused": self._critical_refused,
            "critical_lost": self._critical_lost,
            "critical_written": self._critical_written,
            "marker_failures": self._marker_failures,
        }

    # ----------------------------------------------------------- lifecycle
    async def start(self, repo: Any) -> asyncio.Task[None] | None:
        """Start both drains: the PersistQueue worker + the critical
        lane's dedicated flusher (idempotent). ``repo`` is the
        ``OverseerTelemetryRepository`` (duck-typed: ``add``/``add_many``)."""
        if self._stopping:
            return self._worker
        self._repo = repo
        await self._ordinary.start(repo, batch=self._batch, interval=self._interval)
        if self._worker is not None and not self._worker.done():
            return self._worker
        self._stop_evt = asyncio.Event()
        self._worker = asyncio.get_running_loop().create_task(
            self._run(), name="overseer-telemetry-critical"
        )
        return self._worker

    async def stop(self, timeout: float = 5.0) -> None:
        """Bounded teardown: stop the critical flusher, flush what it
        still holds inline, then stop the PersistQueue (its own bounded
        join). Critical records that cannot be written within the budget
        are counted ``critical_lost`` and reported on raw stderr —
        visible loss, never silent (raising here would abort the
        caller's remaining shutdown steps, the PersistQueue contract).

        An OUTER cancellation propagates — but never before the ordinary
        lane is stopped: the database closes right after this step, and
        its PersistQueue must not outlive it. The critical lane keeps
        its unwritten entries queued (at-least-once): a later
        ``stop()`` finds them."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(timeout))
        worker, self._worker = self._worker, None
        self._stopping = True
        try:
            if worker is not None and self._stop_evt is not None:
                self._stop_evt.set()
                worker.cancel()
                await asyncio.wait({worker}, timeout=0.5)
                # asyncio.wait never raises the child's exception — the
                # old except Exception around it was unreachable, and a
                # failed flusher surfaced only as a GC-time "never
                # retrieved" warning. Retrieve it here, the evaluator's
                # join discipline (audit m3, 2026-12-10).
                if worker.done() and not worker.cancelled():
                    exc = worker.exception()
                    if exc is not None:
                        LOG.warning(
                            "telemetry critical flusher failed: %s: %s",
                            type(exc).__name__,
                            exc,
                        )
            if self._repo is None:
                # never started: queued records have no writer — count
                # them (visible), never pretend they were persisted
                self._count_critical_loss()
            else:
                await self._flush_critical(deadline)
        finally:
            # every exit that got this far stops the ordinary lane too —
            # a cancellation of the critical drain included
            try:
                await self._ordinary.stop(timeout=max(0.0, deadline - loop.time()))
            finally:
                self._stopping = False

    async def flush(self) -> None:
        """Drain the critical lane NOW (tests + evaluation boundaries).

        No deadline of its own: callers use it when they KNOW the lane
        is small; the worker and ``stop()`` use the budgeted variant.
        Never raises on write failure (counted, like the drain worker).
        Ends with a loop yield so the ORDINARY lane's PersistQueue
        worker (interval-driven) gets a scheduling slice too.
        """
        if self._repo is None:
            return  # nothing started — entries stay queued for start()
        deadline = asyncio.get_running_loop().time() + 30.0
        await self._flush_critical(deadline)
        await asyncio.sleep(0)
        await self._flush_critical(deadline)

    def count_unwritten(self) -> None:
        """Never-armed teardown: queued critical records have no writer —
        count them visibly instead of dropping them silently (a boot
        rollback before ``start()`` lands here; ``stop()`` covers the
        started case itself)."""
        self._count_critical_loss()

    # --------------------------------------------------------------- drain
    async def _run(self) -> None:
        """The critical-lane flusher (cooldown-resync loop shape: stop
        event + bounded wait + work, never a hot spin)."""
        assert self._stop_evt is not None
        while not self._stop_evt.is_set():
            try:
                await asyncio.wait_for(self._stop_evt.wait(), timeout=self._interval)
                return
            except TimeoutError:
                pass
            await self._flush_critical(asyncio.get_running_loop().time() + 5.0)

    async def _flush_critical(self, deadline: float) -> None:
        """Flush the critical lane until empty or the deadline passes.

        Entries are removed ONLY after their write returned (cancellation
        mid-write leaves them queued — at-least-once, the outbox rule);
        the per-item fallback retires each row the moment its outcome
        settles (landed or failed).
        One drain owner at a time (the lock): the worker and ``stop()``
        both reach this. The deadline binds the WRITE too — a write that
        outlives the remaining budget is abandoned and what remains
        unwritten is counted visibly, never silently.
        """
        async with self._flush_lock:
            while self._critical:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    self._count_critical_loss()
                    return
                batch = self._peek(self._critical, self._batch)
                try:
                    await asyncio.wait_for(self._write_critical(batch), timeout=remaining)
                except TimeoutError:
                    # the write outlived the budget: its fate is unknown,
                    # and the deadline has passed — what remains unwritten
                    # is counted visibly (never silent)
                    self._count_critical_loss()
                    return
                except asyncio.CancelledError:
                    # entries stay queued; an OUTER cancellation (this very
                    # flush being cancelled by its caller) must propagate —
                    # the budget-expiry path returns cleanly instead
                    if outer_cancel_pending(unknown=True):
                        raise
                    return
                for entry in batch:
                    self._release(entry)
                await asyncio.sleep(0)  # yield between batches (big drains)

    async def _write_critical(self, batch: list[dict[str, Any]]) -> None:
        """One critical batch: add_many, falling back per-item so one
        bad row never takes its neighbours down (PersistQueue shape)."""
        repo = self._repo
        assert repo is not None  # checked by every caller
        try:
            await repo.add_many(batch)
            self._critical_written += len(batch)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._write_each(repo, batch, exc)

    async def _write_each(self, repo: Any, batch: list[dict[str, Any]], cause: Exception) -> None:
        """Per-item fallback: a failure isolates to its row; a lost
        critical record is counted and said aloud (never silent). A row's
        outcome settles it at once — landed or failed — so a later row's
        timeout never recounts a settled one, and a failed row never
        blocks its neighbours' release."""
        for entry in batch:
            try:
                await repo.add(entry)
                self._critical_written += 1
                self._release(entry)
            except asyncio.CancelledError:
                raise
            except Exception:
                self._critical_lost += 1
                self._notify(cause if self._critical_lost == 1 else None)
                self._release(entry)  # retired: counted, never recounted or rewritten

    def _release(self, entry: dict[str, Any]) -> None:
        """Drop ``entry`` from the head of the lane: its write returned.

        Released only by identity and only at the head — a row the
        fallback already released is not popped again when the flush
        loop sweeps the rest of its batch.
        """
        if self._critical and self._critical[0] is entry:
            self._critical.popleft()

    def _count_critical_loss(self) -> None:
        """Budget exhausted (or no writer) with critical records queued:
        count + say so (raw stderr — the log bridge may be torn down)."""
        lost = len(self._critical)
        if not lost:
            return
        self._critical_lost += lost
        self._critical.clear()
        self._notify(RuntimeError(f"{lost} critical telemetry records unwritten"))

    def _notify(self, exc: BaseException | None) -> None:
        """One raw stderr one-liner per failure burst (reset never — the
        counter IS the record; the line is the attention getter)."""
        with contextlib.suppress(Exception):
            sys.stderr.write(
                f"[libzent] overseer telemetry critical lane lost a record"
                f"{' (' + str(exc) + ')' if exc else ''} — see stats()\n"
            )

    # ---------------------------------------------------------- properties
    @property
    def active(self) -> bool:
        """True while both drains accept work."""
        return self._ordinary.active and self._worker is not None and not self._worker.done()

    @staticmethod
    def _peek(lane: deque[dict[str, Any]], n: int) -> list[dict[str, Any]]:
        """First ``n`` entries of the lane WITHOUT popping them (they
        are removed only after their write returned)."""
        out: list[dict[str, Any]] = []
        for entry in lane:
            out.append(entry)
            if len(out) >= n:
                break
        return out
