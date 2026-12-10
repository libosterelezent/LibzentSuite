"""Task execution persistence writer tests (Stage 1, addendum §10.2/§10.3).

Deterministic and offline over a disposable file database (the
test_task_executions.py _DbCase precedent) and gated fakes (the
runner-test precedent: asyncio events and conditions as gates — never
wall-clock sleeps). Covers the durable acceptance write (and its
failure propagation), the queued-transition round trip, the lazy
(never-started) drain contract, the bounded queue's fail-closed latch
with hysteresis, the drop-and-continue drain on a failing write, and
bounded stop (drain, missed budget, closed refusal). NEVER touches
the real ``state/`` directory.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any

from libzentsuite.core.task_runtime.persistence import (
    ExecutionPersistenceCommand,
    TaskExecutionWriter,
)
from libzentsuite.database.db import Database


def _entry(**overrides: Any) -> dict[str, Any]:
    """The canonical write-side entry (the repository-test precedent)."""
    base = {
        "id": "exec-001",
        "plugin_id": "example_plugin",
        "task_id": "collect_data",
        "definition_version": 1,
        "account_id": "alpha",
        "state": "queued",
        "payload": {"target": "example"},
        "correlation_id": "corr-1",
    }
    base.update(overrides)
    return base


class GatedRepository:
    """A repository-seam fake whose transitions the test releases in
    steps: ``release(n)`` lets the next n through, then the gate closes
    again. Every state change is observable through a condition, so
    tests sequence the drain deterministically (events and pumps only).
    """

    def __init__(self) -> None:
        self._gate = asyncio.Event()
        self._passes = 0
        self._cond = asyncio.Condition()
        self.calls = 0
        self.completed = 0
        self.transitions: list[tuple[str, str]] = []
        self.entries: list[dict[str, Any]] = []

    async def create(self, entry: dict[str, Any]) -> None:
        self.entries.append(entry)

    async def transition(
        self,
        execution_id: str,
        state: str,
        *,
        error: str = "",
        result: Any = None,
        attempt_count: int | None = None,
        started_at: float | None = None,
        completed_at: float | None = None,
    ) -> None:
        self.transitions.append((execution_id, state))
        async with self._cond:
            self.calls += 1
            self._cond.notify_all()
        while True:
            await self._gate.wait()
            if self._passes > 0:
                self._passes -= 1
                if self._passes == 0:
                    self._gate.clear()
                break
        async with self._cond:
            self.completed += 1
            self._cond.notify_all()

    def release(self, passes: int) -> None:
        """Let the next ``passes`` transitions through, then re-close."""
        self._passes += passes
        self._gate.set()

    def open_all(self) -> None:
        """Unblock everything (teardown safety)."""
        self._passes = 10**9
        self._gate.set()

    async def wait_calls(self, n: int) -> None:
        """Await the n-th transition entering the repository."""
        async with self._cond:
            await self._cond.wait_for(lambda: self.calls >= n)

    async def wait_completed(self, n: int) -> None:
        """Await the n-th transition returning from the repository."""
        async with self._cond:
            await self._cond.wait_for(lambda: self.completed >= n)


class _WriterCase(unittest.IsolatedAsyncioTestCase):
    """A disposable file database plus tracked writers, unblocked and
    stopped on teardown so no drain worker outlives its loop."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="task-writer-")
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "writer.db")
        self._writers: list[TaskExecutionWriter] = []
        self._gates: list[GatedRepository] = []

    async def asyncSetUp(self) -> None:
        self.db = Database(self.path)
        await self.db.connect()
        self.addCleanup(self._close)

    async def _close(self) -> None:
        for gate in self._gates:
            gate.open_all()
        for writer in self._writers:
            await writer.stop(timeout=5.0)
        await self.db.close()

    def make_writer(self, **config: Any) -> TaskExecutionWriter:
        """A writer over the REAL repository, stopped on teardown."""
        writer = TaskExecutionWriter(self.db.task_executions, **config)
        self._writers.append(writer)
        return writer

    def make_gated(self, **config: Any) -> tuple[TaskExecutionWriter, GatedRepository]:
        """A writer over a gated fake, unblocked and stopped on teardown."""
        gate = GatedRepository()
        self._gates.append(gate)
        writer = TaskExecutionWriter(gate, **config)
        self._writers.append(writer)
        return writer, gate


class DurableAcceptanceTests(_WriterCase):
    """create() is the awaited initial row (§10.3)."""

    async def test_create_lands_the_row(self) -> None:
        writer = self.make_writer()
        await writer.create(_entry())
        row = await self.db.task_executions.get("exec-001")
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["plugin_id"], "example_plugin")
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["payload"], {"target": "example"})
        self.assertEqual(row["attempt_count"], 1)

    async def test_create_failure_propagates(self) -> None:
        # a create that cannot commit must reject the submission (the
        # runner's contract), so the exception propagates — never queued
        writer = self.make_writer()
        with self.assertRaises(ValueError):
            await writer.create(_entry(payload={"bad": object()}))


class QueuedTransitionTests(_WriterCase):
    """Enqueued transitions land as repository rows through flush."""

    async def test_transitions_land_with_all_fields(self) -> None:
        writer = self.make_writer()
        await writer.create(_entry())
        self.assertTrue(
            writer.enqueue_nowait(
                ExecutionPersistenceCommand("exec-001", "running", started_at=1000.0)
            )
        )
        self.assertTrue(
            writer.enqueue_nowait(
                ExecutionPersistenceCommand(
                    "exec-001",
                    "succeeded",
                    result={"records": 42},
                    completed_at=2000.0,
                    attempt_count=3,
                )
            )
        )
        self.assertTrue(await writer.flush(timeout=5.0))
        row = await self.db.task_executions.get("exec-001")
        assert row is not None
        self.assertEqual(row["state"], "succeeded")
        self.assertEqual(row["result"], {"records": 42})
        self.assertEqual(row["error"], "")
        self.assertEqual(row["started_at"], 1000.0)
        self.assertEqual(row["completed_at"], 2000.0)
        self.assertEqual(row["attempt_count"], 3)
        self.assertEqual(writer.queue_depth, 0)

    async def test_failed_transition_error_lands(self) -> None:
        writer = self.make_writer()
        await writer.create(_entry())
        self.assertTrue(
            writer.enqueue_nowait(
                ExecutionPersistenceCommand(
                    "exec-001",
                    "failed",
                    error="ValueError: bad input",
                    completed_at=2001.0,
                )
            )
        )
        self.assertTrue(await writer.flush(timeout=5.0))
        row = await self.db.task_executions.get("exec-001")
        assert row is not None
        self.assertEqual(row["state"], "failed")
        self.assertIn("ValueError", row["error"])

    async def test_flush_with_nothing_queued_is_trivially_drained(self) -> None:
        writer = self.make_writer()
        self.assertTrue(await writer.flush(timeout=1.0))
        self.assertEqual(writer.queue_depth, 0)


class LazyWriterTests(_WriterCase):
    """The never-started writer: enqueue still queues; flush drains."""

    async def test_enqueue_then_flush_without_start(self) -> None:
        writer = self.make_writer()
        await writer.create(_entry())
        self.assertTrue(writer.enqueue_nowait(ExecutionPersistenceCommand("exec-001", "running")))
        self.assertEqual(writer.queue_depth, 1)
        self.assertTrue(await writer.flush(timeout=5.0))
        row = await self.db.task_executions.get("exec-001")
        assert row is not None
        self.assertEqual(row["state"], "running")
        self.assertEqual(writer.queue_depth, 0)


class BoundedQueueTests(_WriterCase):
    """The fail-closed latch with hysteresis (§10.3)."""

    async def test_full_queue_fails_closed_and_recovers_below_half(self) -> None:
        writer, gate = self.make_gated(max_queued=4)
        # fill without any worker running: the first four land, the
        # fifth is the overflow that trips the latch (deterministic —
        # no drain worker exists until start/flush)
        for n in range(4):
            self.assertTrue(
                writer.enqueue_nowait(ExecutionPersistenceCommand(f"exec-{n}", "running"))
            )
        self.assertFalse(writer.enqueue_nowait(ExecutionPersistenceCommand("exec-4", "running")))
        self.assertFalse(writer.healthy)

        # the drain starts and parks on the first command's gate
        await writer.start()
        await gate.wait_calls(1)
        # room exists (three queued, one in flight) but the latch
        # holds: hysteresis refuses above half capacity
        self.assertFalse(writer.enqueue_nowait(ExecutionPersistenceCommand("exec-5", "running")))
        self.assertFalse(writer.healthy)

        # exactly at half (two queued, one in flight): still refused
        gate.release(1)
        await gate.wait_calls(2)
        self.assertFalse(writer.enqueue_nowait(ExecutionPersistenceCommand("exec-6", "running")))
        self.assertFalse(writer.healthy)

        # below half: the latch clears while the last original command
        # is still in flight — recovery is below-half, not full drain
        gate.release(2)
        await gate.wait_calls(4)
        self.assertTrue(writer.healthy)
        self.assertTrue(writer.enqueue_nowait(ExecutionPersistenceCommand("exec-7", "running")))
        gate.release(2)
        self.assertTrue(await writer.flush(timeout=5.0))
        self.assertEqual(gate.completed, 5)
        self.assertEqual(len(gate.transitions), 5)
        self.assertEqual(writer.queue_depth, 0)


class DroppedCommandTests(_WriterCase):
    """A failing write is dropped, counted, logged — the drain continues."""

    async def test_unknown_row_is_dropped_and_drain_continues(self) -> None:
        writer = self.make_writer()
        await writer.create(_entry())
        # the first command targets a row that does not exist: the
        # shipped repository raises DatabaseError — dropped, not fatal
        with self.assertLogs("libzent.tasks", level="ERROR"):
            self.assertTrue(
                writer.enqueue_nowait(ExecutionPersistenceCommand("no-such-row", "running"))
            )
            self.assertTrue(
                writer.enqueue_nowait(
                    ExecutionPersistenceCommand("exec-001", "running", started_at=1000.0)
                )
            )
            self.assertTrue(await writer.flush(timeout=5.0))
        row = await self.db.task_executions.get("exec-001")
        assert row is not None
        self.assertEqual(row["state"], "running")
        self.assertEqual(row["started_at"], 1000.0)
        self.assertEqual(writer.dropped_commands, 1)
        self.assertEqual(writer.queue_depth, 0)


class StopTests(_WriterCase):
    """Bounded shutdown: drain within the budget, or report the miss."""

    async def test_stop_drains_pending_commands_within_the_budget(self) -> None:
        writer = self.make_writer()
        await writer.create(_entry())
        for _ in range(3):
            self.assertTrue(
                writer.enqueue_nowait(ExecutionPersistenceCommand("exec-001", "running"))
            )
        self.assertTrue(await writer.stop(timeout=5.0))
        self.assertEqual(writer.queue_depth, 0)
        row = await self.db.task_executions.get("exec-001")
        assert row is not None
        self.assertEqual(row["state"], "running")
        # closed: no new commands
        self.assertFalse(writer.enqueue_nowait(ExecutionPersistenceCommand("exec-001", "running")))

    async def test_stop_without_start_still_drains(self) -> None:
        writer = self.make_writer()
        await writer.create(_entry())
        self.assertTrue(writer.enqueue_nowait(ExecutionPersistenceCommand("exec-001", "running")))
        self.assertTrue(await writer.stop(timeout=5.0))
        row = await self.db.task_executions.get("exec-001")
        assert row is not None
        self.assertEqual(row["state"], "running")

    async def test_stop_reports_a_missed_budget(self) -> None:
        writer, gate = self.make_gated()
        self.assertTrue(writer.enqueue_nowait(ExecutionPersistenceCommand("exec-1", "running")))
        self.assertTrue(writer.enqueue_nowait(ExecutionPersistenceCommand("exec-2", "running")))
        await writer.start()
        await gate.wait_calls(1)  # the worker is mid-write, parked at the gate
        self.assertFalse(await writer.stop(timeout=0.0))
        self.assertEqual(writer.dropped_commands, 1)  # the in-flight write, cancelled
        self.assertEqual(writer.queue_depth, 2)  # exec-2 and the exit sentinel remain


class StartTests(_WriterCase):
    async def test_start_is_idempotent(self) -> None:
        writer = self.make_writer()
        await writer.start()
        await writer.start()
        workers = [t for t in asyncio.all_tasks() if t.get_name() == "task-execution-persist"]
        self.assertEqual(len(workers), 1)

    async def test_wait_recovered_respawns_a_dead_drain_worker(self) -> None:
        """m7 (audit 2026-12-10): an overflowed latch whose drain worker
        died left every later enqueue refusing BEFORE its own ensure —
        nothing respawned the drain, the latch was unreachable, and the
        runner's dispatch parked on wait_recovered forever."""
        writer, gate = self.make_gated(max_queued=1)
        self.assertTrue(writer.enqueue_nowait(ExecutionPersistenceCommand("e1", "e1", "running")))
        await gate.wait_calls(1)  # the worker popped e1 and parks in the gate
        self.assertTrue(
            writer.enqueue_nowait(ExecutionPersistenceCommand("e2", "e2", "succeeded"))
        )
        # the queue (max 1) is full: the next command trips the latch
        self.assertFalse(
            writer.enqueue_nowait(ExecutionPersistenceCommand("e3", "e3", "failed"))
        )
        self.assertFalse(writer.healthy)
        # the worker dies externally (a cancellation the writer cannot see)
        worker = writer._worker
        assert worker is not None
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass
        # the fix: the recovery wake ENSURES a fresh drain — it pops
        # e2, the gate lets it through, and the hysteresis clears
        gate.release(2)
        await asyncio.wait_for(writer.wait_recovered(), timeout=5.0)
        self.assertTrue(writer.healthy)


if __name__ == "__main__":
    unittest.main()
