"""The recurrence engine's tests (Stage 3, addendum sections 3-8).

Deterministic and offline: the real TaskRunner with a recording bus,
tiny recurrence intervals (10-50 ms) keep the timer's real waits
fast — assertions land on counts and states, never on timing.
"""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any

from libzentsuite.core.task_runtime.context import TaskContext
from libzentsuite.core.task_runtime.definitions import (
    TaskDefinition,
    TaskExecutionPolicy,
)
from libzentsuite.core.task_runtime.events import (
    TaskScheduleCreated,
    TaskScheduleDue,
    TaskScheduleOccurrenceSubmitted,
)
from libzentsuite.core.task_runtime.registry import TaskRegistry
from libzentsuite.core.task_runtime.runner import TaskRunner
from libzentsuite.core.task_runtime.schedules import (
    Recurrence,
    RecurrenceMode,
    ScheduleFailurePolicy,
    TaskScheduleState,
)


class FakeBus:
    """The bus seam, recorded."""

    def __init__(self) -> None:
        self.events: list[Any] = []

    def publish_nowait(self, event: Any) -> asyncio.Task[None] | None:
        self.events.append(event)
        return None

    def of(self, event_type: type) -> list[Any]:
        return [e for e in self.events if isinstance(e, event_type)]


def _definition(
    plugin_id: str = "example_plugin",
    policy: TaskExecutionPolicy | None = None,
    **overrides: Any,
) -> TaskDefinition:
    """A recurrence-capable, account-free stand-in: the execution
    policy admits account-less submissions (the real default demands
    an account — the escalation test pins that), and the recurrence
    capability defaults off in production."""
    overrides.setdefault("recurrence_allowed", True)
    if policy is None:
        policy = TaskExecutionPolicy(requires_account=False)
    return TaskDefinition(
        id=overrides.pop("task_id", "collect_data"),
        name="Collect Data",
        callable=overrides.pop("callable", _ok),
        plugin_id=plugin_id,
        execution_policy=policy,
        **overrides,
    )


async def _ok(ctx: TaskContext, payload: Any) -> Any:
    return "done"


def _utc_after(seconds: float) -> datetime:
    """A tz-aware UTC instant `seconds` from now (recurrence windows)."""
    return datetime.now(timezone.utc) + timedelta(seconds=seconds)


class SchedulerTestCase(unittest.IsolatedAsyncioTestCase):
    """A fresh registry, runner, and scheduler per test; the runner
    stops on teardown so nothing outlives its loop."""

    def setUp(self) -> None:
        self.bus = FakeBus()
        self.registry = TaskRegistry()
        self.runner: TaskRunner | None = None
        # every test drains its runner: nothing outlives the loop
        self.addAsyncCleanup(self._stop)

    def make_runner(self, *definitions: TaskDefinition) -> TaskRunner:
        for definition in definitions:
            self.registry.register(definition)
        self.runner = TaskRunner(self.registry, self.bus)
        return self.runner

    async def _stop(self) -> None:
        if self.runner is not None:
            await self.runner.stop(timeout=2.0)


class ScheduleCreationTests(SchedulerTestCase):
    """Section 4: the surface and its rejections."""

    async def test_a_recurring_schedule_dispatches_through_the_runner(self) -> None:
        calls: list[int] = []

        async def collect(ctx: TaskContext, payload: Any) -> Any:
            calls.append(1)
            return "done"

        runner = self.make_runner(_definition(callable=collect))
        submission = runner.schedule(
            "example_plugin",
            "collect_data",
            payload={"n": 1},
            recurrence=Recurrence(every_s=0.01),
        )
        self.assertTrue(submission.accepted)
        self.assertIs(submission.state, TaskScheduleState.ACTIVE)
        await asyncio.sleep(0.15)  # several 10ms intervals
        self.assertGreaterEqual(len(calls), 2)
        schedule = runner.get_schedule(submission.schedule_id or "")
        self.assertIsNotNone(schedule)
        self.assertGreaterEqual(schedule.occurrence_count if schedule else 0, len(calls))

    async def test_a_task_without_the_capability_is_refused(self) -> None:
        runner = self.make_runner(_definition(recurrence_allowed=False))
        submission = runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=1.0),
        )
        self.assertFalse(submission.accepted)
        self.assertIn("recurrence_allowed", submission.rejection_reason or "")

    async def test_an_unknown_task_is_refused(self) -> None:
        runner = self.make_runner()
        submission = runner.schedule(
            "example_plugin",
            "nope",
            payload={},
            recurrence=Recurrence(every_s=1.0),
        )
        self.assertFalse(submission.accepted)

    async def test_a_duplicate_schedule_id_is_refused(self) -> None:
        runner = self.make_runner(_definition())
        first = runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=60.0),
            schedule_id="fixed-id",
        )
        self.assertTrue(first.accepted)
        second = runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=60.0),
            schedule_id="fixed-id",
        )
        self.assertFalse(second.accepted)


class ScheduleLifecycleTests(SchedulerTestCase):
    """Sections 6.3 and 8: the state machine and the policies."""

    async def test_cancel_stops_future_occurrences(self) -> None:
        calls: list[int] = []

        async def collect(ctx: TaskContext, payload: Any) -> Any:
            calls.append(1)
            return None

        runner = self.make_runner(_definition(callable=collect))
        submission = runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=0.05),
        )
        await asyncio.sleep(0.02)  # at most one occurrence
        result = runner.cancel_schedule(submission.schedule_id or "")
        self.assertTrue(result.accepted)
        # an occurrence admitted just before the cancel may still be
        # finishing (the runner completes admitted work) — let the
        # in-flight drain, then the count must freeze
        await asyncio.sleep(0.05)
        count = len(calls)
        await asyncio.sleep(0.15)
        self.assertEqual(len(calls), count)  # nothing further dispatched

    async def test_pause_and_resume_control_dispatch(self) -> None:
        calls: list[int] = []

        async def collect(ctx: TaskContext, payload: Any) -> Any:
            calls.append(1)
            return None

        runner = self.make_runner(_definition(callable=collect))
        submission = runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=0.01),
        )
        await asyncio.sleep(0.06)
        runner.pause_schedule(submission.schedule_id or "")
        # an occurrence admitted just before the pause may still finish
        # (a pause stops dispatch, not admitted executions) — let the
        # in-flight drain, then the count must freeze
        await asyncio.sleep(0.05)
        paused_count = len(calls)
        await asyncio.sleep(0.15)
        self.assertEqual(len(calls), paused_count)  # paused: no dispatch
        runner.resume_schedule(submission.schedule_id or "")
        await asyncio.sleep(0.06)
        self.assertGreater(len(calls), paused_count)  # resumed

    async def test_the_failure_policy_pauses_on_failure(self) -> None:
        async def failing(ctx: TaskContext, payload: Any) -> Any:
            raise RuntimeError("boom")

        runner = self.make_runner(_definition(callable=failing))
        submission = runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=0.01, failure_policy=ScheduleFailurePolicy.PAUSE),
        )
        await asyncio.sleep(0.08)
        schedule = runner.get_schedule(submission.schedule_id or "")
        self.assertIsNotNone(schedule)
        self.assertIs(schedule.state if schedule else None, TaskScheduleState.PAUSED)

    async def test_the_version_pin_blocks_on_replacement(self) -> None:
        runner = self.make_runner(_definition())
        submission = runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=0.01),
        )
        await asyncio.sleep(0.02)
        # replace the definition with a higher version: the pinned
        # reference no longer resolves — BLOCKED (8.2)
        self.registry.replace(_definition(task_id="collect_data", version=2, callable=_ok))
        await asyncio.sleep(0.08)
        schedule = runner.get_schedule(submission.schedule_id or "")
        self.assertIsNotNone(schedule)
        self.assertIs(schedule.state if schedule else None, TaskScheduleState.BLOCKED)

    async def test_refused_admissions_escalate_to_blocked(self) -> None:
        """A task that requires an account, scheduled without one:
        every occurrence is refused admission, the bounded backoff
        retries, and the rejection counter's escalation BLOCKS the
        schedule (6.3) — the operator-visible signal."""
        # the bare policy keeps requires_account at its real default
        # (True): the schedule never supplies an account
        runner = self.make_runner(_definition(policy=TaskExecutionPolicy()))
        submission = runner.schedule(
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
        await asyncio.sleep(0.1)
        schedule = runner.get_schedule(submission.schedule_id or "")
        self.assertIsNotNone(schedule)
        self.assertIs(schedule.state if schedule else None, TaskScheduleState.BLOCKED)


class RecurrenceModeTests(SchedulerTestCase):
    """Sections 5.1-5.5: the mode arithmetic, the misfire policy, the
    recurrence window."""

    async def test_fixed_rate_follows_the_schedule_timeline(self) -> None:
        calls: list[int] = []

        async def collect(ctx: TaskContext, payload: Any) -> Any:
            calls.append(1)
            return None

        runner = self.make_runner(_definition(callable=collect))
        submission = runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=0.01, mode=RecurrenceMode.FIXED_RATE),
        )
        self.assertTrue(submission.accepted)
        await asyncio.sleep(0.15)
        self.assertGreaterEqual(len(calls), 2)

    async def test_fixed_rate_coalesces_when_the_callable_overruns(self) -> None:
        calls: list[int] = []

        async def slow(ctx: TaskContext, payload: Any) -> Any:
            calls.append(1)
            await asyncio.sleep(0.04)
            return None

        runner = self.make_runner(_definition(callable=slow))
        submission = runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=0.01, mode=RecurrenceMode.FIXED_RATE),
        )
        self.assertTrue(submission.accepted)
        await asyncio.sleep(0.15)
        # one occurrence at a time, coalesced: never a burst, recurring
        count = len(calls)
        self.assertGreaterEqual(count, 2)
        self.assertLessEqual(count, 5)

    async def test_the_recurrence_window_completes_the_schedule(self) -> None:
        calls: list[int] = []

        async def collect(ctx: TaskContext, payload: Any) -> Any:
            calls.append(1)
            return None

        runner = self.make_runner(_definition(callable=collect))
        submission = runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=0.01, ends_at=_utc_after(0.06)),
        )
        self.assertTrue(submission.accepted)
        await asyncio.sleep(0.12)
        schedule = runner.get_schedule(submission.schedule_id or "")
        self.assertIsNotNone(schedule)
        self.assertIs(schedule.state if schedule else None, TaskScheduleState.COMPLETED)
        count = len(calls)
        await asyncio.sleep(0.05)
        self.assertEqual(len(calls), count)


class ScheduleEventTests(SchedulerTestCase):
    """Section 15: the event family rides the bus."""

    async def test_the_lifecycle_events_publish(self) -> None:
        runner = self.make_runner(_definition())
        runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=0.01),
        )
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.bus.of(TaskScheduleCreated)), 1)
        self.assertGreaterEqual(len(self.bus.of(TaskScheduleDue)), 1)
        self.assertGreaterEqual(len(self.bus.of(TaskScheduleOccurrenceSubmitted)), 1)
        # never the payload: the events carry identity only
        for event in self.bus.of(TaskScheduleDue):
            self.assertFalse(hasattr(event, "payload"))


if __name__ == "__main__":
    unittest.main()
