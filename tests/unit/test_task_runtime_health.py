"""The Task Runtime's health snapshot tests (Stage 4, addendum 14).

Deterministic and offline: the real TaskRunner with a recording bus,
a fake persistence writer where the latch matters, and assertions on
the snapshot's counts, stamps, and lifecycle states. The adapter's
verdict ladder lives with the Overseer's tests (test_overseer_).
"""

from __future__ import annotations

import asyncio
import unittest
from typing import Any

from libzentsuite.core.task_runtime.context import TaskContext
from libzentsuite.core.task_runtime.definitions import (
    TaskDefinition,
    TaskExecutionPolicy,
)
from libzentsuite.core.task_runtime.health import TaskRunnerHealth
from libzentsuite.core.task_runtime.registry import TaskRegistry
from libzentsuite.core.task_runtime.runner import TaskRunner
from libzentsuite.core.task_runtime.schedules import Recurrence


class FakeBus:
    """The bus seam, recorded (the runner test precedent)."""

    def __init__(self) -> None:
        self.events: list[Any] = []

    def publish_nowait(self, event: Any) -> asyncio.Task[None] | None:
        self.events.append(event)
        return None


class FakePersistence:
    """The persistence seam, double-style (the Stage-1 fake): the
    health surface is the point here."""

    def __init__(self, *, healthy: bool = True, queue_depth: int = 0) -> None:
        self.created: list[dict[str, Any]] = []
        self._healthy = healthy
        self._recovered = asyncio.Event()
        if healthy:
            self._recovered.set()
        self.queue_depth = queue_depth

    @property
    def healthy(self) -> bool:
        return self._healthy

    @healthy.setter
    def healthy(self, value: bool) -> None:
        self._healthy = value
        if value:
            self._recovered.set()
        else:
            self._recovered.clear()

    async def wait_recovered(self) -> None:
        await self._recovered.wait()

    async def create(self, entry: dict[str, Any]) -> None:
        self.created.append(entry)

    def enqueue_nowait(self, command: Any) -> bool:
        return True

    async def flush(self, timeout: float) -> bool:
        return True

    async def start(self) -> None:
        return None

    async def stop(self, timeout: float) -> bool:
        return True


def _definition(**overrides: Any) -> TaskDefinition:
    """A recurrence-capable, account-free stand-in (the scheduling
    test convention; the bare policy pins the real default)."""
    policy = overrides.pop("policy", None)
    overrides.setdefault("recurrence_allowed", True)
    return TaskDefinition(
        id=overrides.pop("task_id", "collect_data"),
        name="Collect Data",
        callable=overrides.pop("callable", _ok),
        plugin_id="example_plugin",
        execution_policy=policy
        if policy is not None
        else TaskExecutionPolicy(requires_account=False),
        **overrides,
    )


async def _ok(ctx: TaskContext, payload: Any) -> Any:
    return "done"


class HealthSourceTests(unittest.IsolatedAsyncioTestCase):
    """The snapshot's FACTS; the Overseer derives the verdicts."""

    def setUp(self) -> None:
        self.bus = FakeBus()
        self.registry = TaskRegistry()
        self.runner: TaskRunner | None = None
        self.addAsyncCleanup(self._stop)

    def make_runner(self, *definitions: TaskDefinition, **config: Any) -> TaskRunner:
        for definition in definitions:
            self.registry.register(definition)
        self.runner = TaskRunner(self.registry, self.bus, **config)
        return self.runner

    async def _stop(self) -> None:
        if self.runner is not None:
            await self.runner.stop(timeout=2.0)

    async def test_a_fresh_runner_snapshots_clean(self) -> None:
        runner = self.make_runner(_definition())
        snap = runner.health_source()
        self.assertIsInstance(snap, TaskRunnerHealth)
        self.assertEqual(snap.state, "running")
        self.assertEqual(snap.queue_depth, 0)
        self.assertEqual(snap.running_count, 0)
        self.assertEqual(snap.scheduled_count, 0)
        self.assertEqual(snap.blocked_schedule_count, 0)
        self.assertEqual(snap.consecutive_dispatch_rejections, 0)
        # no writer configured: the in-memory posture reads healthy
        self.assertEqual(snap.persistence_queue_depth, 0)
        self.assertTrue(snap.persistence_healthy)
        self.assertIsNone(snap.last_event_at)
        self.assertIsNone(snap.last_dispatch_at)
        self.assertIsNone(snap.last_completion_at)
        self.assertIsNone(snap.oldest_queued_age_s)
        self.assertIsNone(snap.oldest_running_age_s)
        self.assertIsNotNone(snap.observed_at)

    async def test_the_writer_surface_mirrors_into_the_snapshot(self) -> None:
        writer = FakePersistence(healthy=False, queue_depth=7)
        runner = self.make_runner(_definition(), persistence=writer)
        snap = runner.health_source()
        self.assertFalse(snap.persistence_healthy)
        self.assertEqual(snap.persistence_queue_depth, 7)

    async def test_execution_counts_and_stamps_track_the_lifecycle(self) -> None:
        gate = asyncio.Event()

        async def gated(ctx: TaskContext, payload: Any) -> Any:
            await gate.wait()
            return "done"

        runner = self.make_runner(_definition(callable=gated))
        first = await runner.submit("example_plugin", "collect_data", payload={})
        await asyncio.sleep(0.05)  # let the worker dispatch
        snap = runner.health_source()
        self.assertEqual(snap.running_count, 1)
        self.assertEqual(snap.queue_depth, 0)
        self.assertIsNotNone(snap.last_dispatch_at)
        self.assertIsNotNone(snap.last_event_at)
        gate.set()
        await runner.wait(first.execution_id or "")
        snap = runner.health_source()
        self.assertEqual(snap.running_count, 0)
        self.assertIsNotNone(snap.last_completion_at)

    async def test_a_parked_second_submission_counts_as_queued(self) -> None:
        gate = asyncio.Event()

        async def gated(ctx: TaskContext, payload: Any) -> Any:
            await gate.wait()
            return "done"

        runner = self.make_runner(
            _definition(
                callable=gated,
                policy=TaskExecutionPolicy(max_concurrency=1, requires_account=False),
            )
        )
        await runner.submit("example_plugin", "collect_data", payload={})
        second = await runner.submit("example_plugin", "collect_data", payload={})
        await asyncio.sleep(0.05)
        snap = runner.health_source()
        self.assertEqual(snap.running_count, 1)
        # the second parks in the definition's bucket, its state stays
        # QUEUED - the snapshot counts RECORDS, never queue entries
        self.assertEqual(snap.queue_depth, 1)
        self.assertIsNotNone(snap.oldest_queued_age_s)
        self.assertGreaterEqual(snap.oldest_queued_age_s or 0.0, 0.0)
        gate.set()
        await runner.wait(second.execution_id or "")
    async def test_oldest_queued_age_reports_the_oldest_not_the_newest(self) -> None:
        """M2 (audit 2026-12-09): the guard kept the MINIMUM age, so a
        genuine dispatch stall with continued submissions read young —
        the Overseer's dispatch-stall derivation could never fire
        exactly when it mattered."""
        gate = asyncio.Event()

        async def gated(ctx: TaskContext, payload: Any) -> Any:
            await gate.wait()
            return "done"

        runner = self.make_runner(
            _definition(
                callable=gated,
                policy=TaskExecutionPolicy(max_concurrency=1, requires_account=False),
            )
        )
        first = await runner.submit("example_plugin", "collect_data", payload={})
        stale = await runner.submit("example_plugin", "collect_data", payload={})
        fresh = await runner.submit("example_plugin", "collect_data", payload={})
        await asyncio.sleep(0.05)
        snap = runner.health_source()
        self.assertEqual(snap.queue_depth, 2)  # stale + fresh park; first runs
        # backdate the OLDER parked record by 100s — deterministic, no
        # wall-clock wait
        record = runner._records[stale.execution_id or ""]
        record.queued_monotonic = (record.queued_monotonic or time.monotonic()) - 100.0
        snap = runner.health_source()
        self.assertGreater(snap.oldest_queued_age_s or 0.0, 99.0)
        gate.set()
        await runner.wait(first.execution_id or "")
        await runner.wait(stale.execution_id or "")
        await runner.wait(fresh.execution_id or "")

    async def test_rejections_accumulate_and_an_acceptance_resets(self) -> None:
        runner = self.make_runner(_definition())
        for _ in range(3):
            await runner.submit("example_plugin", "unknown-task", payload={})
        snap = runner.health_source()
        self.assertEqual(snap.consecutive_dispatch_rejections, 3)
        accepted = await runner.submit("example_plugin", "collect_data", payload={})
        snap = runner.health_source()
        self.assertEqual(snap.consecutive_dispatch_rejections, 0)
        await runner.wait(accepted.execution_id or "")

    async def test_schedule_counts_surface_live_schedules(self) -> None:
        runner = self.make_runner(_definition())
        submission = await runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=60.0),
        )
        self.assertTrue(submission.accepted)
        snap = runner.health_source()
        self.assertEqual(snap.scheduled_count, 1)
        self.assertEqual(snap.blocked_schedule_count, 0)

    async def test_a_blocked_schedule_counts(self) -> None:
        # the bare policy keeps requires_account at its real default:
        # every admission is refused, the escalation BLOCKS (6.3)
        runner = self.make_runner(_definition(policy=TaskExecutionPolicy()))
        submission = await runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(
                every_s=0.01,
                max_consecutive_rejections=1,
                max_dispatch_backoff_s=0.01,
            ),
        )
        self.assertTrue(submission.accepted)
        await asyncio.sleep(0.1)  # the escalation window
        snap = runner.health_source()
        self.assertEqual(snap.scheduled_count, 1)
        self.assertEqual(snap.blocked_schedule_count, 1)

    async def test_a_stopped_runner_reports_its_lifecycle(self) -> None:
        runner = self.make_runner(_definition())
        await runner.stop(timeout=2.0)
        snap = runner.health_source()
        self.assertEqual(snap.state, "stopped")


if __name__ == "__main__":
    unittest.main()
