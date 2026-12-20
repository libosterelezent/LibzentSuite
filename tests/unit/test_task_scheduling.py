"""The recurrence engine's tests (Stage 3, addendum sections 3-8).

Deterministic and offline: the real TaskRunner with a recording bus,
tiny recurrence intervals (10-50 ms) keep the timer's real waits
fast — assertions land on counts and states, never on timing.
"""

from __future__ import annotations

import asyncio
import time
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
        submission = await runner.schedule(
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
        submission = await runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=1.0),
        )
        self.assertFalse(submission.accepted)
        self.assertIn("recurrence_allowed", submission.rejection_reason or "")

    async def test_an_unknown_task_is_refused(self) -> None:
        runner = self.make_runner()
        submission = await runner.schedule(
            "example_plugin",
            "nope",
            payload={},
            recurrence=Recurrence(every_s=1.0),
        )
        self.assertFalse(submission.accepted)

    async def test_a_duplicate_schedule_id_is_refused(self) -> None:
        runner = self.make_runner(_definition())
        first = await runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=60.0),
            schedule_id="fixed-id",
        )
        self.assertTrue(first.accepted)
        second = await runner.schedule(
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
        submission = await runner.schedule(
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
        submission = await runner.schedule(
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
        # resumed dispatch, polled to a bound: a fixed 0.06s wall-clock
        # window flakes on a loaded debug-mode loop (the occurrence's
        # timer + dispatch latency is loop-speed dependent - the
        # property under test is "resumed means more calls", not "within
        # 60 milliseconds")
        deadline = time.monotonic() + 2.0
        while len(calls) == paused_count and time.monotonic() < deadline:
            await asyncio.sleep(0.005)
        self.assertGreater(len(calls), paused_count)  # resumed

    async def test_the_failure_policy_pauses_on_failure(self) -> None:
        async def failing(ctx: TaskContext, payload: Any) -> Any:
            raise RuntimeError("boom")

        runner = self.make_runner(_definition(callable=failing))
        submission = await runner.schedule(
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
        submission = await runner.schedule(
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
        submission = await runner.schedule(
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
        submission = await runner.schedule(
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
        submission = await runner.schedule(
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
        await runner.schedule(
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


class FakeScheduleRepository:
    """The schedule persistence seam for the durable-create and
    recovery tests (the repository contract's shapes, in memory)."""

    def __init__(self, *, fail_create: Exception | None = None) -> None:
        self.entries: list[dict[str, Any]] = []
        self.fail_create = fail_create

    async def create(self, entry: dict[str, Any]) -> None:
        if self.fail_create is not None:
            raise self.fail_create
        self.entries.append(dict(entry))

    async def get(self, schedule_id: str) -> dict[str, Any] | None:
        for entry in self.entries:
            if entry["schedule_id"] == schedule_id:
                return dict(entry)
        return None

    async def list_schedules(
        self,
        *,
        state: str | None = None,
        plugin_id: str | None = None,
        account_id: str | None = None,
        due_before: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for entry in self.entries:
            if state is not None and entry.get("state") != state:
                continue
            if plugin_id is not None and entry.get("plugin_id") != plugin_id:
                continue
            if account_id is not None and entry.get("account_id") != account_id:
                continue
            rows.append(dict(entry))
        return rows[:limit]

    async def transition_state(
        self, schedule_id: str, state: str, *, reason: str = "", revision: int = 1
    ) -> None:
        for entry in self.entries:
            if entry["schedule_id"] == schedule_id:
                entry["state"] = state

    async def record_dispatch(self, **_kwargs: Any) -> None:
        return None

    async def record_outcome(self, **_kwargs: Any) -> None:
        return None


def _row(schedule_id: str, state: str) -> dict[str, Any]:
    """One persisted schedule row (the recovery read's shape)."""
    return {
        "schedule_id": schedule_id,
        "plugin_id": "example_plugin",
        "task_id": "collect_data",
        "definition_version": 1,
        "account_id": None,
        "payload": {},
        "recurrence": {"every_s": 60.0, "mode": "fixed_delay"},
        "state": state,
        "created_at": "2026-12-05T10:00:00+00:00",
        "next_run_at": "2026-12-05T10:01:00+00:00",
    }


class DurableScheduleTests(SchedulerTestCase):
    """4 + 10.3: the durable create; 9.3: the recovery contract."""

    def make_repo_runner(self, repository: FakeScheduleRepository) -> TaskRunner:
        self.runner = TaskRunner(self.registry, self.bus, schedule_repository=repository)
        return self.runner

    async def test_the_create_persists_before_acceptance(self) -> None:
        repo = FakeScheduleRepository()
        runner = self.make_repo_runner(repo)
        self.registry.register(_definition())
        submission = await runner.schedule(
            "example_plugin",
            "collect_data",
            payload={"n": 1},
            recurrence=Recurrence(every_s=60.0),
            schedule_id="stable-1",
        )
        self.assertTrue(submission.accepted)
        self.assertEqual(len(repo.entries), 1)
        entry = repo.entries[0]
        self.assertEqual(entry["schedule_id"], "stable-1")
        self.assertEqual(entry["plugin_id"], "example_plugin")
        self.assertEqual(entry["task_id"], "collect_data")
        self.assertEqual(entry["state"], "active")
        self.assertEqual(entry["recurrence"]["every_s"], 60.0)
        self.assertEqual(entry["definition_version"], 1)

    async def test_a_create_failure_rejects_the_schedule(self) -> None:
        repo = FakeScheduleRepository(fail_create=RuntimeError("disk full"))
        runner = self.make_repo_runner(repo)
        self.registry.register(_definition())
        submission = await runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=60.0),
            schedule_id="stable-2",
        )
        self.assertFalse(submission.accepted)
        self.assertIn("could not be persisted", submission.rejection_reason or "")
        # nothing went live in memory either — the refusal is total
        self.assertIsNone(runner.get_schedule("stable-2"))

    async def test_a_terminal_id_is_re_created_never_duplicated(self) -> None:
        repo = FakeScheduleRepository()
        runner = self.make_repo_runner(repo)
        self.registry.register(_definition())
        first = await runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=60.0),
            schedule_id="stable-3",
        )
        self.assertTrue(first.accepted)
        runner.cancel_schedule("stable-3")
        second = await runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=60.0),
            schedule_id="stable-3",
        )
        self.assertTrue(second.accepted)  # the terminal id re-incarnates
        schedule = runner.get_schedule("stable-3")
        assert schedule is not None
        self.assertIs(schedule.state, TaskScheduleState.ACTIVE)
        self.assertEqual(schedule.occurrence_count, 0)

    async def test_recovery_loads_every_state_and_blocks_unavailable_definitions(self) -> None:
        repo = FakeScheduleRepository()
        repo.entries = [
            _row("rec-active", "active"),
            _row("rec-paused", "paused"),
            _row("rec-cancelled", "cancelled"),
        ]
        runner = self.make_repo_runner(repo)
        # the definition is NOT registered: the active row BLOCKs (9.3
        # — never activated before registration, never cancelled)
        await runner.start()
        active = runner.get_schedule("rec-active")
        paused = runner.get_schedule("rec-paused")
        cancelled = runner.get_schedule("rec-cancelled")
        assert active is not None and paused is not None and cancelled is not None
        self.assertIs(active.state, TaskScheduleState.BLOCKED)
        self.assertIs(paused.state, TaskScheduleState.PAUSED)  # stays paused (9.2)
        self.assertIs(cancelled.state, TaskScheduleState.CANCELLED)  # visible (9.2)
        # the registry observer resumes the blocked one the moment the
        # definition registers (9.3's dynamic half)
        self.registry.register(_definition())
        self.assertIs(runner.get_schedule("rec-active").state, TaskScheduleState.ACTIVE)

    async def test_a_live_schedule_is_not_duplicated_by_recovery(self) -> None:
        repo = FakeScheduleRepository()
        runner = self.make_repo_runner(repo)
        self.registry.register(_definition())
        submission = await runner.schedule(
            "example_plugin",
            "collect_data",
            payload={},
            recurrence=Recurrence(every_s=60.0),
            schedule_id="rec-live",
        )
        self.assertTrue(submission.accepted)
        await runner.start()  # the create's own row loads back — once
        schedules = [
            schedule for schedule in runner.list_schedules() if schedule.schedule_id == "rec-live"
        ]
        self.assertEqual(len(schedules), 1)
        self.assertIs(schedules[0].state, TaskScheduleState.ACTIVE)


class SchedulingRobustnessTests(SchedulerTestCase):
    """The scheduling audit trio (2026-12-10): an unguarded bus publish
    killed the timer task; a dying outcome tail wedged the one-active
    slot forever; and stop() swallowed the CALLER's cancellation
    together with the inner timer's."""

    async def test_a_raising_bus_never_kills_the_recurrence(self) -> None:
        """m3: an unguarded publish raise propagated into the timer
        task — recurrence died for every schedule until a later
        _ensure_timer respawned it."""

        class RaisingBus(FakeBus):
            def publish_nowait(self, event: Any) -> asyncio.Task[None] | None:
                raise RuntimeError("bus publish exploded")

        calls: list[int] = []
        ran_twice = asyncio.Event()

        async def collect(ctx: TaskContext, payload: Any) -> Any:
            calls.append(1)
            if len(calls) >= 2:
                ran_twice.set()
            return "done"

        self.bus = RaisingBus()
        runner = self.make_runner(_definition(callable=collect))
        submission = await runner.schedule(
            "example_plugin", "collect_data", payload={}, recurrence=Recurrence(every_s=0.01)
        )
        self.assertTrue(submission.accepted)
        # the SECOND occurrence is the proof that the timer survived the
        # first one's publishing. Awaited as a checkpoint: the bound only
        # turns a hang into a failure, where a fixed wait assumed that
        # two 10ms intervals fit inside it (PR #48 review)
        await asyncio.wait_for(ran_twice.wait(), timeout=5.0)
        self.assertGreaterEqual(len(calls), 2)

    async def test_a_dying_outcome_tail_releases_the_one_active_slot(self) -> None:
        """m2: a tail whose runner.wait() raised left the schedule
        holding execution_id with no heap entry and no tail —
        recurring nothing, forever, in state ACTIVE."""
        calls: list[int] = []
        ran_twice = asyncio.Event()

        async def collect(ctx: TaskContext, payload: Any) -> Any:
            calls.append(1)
            if len(calls) >= 2:
                ran_twice.set()
            return "done"

        class ExplodingWaitRunner(TaskRunner):
            async def wait(self, execution_id: str, timeout: float | None = None) -> Any:
                # the REALISTIC dead tail: wait fails AFTER the work
                # completed — the real wait raises only for records the
                # runner no longer holds (evicted, terminal). Parked on
                # the execution's own completion event, never on a clock
                await super().wait(execution_id, timeout)
                raise RuntimeError("wait exploded after completion")

        self.registry.register(_definition(callable=collect))
        self.runner = ExplodingWaitRunner(self.registry, self.bus)
        submission = await self.runner.schedule(
            "example_plugin", "collect_data", payload={}, recurrence=Recurrence(every_s=0.01)
        )
        self.assertTrue(submission.accepted)
        # the slot released on every dead tail: recurrence continued
        await asyncio.wait_for(ran_twice.wait(), timeout=5.0)
        self.assertGreaterEqual(len(calls), 2)

    async def test_a_dead_tail_while_the_execution_is_live_never_re_arms(self) -> None:
        """Review wave round (2026-12-10): a wait() that raised while
        the execution still runs must NOT re-arm — the timer would
        dispatch a second occurrence while the first runs. The schedule
        stays idle; the runner bug is logged at the source."""
        calls: list[int] = []
        entered = asyncio.Event()
        finished = asyncio.Event()
        release = asyncio.Event()  # held by the test: the occurrence stays LIVE
        tail_died = asyncio.Event()

        async def collect(ctx: TaskContext, payload: Any) -> Any:
            calls.append(1)
            entered.set()
            await release.wait()
            finished.set()
            return "done"

        class LiveExplodingWaitRunner(TaskRunner):
            async def wait(self, execution_id: str, timeout: float | None = None) -> Any:
                tail_died.set()
                raise RuntimeError("wait exploded while live")

        self.registry.register(_definition(callable=collect))
        self.runner = LiveExplodingWaitRunner(self.registry, self.bus)
        submission = await self.runner.schedule(
            "example_plugin", "collect_data", payload={}, recurrence=Recurrence(every_s=0.01)
        )
        self.assertTrue(submission.accepted)
        # a failed assertion must not strand the occurrence on its gate
        self.addAsyncCleanup(release.set)
        schedule_id = submission.schedule_id
        assert schedule_id is not None
        engine = self.runner._scheduler

        def armed_ids() -> list[str]:
            return [entry[2] for entry in engine._heap]

        # checkpoints, not a fixed wait: the occurrence is running (live
        # by construction: it cannot finish while the gate holds) and its
        # tail has died
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        await asyncio.wait_for(tail_died.wait(), timeout=5.0)
        self.assertIsNone(engine._schedules[schedule_id].execution_id)  # the slot released...
        # ...and nothing re-armed. A STATE, not a window: with no heap
        # entry the timer has nothing to dispatch, however long it runs
        self.assertNotIn(schedule_id, armed_ids())
        release.set()
        await asyncio.wait_for(finished.wait(), timeout=5.0)
        # ONE occurrence ran; the dead tail armed no successor
        self.assertEqual(len(calls), 1)
        self.assertNotIn(schedule_id, armed_ids())

    async def test_stop_propagates_the_callers_cancellation(self) -> None:
        """m4: the old suppress(CancelledError) ate the CALLER's
        cancellation together with the inner timer's — a cancelled stop
        completed as a normal return."""
        import contextlib

        runner = self.make_runner(_definition())
        engine = runner._scheduler  # the recurrence engine under test

        unwinding = asyncio.Event()  # the timer took the stop's cancellation...
        release = asyncio.Event()  # ...and stays in its handler until released
        self.addAsyncCleanup(release.set)

        async def stubborn_timer() -> None:
            # ignores ONE cancellation: parks inside its handler for as
            # long as the test needs, keeping the stop's join parked
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                unwinding.set()
                await release.wait()
                raise

        timer = asyncio.get_running_loop().create_task(stubborn_timer(), name="stubborn-timer")
        engine._timer = timer
        stop_task = asyncio.get_running_loop().create_task(engine.stop(timeout=5.0))
        # the stop cancelled the timer and is parked joining it: a
        # checkpoint, not a 10ms guess at where it is inside its budget
        await asyncio.wait_for(unwinding.wait(), timeout=5.0)
        stop_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await stop_task
        # the stubborn timer finishes its slow unwind once released
        release.set()
        with contextlib.suppress(asyncio.CancelledError):
            await timer


_REPAIR_REASON = "operator transition raced the create"


class _RevisionedRows:
    """The schedule repository's write contract, in memory: one row per
    id (a create REPLACES the row and resets its revision to its birth
    value) and revision-guarded transitions that raise on a missing row
    or a stale revision. The gates park the first create, the first
    transition write, the first read, and the repair's own write, so a
    test can sequence the interleavings the review round found."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.create_gate = asyncio.Event()
        self.create_gate.set()
        self.first_create_started = asyncio.Event()
        self.first_write_gate = asyncio.Event()
        self.first_write_gate.set()
        self.read_gate = asyncio.Event()
        self.read_gate.set()
        self.first_read_started = asyncio.Event()
        self.first_read_done = asyncio.Event()
        self.repair_write_started = asyncio.Event()
        self.repair_write_gate = asyncio.Event()
        self.repair_write_gate.set()
        self.repair_write_done = asyncio.Event()
        self._creates = 0
        self._writes = 0
        self._reads = 0

    async def create(self, entry: dict[str, Any]) -> None:
        self._creates += 1
        if self._creates == 1:
            self.first_create_started.set()
            await self.create_gate.wait()
        self.rows[entry["schedule_id"]] = {**entry, "revision": 1}

    async def get(self, schedule_id: str) -> dict[str, Any] | None:
        self._reads += 1
        if self._reads == 1:
            self.first_read_started.set()
            await self.read_gate.wait()
        self.first_read_done.set()
        row = self.rows.get(schedule_id)
        return dict(row) if row is not None else None

    async def transition_state(
        self, schedule_id: str, state: str, *, reason: str = "", revision: int
    ) -> None:
        if reason == _REPAIR_REASON:
            self.repair_write_started.set()
            await self.repair_write_gate.wait()
        else:
            self._writes += 1
            if self._writes == 1:
                await self.first_write_gate.wait()
            # one connection runs writes in issue order: a transition
            # issued while the repair's write is in flight queues behind it
            while self.repair_write_started.is_set() and not self.repair_write_done.is_set():
                await asyncio.sleep(0)
        row = self.rows.get(schedule_id)
        if row is None:
            raise RuntimeError(f"unknown schedule row {schedule_id!r}")
        if row["revision"] != revision:
            raise RuntimeError(f"stale revision {revision} for {schedule_id!r}")
        row["state"] = state
        row["revision"] = revision + 1
        if reason == _REPAIR_REASON:
            self.repair_write_done.set()

    async def record_dispatch(self, _schedule_id: str, **_kwargs: Any) -> None:
        return None

    async def record_outcome(self, _schedule_id: str, **_kwargs: Any) -> None:
        return None

    async def list_schedules(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return [dict(row) for row in self.rows.values()]


class ScheduleRecoveryRobustnessTests(DurableScheduleTests):
    """m5 + m11 (audit 2026-12-10): an operator transition racing the
    durable create, and the malformed recovery row."""

    async def test_an_operator_cancel_racing_the_create_stays_durable(self) -> None:
        """m5: the cancel's fire-and-forget transition fired BEFORE the
        row existed (swallowed) — the create then committed 'active',
        and a restart resurrected a cancelled schedule as ACTIVE."""
        repo = FakeScheduleRepository()
        in_create = asyncio.Event()
        release = asyncio.Event()
        original_create = repo.create

        async def slow_create(entry: dict[str, Any]) -> None:
            in_create.set()
            await release.wait()
            await original_create(entry)

        repo.create = slow_create  # type: ignore[method-assign]
        runner = self.make_repo_runner(repo)
        self.registry.register(_definition())
        schedule_task = asyncio.get_running_loop().create_task(
            runner.schedule(
                "example_plugin",
                "collect_data",
                payload={},
                recurrence=Recurrence(every_s=60.0),
                schedule_id="raced-1",
            )
        )
        await in_create.wait()
        # the operator cancels WHILE the create is in flight
        result = runner._scheduler.cancel_schedule("raced-1")
        self.assertTrue(result.accepted)
        release.set()
        submission = await schedule_task
        self.assertTrue(submission.accepted)
        # the response carries the instance's REAL state: the cancel
        # raced the create, so this schedule was never live
        self.assertIs(submission.state, TaskScheduleState.CANCELLED)
        # the durable row agrees with the live cancel — a restart will
        # not resurrect this schedule as ACTIVE
        self.assertEqual(repo.entries[0]["state"], "cancelled")

    async def test_a_malformed_recovery_row_is_skipped_not_fatal(self) -> None:
        """m11: one bad row used to raise out of start() — taking the
        runner's start() and the whole boot down with it."""
        repo = FakeScheduleRepository()
        good = _row("good-1", "active")
        bad = _row("bad-1", "not-a-state")  # TaskScheduleState() raises
        repo.entries.extend([good, bad])
        runner = self.make_repo_runner(repo)
        self.registry.register(_definition())
        await runner.start()  # must not raise
        self.assertIsNotNone(runner.get_schedule("good-1"))
        self.assertIsNone(runner.get_schedule("bad-1"))

    async def test_a_replaced_instance_neither_writes_nor_dispatches_its_successor(
        self,
    ) -> None:
        """PR #48 review (2026-12-20): a terminal schedule can be re-created
        under the same id, and its INSERT OR REPLACE resets the row's
        revision. The original's repair, parked on its read, must not
        write its CANCELLED state onto the replacement's row — and the
        original must not enter the heap afterwards: _pop_due resolves an
        entry to whoever owns the id, so its earlier due time would
        dispatch the replacement before the replacement's own start."""
        repo = _RevisionedRows()
        repo.create_gate.clear()  # the original's create parks
        repo.read_gate.clear()  # the original's repair read parks
        runner = self.make_repo_runner(repo)
        self.registry.register(_definition())
        original_spec = {
            "payload": {},
            "recurrence": Recurrence(every_s=60.0),
            "schedule_id": "twice",
        }
        later = _utc_after(3600)
        replacement_spec = {
            "payload": {},
            "recurrence": Recurrence(every_s=60.0, starts_at=later),
            "schedule_id": "twice",
        }
        original = asyncio.get_running_loop().create_task(
            runner.schedule("example_plugin", "collect_data", **original_spec)
        )
        await repo.first_create_started.wait()
        result = runner._scheduler.cancel_schedule("twice")
        self.assertTrue(result.accepted)  # lost: no row exists yet
        repo.create_gate.set()  # the original's row lands: active
        await repo.first_read_started.wait()  # the repair is parked on its read
        replacement = await runner.schedule("example_plugin", "collect_data", **replacement_spec)
        self.assertTrue(replacement.accepted)  # it claims the id and replaces the row
        repo.read_gate.set()  # the repair's read returns the REPLACEMENT's row
        superseded = await original
        self.assertTrue(superseded.accepted)
        self.assertIs(superseded.state, TaskScheduleState.CANCELLED)  # its own truth
        self.assertIsNone(superseded.next_run_at)
        row = repo.rows["twice"]
        self.assertEqual((row["state"], row["revision"]), ("active", 1))
        for _ in range(20):  # the timer gets every chance to pop a stale entry
            await asyncio.sleep(0)
        live = runner._scheduler._schedules["twice"]
        self.assertIs(live.state, TaskScheduleState.ACTIVE)
        self.assertEqual(live.occurrence_count, 0)  # not before its own start
        self.assertIsNone(live.execution_id)
        entries = [entry for entry in runner._scheduler._heap if entry[2] == "twice"]
        self.assertEqual([entry[0] for entry in entries], [later.timestamp()])

    async def test_a_resume_racing_the_repair_is_not_lost(self) -> None:
        """Review round (2026-12-20): when the raced pause's write lands
        after the create, the row already tracks memory and the repair
        must stand down. It used to write at the row's revision and
        reserve the live counter only afterwards, so a resume firing
        mid-write reused that revision and was refused."""
        repo = _RevisionedRows()
        repo.create_gate.clear()
        repo.first_write_gate.clear()  # the pause's write lands AFTER the create
        repo.read_gate.clear()
        repo.repair_write_gate.clear()
        runner = self.make_repo_runner(repo)
        self.registry.register(_definition())
        first = asyncio.get_running_loop().create_task(
            runner.schedule(
                "example_plugin",
                "collect_data",
                payload={},
                recurrence=Recurrence(every_s=60.0, starts_at=_utc_after(60)),
                schedule_id="late",
            )
        )
        await repo.first_create_started.wait()
        self.assertTrue(runner._scheduler.pause_schedule("late").accepted)
        repo.create_gate.set()  # the row lands: active
        await repo.first_read_started.wait()  # the repair is parked on its read
        repo.first_write_gate.set()  # NOW the pause's write lands: paused, revision 2
        for _ in range(10):
            await asyncio.sleep(0)
        repo.read_gate.set()  # the repair reads the row the pause already moved
        await repo.first_read_done.wait()
        for _ in range(20):
            await asyncio.sleep(0)  # the repair decides; the old code parks in its write
        self.assertTrue(runner._scheduler.resume_schedule("late").accepted)
        repo.repair_write_gate.set()  # only the old code ever waited here
        self.assertTrue((await first).accepted)
        for _ in range(20):
            await asyncio.sleep(0)  # the writes settle
        row = repo.rows["late"]
        live = runner._scheduler._schedules["late"]
        self.assertEqual(row["state"], "active")  # the resume was not lost
        self.assertEqual(row["revision"], live.revision)  # the counter tracks the row
        self.assertIs(live.state, TaskScheduleState.ACTIVE)


if __name__ == "__main__":
    unittest.main()
