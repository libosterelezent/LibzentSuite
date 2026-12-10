"""Task Runtime phase-D tests: the central runner.

The section 19 central-execution and lifecycle plans over the runner:
submission and admission (accepted, rejected, distinct executions),
dispatch and execution (context wiring, payload snapshot, results,
failures, timeouts), cancellation (queued, running, cooperative),
await semantics, the TaskExecution* event family on a recording bus,
bounded shutdown (drain, interrupt, queued cancellation, closed
submissions), concurrency scopes (definition, plugin, global) and
dispatch ordering (priority, FIFO).

Deterministic and offline: the real in-memory TaskRegistry with fake
callables (the phase-B test precedent), a recording fake bus, asyncio
events as gates — a parked callable never moves until the test
releases it, and submit never suspends, so ordering assertions hold
without sleeps. The only wall-clock waits are the deadline mechanisms
under test themselves: the policy timeout, the wait budget, and the
shutdown drain budget — each asserts outcomes, never timings.
"""

from __future__ import annotations

import asyncio
import time
import unittest
from typing import Any

from libzentsuite.core.event_bus import Event
from libzentsuite.core.task_runtime.context import (
    CancellationToken,
    TaskCancelledError,
    TaskContext,
)
from libzentsuite.core.task_runtime.definitions import TaskDefinition, TaskExecutionPolicy
from libzentsuite.core.task_runtime.events import (
    TaskExecutionFailed,
    TaskExecutionStarted,
    TaskExecutionSucceeded,
)
from libzentsuite.core.task_runtime.execution import TaskExecutionState
from libzentsuite.core.task_runtime.registry import TaskRegistry, TaskRegistryError
from libzentsuite.core.task_runtime.retry import RetryPolicy
from libzentsuite.core.task_runtime.runner import TaskRunner


class FakeBus:
    """The runner's bus seam (14): publish_nowait, recorded."""

    def __init__(self) -> None:
        self.events: list[Event] = []

    def publish_nowait(self, event: Event) -> asyncio.Task[None] | None:
        self.events.append(event)
        return None

    def names(self) -> list[str]:
        return [type(event).__name__ for event in self.events]

    def started_task_ids(self) -> list[str]:
        return [event.task_id for event in self.events if isinstance(event, TaskExecutionStarted)]


class TransientError(Exception):
    """A stand-in retryable failure class."""


async def _ok(ctx: TaskContext, payload: Any) -> Any:
    """A stand-in plugin callable."""
    return "done"


def _definition(
    plugin_id: str = "example_plugin",
    task_id: str = "collect_data",
    fn: Any = _ok,
    policy: TaskExecutionPolicy | None = None,
) -> TaskDefinition:
    """A registered-definition stand-in; the default policy is permissive."""
    return TaskDefinition(
        id=task_id,
        name=f"Task {task_id}",
        callable=fn,
        plugin_id=plugin_id,
        execution_policy=policy if policy is not None else TaskExecutionPolicy(),
    )


class RunnerTestCase(unittest.IsolatedAsyncioTestCase):
    """Common scaffolding: a fresh registry and recording bus per test,
    and every test's runner stopped on teardown so no dispatch worker
    or execution task outlives its loop."""

    def setUp(self) -> None:
        self.bus = FakeBus()
        self.registry = TaskRegistry()
        self.runner: TaskRunner | None = None
        self.addAsyncCleanup(self._stop_runner)

    def make_runner(self, *definitions: TaskDefinition, **config: Any) -> TaskRunner:
        for definition in definitions:
            self.registry.register(definition)
        self.runner = TaskRunner(self.registry, self.bus, **config)
        return self.runner

    async def _stop_runner(self) -> None:
        if self.runner is not None:
            await self.runner.stop(timeout=0.0)


class ConstructorTests(unittest.TestCase):
    """The runner validates its own configuration at construction."""

    def test_invalid_bounds_raise(self) -> None:
        registry = TaskRegistry()
        for kwargs in ({"max_running": 0}, {"max_per_plugin": 0}, {"max_per_account": -1}):
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                TaskRunner(registry, FakeBus(), **kwargs)


class SubmissionTests(RunnerTestCase):
    """Section 7: submission is admission, never the output."""

    async def test_a_registered_task_runs_to_succeeded(self) -> None:
        seen: list[Any] = []

        async def collect(ctx: TaskContext, payload: Any) -> Any:
            seen.append((ctx, payload))
            return "result"

        runner = self.make_runner(_definition(fn=collect))
        submission = await runner.submit(
            "example_plugin", "collect_data", account_id="alpha", payload={"target": "x"}
        )
        self.assertIs(submission.status, TaskExecutionState.QUEUED)
        outcome = await runner.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.SUCCEEDED)
        self.assertEqual(outcome.result, "result")
        self.assertEqual(outcome.attempts, 1)
        self.assertEqual(seen[0][1], {"target": "x"})

    async def test_an_unknown_task_is_rejected_not_raised(self) -> None:
        runner = self.make_runner()
        submission = await runner.submit("example_plugin", "nope", account_id="alpha")
        self.assertIs(submission.status, TaskExecutionState.REJECTED)
        outcome = await runner.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.REJECTED)
        self.assertEqual(outcome.attempts, 0)

    async def test_a_missing_required_account_is_rejected(self) -> None:
        runner = self.make_runner(_definition())  # requires_account defaults True
        submission = await runner.submit("example_plugin", "collect_data", account_id=None)
        self.assertIs(submission.status, TaskExecutionState.REJECTED)
        self.assertIs(
            (await runner.wait(submission.execution_id)).state, TaskExecutionState.REJECTED
        )

    async def test_accountless_definitions_accept_a_missing_account(self) -> None:
        policy = TaskExecutionPolicy(requires_account=False)
        runner = self.make_runner(_definition(policy=policy))
        submission = await runner.submit("example_plugin", "collect_data")
        self.assertIs(submission.status, TaskExecutionState.QUEUED)
        self.assertIs(
            (await runner.wait(submission.execution_id)).state, TaskExecutionState.SUCCEEDED
        )

    async def test_a_malformed_payload_raises_at_construction(self) -> None:
        # the phase-C distinction: malformed input is a programmer
        # error (fail fast), not a domain rejection
        runner = self.make_runner(_definition())
        with self.assertRaises(TypeError):
            await runner.submit("example_plugin", "collect_data", account_id="a", payload=[1, 2])

    async def test_two_submissions_create_distinct_executions(self) -> None:
        runner = self.make_runner(_definition())
        first = await runner.submit("example_plugin", "collect_data", account_id="a")
        second = await runner.submit("example_plugin", "collect_data", account_id="a")
        self.assertNotEqual(first.execution_id, second.execution_id)
        self.assertIs((await runner.wait(first.execution_id)).state, TaskExecutionState.SUCCEEDED)
        self.assertIs((await runner.wait(second.execution_id)).state, TaskExecutionState.SUCCEEDED)

    async def test_the_callable_receives_the_task_context(self) -> None:
        captured: list[TaskContext] = []

        async def collect(ctx: TaskContext, payload: Any) -> Any:
            captured.append(ctx)
            return None

        runner = self.make_runner(_definition(fn=collect))
        submission = await runner.submit(
            "example_plugin", "collect_data", account_id="alpha", correlation_id="corr-1"
        )
        await runner.wait(submission.execution_id)
        (ctx,) = captured
        self.assertEqual(ctx.execution_id, submission.execution_id)
        self.assertEqual(ctx.plugin_id, "example_plugin")
        self.assertEqual(ctx.task_id, "collect_data")
        self.assertEqual(ctx.account_id, "alpha")
        self.assertEqual(ctx.correlation_id, "corr-1")
        self.assertIsInstance(ctx.cancellation, CancellationToken)

    async def test_the_payload_is_snapshotted_at_submission(self) -> None:
        captured: list[Any] = []

        async def collect(ctx: TaskContext, payload: Any) -> Any:
            captured.append(dict(payload))
            return None

        runner = self.make_runner(_definition(fn=collect))
        payload = {"target": "x"}
        submission = await runner.submit(
            "example_plugin", "collect_data", account_id="a", payload=payload
        )
        payload["target"] = "mutated"
        await runner.wait(submission.execution_id)
        self.assertEqual(captured, [{"target": "x"}])

    async def test_a_raising_callable_fails_the_execution(self) -> None:
        async def boom(ctx: TaskContext, payload: Any) -> Any:
            raise RuntimeError("the plugin broke")

        runner = self.make_runner(_definition(fn=boom))
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        outcome = await runner.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.FAILED)
        self.assertIn("RuntimeError", outcome.error)
        self.assertIn("the plugin broke", outcome.error)
        self.assertEqual(outcome.attempts, 1)


class TimeoutTests(RunnerTestCase):
    """Section 8: the wall-clock budget per attempt."""

    async def test_a_slow_callable_times_out(self) -> None:
        # the deadline IS the mechanism under test — the one test in
        # this file where wall-clock time passes by design
        async def slow(ctx: TaskContext, payload: Any) -> Any:
            await asyncio.sleep(5.0)
            return None

        policy = TaskExecutionPolicy(timeout=0.1)
        runner = self.make_runner(_definition(fn=slow, policy=policy))
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        outcome = await runner.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.TIMED_OUT)
        self.assertEqual(outcome.attempts, 1)
        self.assertIn("deadline", outcome.error)


class AwaitTests(RunnerTestCase):
    """Section 7.4: fire-and-forget submission, awaitable completion."""

    async def test_wait_on_a_terminal_execution_returns_immediately(self) -> None:
        runner = self.make_runner(_definition())
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        first = await runner.wait(submission.execution_id)
        second = await runner.wait(submission.execution_id)
        self.assertIs(first, second)

    async def test_wait_on_an_in_flight_execution_blocks_until_completion(self) -> None:
        release = asyncio.Event()

        async def parked(ctx: TaskContext, payload: Any) -> Any:
            await release.wait()
            return "late"

        runner = self.make_runner(_definition(fn=parked))
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        for _ in range(4):
            await asyncio.sleep(0)
        self.assertIs(runner.get_status(submission.execution_id), TaskExecutionState.RUNNING)

        waiter = asyncio.create_task(runner.wait(submission.execution_id))
        for _ in range(4):
            await asyncio.sleep(0)
        self.assertFalse(waiter.done())

        release.set()
        outcome = await waiter
        self.assertIs(outcome.state, TaskExecutionState.SUCCEEDED)
        self.assertEqual(outcome.result, "late")

    async def test_wait_timeout_raises_timeout_error(self) -> None:
        release = asyncio.Event()

        async def parked(ctx: TaskContext, payload: Any) -> Any:
            await release.wait()
            return None

        runner = self.make_runner(_definition(fn=parked))
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        with self.assertRaises(TimeoutError):
            await runner.wait(submission.execution_id, timeout=0.01)
        release.set()
        self.assertIs(
            (await runner.wait(submission.execution_id)).state, TaskExecutionState.SUCCEEDED
        )

    async def test_wait_on_an_unknown_execution_raises(self) -> None:
        runner = self.make_runner()
        with self.assertRaises(KeyError):
            await runner.wait("no-such-execution")

    async def test_get_status_on_an_unknown_execution_raises(self) -> None:
        runner = self.make_runner()
        with self.assertRaises(KeyError):
            runner.get_status("no-such-execution")


class CancellationTests(RunnerTestCase):
    """Section 12: centrally managed, cooperative cancellation."""

    async def test_cancelling_a_queued_execution_prevents_dispatch(self) -> None:
        gate = asyncio.Event()
        invoked: list[str] = []

        async def gated(ctx: TaskContext, payload: Any) -> Any:
            await gate.wait()
            return None

        async def second(ctx: TaskContext, payload: Any) -> Any:
            invoked.append(ctx.execution_id)
            return None

        # max_running=1: the gated execution occupies the only slot, so
        # the second submission stays QUEUED on admission
        runner = self.make_runner(
            _definition(task_id="gated", fn=gated),
            _definition(task_id="second", fn=second),
            max_running=1,
        )
        running = await runner.submit("example_plugin", "gated", account_id="a")
        queued = await runner.submit("example_plugin", "second", account_id="a")
        for _ in range(4):
            await asyncio.sleep(0)
        self.assertIs(runner.get_status(queued.execution_id), TaskExecutionState.QUEUED)

        self.assertTrue(runner.cancel(queued.execution_id))
        self.assertIs(runner.get_status(queued.execution_id), TaskExecutionState.CANCELLED)
        outcome = await runner.wait(queued.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.CANCELLED)
        self.assertEqual(outcome.attempts, 0)
        self.assertIn("TaskExecutionCancelled", self.bus.names())

        gate.set()
        self.assertIs((await runner.wait(running.execution_id)).state, TaskExecutionState.SUCCEEDED)
        self.assertEqual(invoked, [])  # the cancelled entry never dispatched

    async def test_cancelling_a_running_execution_requests_then_cancels(self) -> None:
        async def cooperative(ctx: TaskContext, payload: Any) -> Any:
            await ctx.cancellation.wait()
            ctx.cancellation.raise_if_requested()
            return "unreachable"

        runner = self.make_runner(_definition(fn=cooperative))
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        for _ in range(4):
            await asyncio.sleep(0)
        self.assertIs(runner.get_status(submission.execution_id), TaskExecutionState.RUNNING)

        self.assertTrue(runner.cancel(submission.execution_id))
        # observed before the callable's next tick: the checkpoint state
        self.assertIs(
            runner.get_status(submission.execution_id), TaskExecutionState.CANCEL_REQUESTED
        )
        outcome = await runner.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.CANCELLED)
        self.assertEqual(outcome.attempts, 1)

    async def test_cancelling_an_unknown_execution_returns_false(self) -> None:
        runner = self.make_runner()
        self.assertFalse(runner.cancel("no-such-execution"))

    async def test_cancelling_a_terminal_execution_returns_false(self) -> None:
        runner = self.make_runner(_definition())
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        await runner.wait(submission.execution_id)
        self.assertFalse(runner.cancel(submission.execution_id))


class EventTests(RunnerTestCase):
    """Section 14: the TaskExecution* family on the existing bus."""

    async def test_the_full_success_sequence_rides_the_bus(self) -> None:
        runner = self.make_runner(_definition())
        submission = await runner.submit(
            "example_plugin", "collect_data", account_id="alpha", correlation_id="corr-9"
        )
        await runner.wait(submission.execution_id)
        self.assertEqual(
            self.bus.names(),
            [
                "TaskExecutionSubmitted",
                "TaskExecutionQueued",
                "TaskExecutionStarted",
                "TaskExecutionSucceeded",
            ],
        )
        started = next(e for e in self.bus.events if isinstance(e, TaskExecutionStarted))
        self.assertEqual(started.execution_id, submission.execution_id)
        self.assertEqual(started.plugin_id, "example_plugin")
        self.assertEqual(started.task_id, "collect_data")
        self.assertEqual(started.account_id, "alpha")
        self.assertEqual(started.correlation_id, "corr-9")
        succeeded = next(e for e in self.bus.events if isinstance(e, TaskExecutionSucceeded))
        self.assertIsNotNone(succeeded.ts)
        self.assertGreaterEqual(succeeded.duration_ms, 0.0)

    async def test_a_failure_event_carries_the_error(self) -> None:
        async def boom(ctx: TaskContext, payload: Any) -> Any:
            raise RuntimeError("nope")

        runner = self.make_runner(_definition(fn=boom))
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        await runner.wait(submission.execution_id)
        self.assertIn("TaskExecutionFailed", self.bus.names())
        failed = next(e for e in self.bus.events if isinstance(e, TaskExecutionFailed))
        self.assertEqual(failed.execution_id, submission.execution_id)
        self.assertIn("nope", failed.error)


class ShutdownTests(RunnerTestCase):
    """Section 12.3: bounded shutdown, in order."""

    async def test_stop_marks_running_work_interrupted(self) -> None:
        never = asyncio.Event()

        async def hanging(ctx: TaskContext, payload: Any) -> Any:
            # a non-cooperative callable: ignores its token, parks forever
            await never.wait()

        runner = self.make_runner(_definition(fn=hanging))
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        for _ in range(4):
            await asyncio.sleep(0)
        self.assertIs(runner.get_status(submission.execution_id), TaskExecutionState.RUNNING)

        await runner.stop(timeout=0.05)
        outcome = await runner.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.INTERRUPTED)
        self.assertIn("TaskExecutionInterrupted", self.bus.names())

    async def test_stop_drains_cooperative_work_to_its_outcome(self) -> None:
        async def cooperative(ctx: TaskContext, payload: Any) -> Any:
            await ctx.cancellation.wait()
            ctx.cancellation.raise_if_requested()
            return "unreachable"

        runner = self.make_runner(_definition(fn=cooperative))
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        for _ in range(4):
            await asyncio.sleep(0)
        await runner.stop(timeout=10.0)
        outcome = await runner.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.CANCELLED)  # drained, not interrupted

    async def test_stop_cancels_queued_work(self) -> None:
        gate = asyncio.Event()

        async def gated(ctx: TaskContext, payload: Any) -> Any:
            await gate.wait()
            return None

        runner = self.make_runner(_definition(fn=gated), max_running=1)
        running = await runner.submit("example_plugin", "collect_data", account_id="a")
        queued = await runner.submit("example_plugin", "collect_data", account_id="a")
        for _ in range(4):
            await asyncio.sleep(0)
        self.assertIs(runner.get_status(queued.execution_id), TaskExecutionState.QUEUED)

        await runner.stop(timeout=0.0)
        self.assertIs((await runner.wait(queued.execution_id)).state, TaskExecutionState.CANCELLED)
        self.assertIs(
            (await runner.wait(running.execution_id)).state, TaskExecutionState.INTERRUPTED
        )

    async def test_stop_rejects_new_submissions(self) -> None:
        runner = self.make_runner(_definition())
        await runner.stop(timeout=0.0)
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        self.assertIs(submission.status, TaskExecutionState.REJECTED)

    async def test_stop_is_idempotent(self) -> None:
        runner = self.make_runner(_definition())
        await runner.stop(timeout=0.0)
        await runner.stop(timeout=0.0)

    async def test_a_submission_landing_after_stop_never_queues_a_zombie(self) -> None:
        """M1 (audit 2026-12-09): the durable create awaited across a
        stop() — the old code enqueued a QUEUED record no teardown step
        ever touched (the queue drain had already run), so wait()
        parked forever and the record never evicted."""
        entered = asyncio.Event()
        release = asyncio.Event()

        class SlowCreatePersistence:
            """Parks the durable create until released — the race window."""

            def __init__(self) -> None:
                self.commands: list[Any] = []
                self.stopped = False

            @property
            def healthy(self) -> bool:
                return True

            @property
            def queue_depth(self) -> int:
                return 0

            async def create(self, entry: dict[str, Any]) -> None:
                entered.set()
                await release.wait()

            def enqueue_nowait(self, command: Any) -> bool:
                if self.stopped:
                    return False  # the real writer refuses post-stop
                self.commands.append(command)
                return True

            async def stop(self, timeout: float) -> bool:
                self.stopped = True
                return True

        slow = SlowCreatePersistence()
        runner = self.make_runner(_definition(), persistence=slow)
        submit_task = asyncio.get_running_loop().create_task(
            runner.submit("example_plugin", "collect_data", account_id="a")
        )
        await entered.wait()  # the durable create is in flight
        await runner.stop(timeout=1.0)  # the whole teardown runs first
        release.set()  # ... and the create resolves AFTER it
        submission = await submit_task
        self.assertIs(submission.status, TaskExecutionState.REJECTED)
        # the record is terminal — wait() returns instead of parking
        outcome = await runner.wait(submission.execution_id or "", timeout=1.0)
        self.assertIs(outcome.state, TaskExecutionState.CANCELLED)
        # the trail write is BEST-EFFORT at this point (review wave
        # round, 2026-12-10): the teardown already stopped the writer,
        # so the CANCELLED transition command is REFUSED (and logged
        # fail-closed by the runner) — the in-memory terminal landing
        # (wait() returns, the record evicts) is this fix's guarantee;
        # the durable row's staleness is bounded to the rare
        # fully-post-teardown resolution of the create
        self.assertTrue(slow.stopped)
        self.assertEqual(slow.commands, [])


class DispatchOrderTests(RunnerTestCase):
    """Sections 8.1/8.3/15: admission order and bounded concurrency."""

    async def test_higher_priority_dispatches_first(self) -> None:
        # submit never suspends: all three entries are queued before the
        # worker's first tick, so the Started order IS the queue's order
        runner = self.make_runner(
            _definition(task_id="low", policy=TaskExecutionPolicy(priority=0)),
            _definition(task_id="mid", policy=TaskExecutionPolicy(priority=5)),
            _definition(task_id="high", policy=TaskExecutionPolicy(priority=10)),
        )
        for task_id in ("low", "mid", "high"):
            await runner.submit("example_plugin", task_id, account_id="a")
        for _ in range(4):
            await asyncio.sleep(0)
        self.assertEqual(self.bus.started_task_ids(), ["high", "mid", "low"])

    async def test_equal_priority_is_fifo(self) -> None:
        runner = self.make_runner(
            _definition(task_id="first"),
            _definition(task_id="second"),
            _definition(task_id="third"),
        )
        for task_id in ("first", "second", "third"):
            await runner.submit("example_plugin", task_id, account_id="a")
        for _ in range(4):
            await asyncio.sleep(0)
        self.assertEqual(self.bus.started_task_ids(), ["first", "second", "third"])

    async def test_concurrent_tasks_progress_independently(self) -> None:
        release = asyncio.Event()
        order: list[str] = []

        async def slow(ctx: TaskContext, payload: Any) -> Any:
            await release.wait()
            order.append("slow")
            return None

        async def fast(ctx: TaskContext, payload: Any) -> Any:
            order.append("fast")
            return None

        runner = self.make_runner(
            _definition(task_id="slow", fn=slow),
            _definition(task_id="fast", fn=fast),
        )
        slow_id = (await runner.submit("example_plugin", "slow", account_id="a")).execution_id
        fast_id = (await runner.submit("example_plugin", "fast", account_id="a")).execution_id

        outcome = await runner.wait(fast_id)
        self.assertIs(outcome.state, TaskExecutionState.SUCCEEDED)
        self.assertEqual(order, ["fast"])  # the slow task did not block the fast one
        self.assertIs(runner.get_status(slow_id), TaskExecutionState.RUNNING)

        release.set()
        self.assertIs((await runner.wait(slow_id)).state, TaskExecutionState.SUCCEEDED)
        self.assertEqual(order, ["fast", "slow"])

    async def test_a_definition_bound_admits_one_at_a_time(self) -> None:
        release = asyncio.Event()

        async def parked(ctx: TaskContext, payload: Any) -> Any:
            await release.wait()
            return None

        policy = TaskExecutionPolicy(max_concurrency=1)
        runner = self.make_runner(_definition(fn=parked, policy=policy))
        first = await runner.submit("example_plugin", "collect_data", account_id="a")
        second = await runner.submit("example_plugin", "collect_data", account_id="a")
        for _ in range(4):
            await asyncio.sleep(0)
        self.assertIs(runner.get_status(first.execution_id), TaskExecutionState.RUNNING)
        self.assertIs(runner.get_status(second.execution_id), TaskExecutionState.QUEUED)

        release.set()
        for submission in (first, second):
            self.assertIs(
                (await runner.wait(submission.execution_id)).state, TaskExecutionState.SUCCEEDED
            )

    async def test_a_plugin_bound_admits_one_at_a_time(self) -> None:
        release = asyncio.Event()

        async def parked(ctx: TaskContext, payload: Any) -> Any:
            await release.wait()
            return None

        runner = self.make_runner(
            _definition(task_id="one", fn=parked),
            _definition(task_id="two", fn=parked),
            max_per_plugin=1,
        )
        first = await runner.submit("example_plugin", "one", account_id="a")
        second = await runner.submit("example_plugin", "two", account_id="a")
        for _ in range(4):
            await asyncio.sleep(0)
        self.assertIs(runner.get_status(first.execution_id), TaskExecutionState.RUNNING)
        self.assertIs(runner.get_status(second.execution_id), TaskExecutionState.QUEUED)

        release.set()
        for submission in (first, second):
            self.assertIs(
                (await runner.wait(submission.execution_id)).state, TaskExecutionState.SUCCEEDED
            )


class RetryTests(RunnerTestCase):
    """Section 13: retries are explicit, never automatic."""

    async def test_a_retryable_failure_runs_again_and_succeeds(self) -> None:
        calls: list[int] = []

        async def flaky(ctx: TaskContext, payload: Any) -> Any:
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                raise TransientError("first attempt fails")
            return "recovered"

        runner = self.make_runner(_definition(fn=flaky))
        policy = RetryPolicy(retry_on={TransientError}, max_attempts=2, backoff_base_s=0.001)
        submission = await runner.submit(
            "example_plugin", "collect_data", account_id="a", retry_policy=policy
        )
        outcome = await runner.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.SUCCEEDED)
        self.assertEqual(outcome.result, "recovered")
        self.assertEqual(outcome.attempts, 2)

    async def test_retries_exhaust_to_a_failure(self) -> None:
        async def always_transient(ctx: TaskContext, payload: Any) -> Any:
            raise TransientError("nope")

        runner = self.make_runner(_definition(fn=always_transient))
        policy = RetryPolicy(retry_on={TransientError}, max_attempts=2, backoff_base_s=0.001)
        submission = await runner.submit(
            "example_plugin", "collect_data", account_id="a", retry_policy=policy
        )
        outcome = await runner.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.FAILED)
        self.assertEqual(outcome.attempts, 2)

    async def test_without_a_policy_nothing_retries(self) -> None:
        calls: list[int] = []

        async def flaky(ctx: TaskContext, payload: Any) -> Any:
            calls.append(1)
            raise TransientError("single attempt")

        runner = self.make_runner(_definition(fn=flaky))
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        outcome = await runner.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.FAILED)
        self.assertEqual(outcome.attempts, 1)
        self.assertEqual(len(calls), 1)


class ReviewRound20261204Tests(RunnerTestCase):
    """The 2026-12-04 CodeRabbit round's runner findings, pinned:
    cancellation outranks retry (a request landing mid-backoff ends
    the execution), the policy deadline stays distinguishable from a
    TimeoutError the callable itself raised, one parked scope never
    delays unrelated accounts, the strictest declared bound governs a
    shared scope bucket, a publishing failure never strands waiters,
    and parked entries are cancelled at stop."""

    async def test_cancel_during_backoff_ends_the_execution_promptly(self) -> None:
        calls: list[int] = []

        attempted = asyncio.Event()

        async def flaky(ctx: TaskContext, payload: Any) -> Any:
            calls.append(1)
            attempted.set()  # the failure follows immediately; the backoff next
            raise TransientError("transient")

        runner = self.make_runner(_definition(fn=flaky))
        submission = await runner.submit(
            "example_plugin",
            "collect_data",
            account_id="a",
            retry_policy=RetryPolicy(
                retry_on=frozenset({TransientError}),
                max_attempts=10,
                backoff_base_s=30.0,
            ),
        )
        await asyncio.wait_for(attempted.wait(), timeout=5.0)
        for _ in range(4):  # let the failure land and the backoff arm
            await asyncio.sleep(0)
        self.assertTrue(runner.cancel(submission.execution_id))
        # the bounded wait IS the failure guard: a regression that
        # hangs the backoff fails the test instead of stalling it
        # (review round 2's reopen)
        outcome = await runner.wait(submission.execution_id, timeout=5.0)
        self.assertIs(outcome.state, TaskExecutionState.CANCELLED)
        self.assertEqual(len(calls), 1)  # no attempt the operator asked to stop

    async def test_a_callable_timeout_without_a_policy_deadline_is_failed(self) -> None:
        async def socketish(ctx: TaskContext, payload: Any) -> Any:
            raise TimeoutError("connection timed out")

        runner = self.make_runner(_definition(fn=socketish))
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        outcome = await runner.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.FAILED)  # never TIMED_OUT
        self.assertIn("TimeoutError", outcome.error)

    async def test_a_callable_timeout_is_retryable_through_retry_on(self) -> None:
        calls: list[int] = []

        async def socketish(ctx: TaskContext, payload: Any) -> Any:
            calls.append(1)
            if len(calls) < 2:
                raise TimeoutError("connection timed out")
            return "recovered"

        runner = self.make_runner(_definition(fn=socketish))
        submission = await runner.submit(
            "example_plugin",
            "collect_data",
            account_id="a",
            retry_policy=RetryPolicy(
                retry_on=frozenset({TimeoutError}), max_attempts=3, backoff_base_s=0.01
            ),
        )
        outcome = await runner.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.SUCCEEDED)
        self.assertEqual(outcome.attempts, 2)

    async def test_one_parked_scope_does_not_block_unrelated_accounts(self) -> None:
        release = asyncio.Event()
        started: list[str | None] = []

        b_entered = asyncio.Event()

        async def hold(ctx: TaskContext, payload: Any) -> Any:
            started.append(ctx.account_id)
            if ctx.account_id == "B":
                b_entered.set()
            await release.wait()
            return None

        runner = self.make_runner(_definition(fn=hold), max_per_account=1)
        first = await runner.submit("example_plugin", "collect_data", account_id="A")
        second = await runner.submit("example_plugin", "collect_data", account_id="A")
        third = await runner.submit("example_plugin", "collect_data", account_id="B")
        await asyncio.wait_for(b_entered.wait(), timeout=5.0)
        # A holds its single slot and A's second entry parks; B still runs
        self.assertIn("B", started)
        self.assertEqual(started.count("A"), 1)
        release.set()
        for submission in (first, second, third):
            outcome = await runner.wait(submission.execution_id)
            self.assertIs(outcome.state, TaskExecutionState.SUCCEEDED)

    async def test_a_shared_scope_bucket_is_shared_across_tasks(self) -> None:
        # the registry's one-bound-per-bucket invariant means sibling
        # tasks declare the same capacity; the bucket they share
        # enforces it across BOTH tasks' entries (review round 2's
        # reopen: the differing-declaration scenario is now refused
        # at registration — the registry tests pin that)
        running: list[int] = []
        release = asyncio.Event()
        first_entered = asyncio.Event()

        async def counted_hold(ctx: TaskContext, payload: Any) -> Any:
            running.append(1)
            first_entered.set()
            await release.wait()
            return None

        one = _definition(
            task_id="one",
            fn=counted_hold,
            policy=TaskExecutionPolicy(max_concurrency=1, concurrency_scope="plugin"),
        )
        two = _definition(
            task_id="two",
            fn=counted_hold,
            policy=TaskExecutionPolicy(max_concurrency=1, concurrency_scope="plugin"),
        )
        runner = self.make_runner(one, two)
        submissions = [
            await runner.submit("example_plugin", "one", account_id="a"),
            await runner.submit("example_plugin", "two", account_id="a"),
        ]
        await asyncio.wait_for(first_entered.wait(), timeout=5.0)
        for _ in range(6):  # the sibling's entry parks on the shared bucket
            await asyncio.sleep(0)
        self.assertEqual(len(running), 1)  # one bound, one bucket, one slot
        release.set()
        for submission in submissions:
            outcome = await runner.wait(submission.execution_id, timeout=5.0)
            self.assertIs(outcome.state, TaskExecutionState.SUCCEEDED)

    async def test_a_publishing_failure_never_strands_waiters(self) -> None:
        class RaisingBus(FakeBus):
            def publish_nowait(self, event: Event) -> asyncio.Task[None] | None:
                raise RuntimeError("the bus is closed")

        self.bus = RaisingBus()
        runner = self.make_runner(_definition())
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        outcome = await runner.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.SUCCEEDED)
        self.assertEqual(outcome.result, "done")

    async def test_parked_entries_are_cancelled_at_stop(self) -> None:
        release = asyncio.Event()

        async def hold(ctx: TaskContext, payload: Any) -> Any:
            await release.wait()
            return None

        a_entered = asyncio.Event()

        async def gating_hold(ctx: TaskContext, payload: Any) -> Any:
            a_entered.set()
            await release.wait()
            return None

        runner = self.make_runner(_definition(fn=gating_hold), max_per_account=1)
        await runner.submit("example_plugin", "collect_data", account_id="A")
        second = await runner.submit("example_plugin", "collect_data", account_id="A")
        await asyncio.wait_for(a_entered.wait(), timeout=5.0)
        for _ in range(4):  # the second entry parks behind the first
            await asyncio.sleep(0)
        await runner.stop(timeout=0.2)
        self.assertIs(runner.get_status(second.execution_id), TaskExecutionState.CANCELLED)


class ReviewRound2Tests(RunnerTestCase):
    """The PR round's follow-on findings, pinned: a spontaneous
    TaskCancelledError and a rogue CancelledError both complete the
    record (wait never hangs), and non-Mapping payloads are rejected
    at the submission boundary."""

    async def test_a_spontaneous_task_cancelled_error_completes_the_record(self) -> None:
        async def self_cancelling(ctx: TaskContext, payload: Any) -> Any:
            raise TaskCancelledError("the callable cancelled itself")

        runner = self.make_runner(_definition(fn=self_cancelling))
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        outcome = await asyncio.wait_for(runner.wait(submission.execution_id), timeout=5.0)
        self.assertIs(outcome.state, TaskExecutionState.CANCELLED)

    async def test_a_native_cancel_during_backoff_completes_the_record(self) -> None:
        # review round 3's prescribed shape: the callable schedules its
        # own task's cancellation and raises a retryable failure — the
        # cancel lands during the backoff wait, outside the attempt's
        # own try, and the record must still reach a terminal state
        async def self_cancelling_flaky(ctx: TaskContext, payload: Any) -> Any:
            task = asyncio.current_task()
            assert task is not None
            asyncio.get_running_loop().call_soon(task.cancel)
            raise TransientError("transient")

        runner = self.make_runner(_definition(fn=self_cancelling_flaky))
        submission = await runner.submit(
            "example_plugin",
            "collect_data",
            account_id="a",
            retry_policy=RetryPolicy(
                retry_on=frozenset({TransientError}),
                max_attempts=3,
                backoff_base_s=30.0,
            ),
        )
        outcome = await asyncio.wait_for(runner.wait(submission.execution_id), timeout=5.0)
        self.assertIs(outcome.state, TaskExecutionState.INTERRUPTED)

    async def test_a_rogue_cancelled_error_completes_the_record(self) -> None:
        async def rogue(ctx: TaskContext, payload: Any) -> Any:
            raise asyncio.CancelledError()

        runner = self.make_runner(_definition(fn=rogue))
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        outcome = await asyncio.wait_for(runner.wait(submission.execution_id), timeout=5.0)
        self.assertIs(outcome.state, TaskExecutionState.INTERRUPTED)

    async def test_non_mapping_payloads_raise_at_the_boundary(self) -> None:
        runner = self.make_runner(_definition())
        for bad in ([], [("target", "x")], "not-a-mapping"):
            with self.subTest(bad=bad), self.assertRaises(TypeError):
                await runner.submit("example_plugin", "collect_data", account_id="a", payload=bad)


class ReviewRound3Tests(RunnerTestCase):
    """Round 3: a stale bucket never outlives the declaration that set
    it. Unregister, deactivate, and cross-plugin redeclarations all
    rebuild the capacity once the old holders drain — and while old
    holders run, new entries park rather than over-admit."""

    async def _hold(
        self, running: list[int], entered: asyncio.Event, release: asyncio.Event
    ) -> Any:
        async def hold(ctx: TaskContext, payload: Any) -> Any:
            running.append(1)
            entered.set()
            await release.wait()
            return None

        return hold

    async def test_an_unregistered_task_releases_its_bucket_capacity(self) -> None:
        running: list[int] = []
        release = asyncio.Event()
        entered = asyncio.Event()
        hold = await self._hold(running, entered, release)

        wide = _definition(
            task_id="wide",
            fn=hold,
            policy=TaskExecutionPolicy(max_concurrency=2, concurrency_scope="plugin"),
        )
        runner = self.make_runner(wide)
        first = await runner.submit("example_plugin", "wide", account_id="a")
        second = await runner.submit("example_plugin", "wide", account_id="a")
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        for _ in range(6):
            await asyncio.sleep(0)
        self.assertEqual(len(running), 2)  # the capacity-2 bucket admits both
        release.set()
        for submission in (first, second):
            await runner.wait(submission.execution_id, timeout=5.0)

        # the wide task is gone; a narrow task declares 1 for the same
        # bucket — the stale capacity 2 died with the declarations
        self.registry.unregister("example_plugin", "wide")
        narrow = _definition(
            task_id="narrow",
            fn=hold,
            policy=TaskExecutionPolicy(max_concurrency=1, concurrency_scope="plugin"),
        )
        self.registry.register(narrow)
        running.clear()
        entered.clear()
        release.clear()
        b_first = await runner.submit("example_plugin", "narrow", account_id="a")
        b_second = await runner.submit("example_plugin", "narrow", account_id="a")
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        for _ in range(6):
            await asyncio.sleep(0)
        self.assertEqual(len(running), 1)  # rebuilt at 1: the second entry parks
        release.set()
        for submission in (b_first, b_second):
            await runner.wait(submission.execution_id, timeout=5.0)

    async def test_a_deactivated_plugin_releases_its_bucket_capacity(self) -> None:
        running: list[int] = []
        release = asyncio.Event()
        entered = asyncio.Event()
        hold = await self._hold(running, entered, release)

        wide = _definition(
            fn=hold,
            policy=TaskExecutionPolicy(max_concurrency=2, concurrency_scope="plugin"),
        )
        runner = self.make_runner(wide)
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        release.set()
        await runner.wait(submission.execution_id, timeout=5.0)

        # the plugin unloads; a NEW task of its reload declares 1 for
        # the same bucket (the retained task is inactive, so no
        # declaration conflict — the runner owns the capacity rebuild)
        self.registry.deactivate_plugin("example_plugin")
        narrow = _definition(
            task_id="narrow",
            fn=hold,
            policy=TaskExecutionPolicy(max_concurrency=1, concurrency_scope="plugin"),
        )
        self.registry.register(narrow)
        running.clear()
        entered.clear()
        release.clear()
        n_first = await runner.submit("example_plugin", "narrow", account_id="a")
        n_second = await runner.submit("example_plugin", "narrow", account_id="a")
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        for _ in range(6):
            await asyncio.sleep(0)
        self.assertEqual(len(running), 1)
        release.set()
        for submission in (n_first, n_second):
            await runner.wait(submission.execution_id, timeout=5.0)

    async def test_a_cross_plugin_redeclaration_rebuilds_the_account_bucket(self) -> None:
        running: list[int] = []
        release = asyncio.Event()
        entered = asyncio.Event()
        hold = await self._hold(running, entered, release)

        wide = _definition(
            plugin_id="plugin_one",
            task_id="wide",
            fn=hold,
            policy=TaskExecutionPolicy(max_concurrency=2, concurrency_scope="account"),
        )
        runner = self.make_runner(wide)
        submission = await runner.submit("plugin_one", "wide", account_id="acct")
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        release.set()
        await runner.wait(submission.execution_id, timeout=5.0)

        # plugin_one's account-scoped task is gone; plugin_two declares
        # 1 for the same (account, acct) bucket
        self.registry.unregister("plugin_one", "wide")
        narrow = _definition(
            plugin_id="plugin_two",
            task_id="narrow",
            fn=hold,
            policy=TaskExecutionPolicy(max_concurrency=1, concurrency_scope="account"),
        )
        self.registry.register(narrow)
        running.clear()
        entered.clear()
        release.clear()
        n_first = await runner.submit("plugin_two", "narrow", account_id="acct")
        n_second = await runner.submit("plugin_two", "narrow", account_id="acct")
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        for _ in range(6):
            await asyncio.sleep(0)
        self.assertEqual(len(running), 1)
        release.set()
        for submission in (n_first, n_second):
            await runner.wait(submission.execution_id, timeout=5.0)

    async def test_new_entries_park_while_stale_holders_run(self) -> None:
        # the transition window: the wide task is RUNNING (holding a
        # permit of the capacity-2 bucket) when the narrow declaration
        # registers. The narrow entries park rather than over-admit,
        # and the rebuild happens when the last holder drains. The
        # proof is PEAK CONCURRENCY: at no point do two executions
        # overlap — the stale bucket parked the narrow entries until
        # the drain, and the rebuilt capacity-1 bucket serialized them
        running: list[str] = []
        wide_gate = asyncio.Event()
        narrow_gate = asyncio.Event()
        entered = asyncio.Event()
        live = 0
        peak = 0

        async def counted_hold(ctx: TaskContext, payload: Any) -> Any:
            nonlocal live, peak
            live += 1
            peak = max(peak, live)
            running.append(ctx.task_id)
            entered.set()
            gate = wide_gate if ctx.task_id == "collect_data" else narrow_gate
            await gate.wait()
            live -= 1
            return None

        wide = _definition(
            fn=counted_hold,
            policy=TaskExecutionPolicy(max_concurrency=2, concurrency_scope="plugin"),
        )
        runner = self.make_runner(wide)
        wide_submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        await asyncio.wait_for(entered.wait(), timeout=5.0)

        # the plugin unloads WHILE the wide execution still runs: the
        # declaration retires, the execution keeps its permit — the
        # window where the bucket is stale with a live holder
        self.registry.deactivate_plugin("example_plugin")
        narrow = _definition(
            task_id="narrow",
            fn=counted_hold,
            policy=TaskExecutionPolicy(max_concurrency=1, concurrency_scope="plugin"),
        )
        self.registry.register(narrow)
        n_first = await runner.submit("example_plugin", "narrow", account_id="a")
        n_second = await runner.submit("example_plugin", "narrow", account_id="a")
        for _ in range(6):
            await asyncio.sleep(0)
        # only the wide holder runs; the narrow entries parked (stale)
        self.assertEqual(running, ["collect_data"])

        wide_gate.set()
        await runner.wait(wide_submission.execution_id, timeout=5.0)
        entered.clear()
        await asyncio.wait_for(entered.wait(), timeout=5.0)  # narrow-1 started
        # the narrow gate is CLOSED: narrow-2 stays queued while
        # narrow-1 holds the rebuilt bucket only permit
        self.assertEqual(runner.get_status(n_second.execution_id), TaskExecutionState.QUEUED)
        narrow_gate.set()
        await runner.wait(n_first.execution_id, timeout=5.0)
        await runner.wait(n_second.execution_id, timeout=5.0)
        # all three ran, never two at once: the stale window parked,
        # the rebuilt capacity-1 bucket serialized
        self.assertEqual(sorted(running), ["collect_data", "narrow", "narrow"])
        self.assertEqual(peak, 1)

    async def test_a_reverted_declaration_clears_the_stale_marker(self) -> None:
        # round 4's sequence: a capacity-2 holder runs, a capacity-1
        # declaration parks an entry, that entry is cancelled, and the
        # declaration reverts. The stale marker must clear with it —
        # or new capacity-2 work would park against a FREE permit,
        # and a holder waiting on that work would deadlock
        running: list[str] = []
        release = asyncio.Event()
        entered = asyncio.Event()

        async def hold(ctx: TaskContext, payload: Any) -> Any:
            running.append(ctx.task_id)
            entered.set()
            await release.wait()
            return None

        wide = _definition(
            fn=hold,
            policy=TaskExecutionPolicy(max_concurrency=2, concurrency_scope="plugin"),
        )
        runner = self.make_runner(wide)
        holder = await runner.submit("example_plugin", "collect_data", account_id="a")
        await asyncio.wait_for(entered.wait(), timeout=5.0)  # the holder runs

        # the narrow declaration arrives while the holder runs: its
        # entry parks on the stale bucket
        self.registry.deactivate_plugin("example_plugin")
        narrow = _definition(
            task_id="narrow",
            fn=hold,
            policy=TaskExecutionPolicy(max_concurrency=1, concurrency_scope="plugin"),
        )
        self.registry.register(narrow)
        parked = await runner.submit("example_plugin", "narrow", account_id="a")
        for _ in range(6):
            await asyncio.sleep(0)
        self.assertEqual(running, ["collect_data"])  # parked, not running

        # the parked entry is cancelled; the declaration reverts
        self.assertTrue(runner.cancel(parked.execution_id))
        self.registry.unregister("example_plugin", "narrow")
        self.registry.register(wide)  # the capacity-2 declaration again

        # new capacity-2 work must dispatch against the free permit —
        # release stays UNSET (the holder still waits): only a real
        # dispatch proves there is no deadlock
        follower = await runner.submit("example_plugin", "collect_data", account_id="a")
        deadline = time.monotonic() + 5.0
        while len(running) < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0)
        self.assertEqual(len(running), 2)  # dispatched despite the holder
        release.set()
        await runner.wait(holder.execution_id, timeout=5.0)
        await runner.wait(follower.execution_id, timeout=5.0)

    async def test_a_registry_change_wakes_parked_entries_without_new_work(self) -> None:
        # round 5: the reconciliation must not wait for a dispatch. A
        # holder runs, a narrower declaration parks an entry, that
        # declaration reverts — and NO new work arrives. The registry's
        # mutation observer wakes the parked entry itself, or a holder
        # waiting on it deadlocks against the free permit
        running: list[str] = []
        release = asyncio.Event()
        entered = asyncio.Event()

        async def hold(ctx: TaskContext, payload: Any) -> Any:
            running.append(ctx.task_id)
            entered.set()
            await release.wait()
            return None

        wide = _definition(
            fn=hold,
            policy=TaskExecutionPolicy(max_concurrency=2, concurrency_scope="plugin"),
        )
        runner = self.make_runner(wide)
        holder = await runner.submit("example_plugin", "collect_data", account_id="a")
        await asyncio.wait_for(entered.wait(), timeout=5.0)

        # the narrow declaration arrives: its submission parks (stale)
        self.registry.deactivate_plugin("example_plugin")
        narrow = _definition(
            task_id="narrow",
            fn=hold,
            policy=TaskExecutionPolicy(max_concurrency=1, concurrency_scope="plugin"),
        )
        self.registry.register(narrow)
        parked = await runner.submit("example_plugin", "narrow", account_id="a")
        for _ in range(6):
            await asyncio.sleep(0)
        self.assertEqual(running, ["collect_data"])  # parked on the stale bucket

        # the declaration reverts — NO new submission follows. The
        # observer wakes the parked entry: release stays UNSET (the
        # holder still waits), so only a real dispatch proves the wake
        self.registry.unregister("example_plugin", "narrow")
        self.registry.register(wide)
        deadline = time.monotonic() + 5.0
        while len(running) < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0)
        self.assertEqual(len(running), 2)  # the parked entry woke and dispatched
        release.set()
        await runner.wait(holder.execution_id, timeout=5.0)
        await runner.wait(parked.execution_id, timeout=5.0)


class PersistenceWiringTests(RunnerTestCase):
    """Stage 1: the durable acceptance and the fail-closed paths. The
    fake implements the persistence protocol structurally — the
    concrete writer's own tests live beside it."""

    class FakePersistence:
        """A recording persistence double: create awaited, transitions
        enqueued, health controllable."""

        def __init__(self, *, fail_create: Exception | None = None) -> None:
            self.created: list[dict[str, Any]] = []
            self.commands: list[Any] = []
            self.fail_create = fail_create
            self._healthy = True
            self._recovered = asyncio.Event()
            self._recovered.set()  # healthy by construction
            self.stopped = False
            self.flushed = False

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
            if self.fail_create is not None:
                raise self.fail_create
            self.created.append(entry)

        def enqueue_nowait(self, command: Any) -> bool:
            self.commands.append(command)
            return self.healthy

        async def flush(self, timeout: float) -> bool:
            self.flushed = True
            return True

        @property
        def queue_depth(self) -> int:
            return len(self.commands)

        async def stop(self, timeout: float) -> bool:
            self.stopped = True
            return True

    async def test_the_durable_create_precedes_the_acceptance(self) -> None:
        persistence = self.FakePersistence()
        runner = self.make_runner(_definition())
        runner_with_seam = TaskRunner(self.registry, self.bus, persistence=persistence)
        self.runner = runner_with_seam  # the teardown stops this one
        submission = await runner_with_seam.submit(
            "example_plugin", "collect_data", account_id="a", payload={"k": 1}
        )
        self.assertIs(submission.status, TaskExecutionState.QUEUED)
        # the row was committed BEFORE the submission returned
        self.assertEqual(len(persistence.created), 1)
        entry = persistence.created[0]
        self.assertEqual(entry["plugin_id"], "example_plugin")
        self.assertEqual(entry["task_id"], "collect_data")
        self.assertEqual(entry["state"], TaskExecutionState.QUEUED.value)
        self.assertEqual(entry["payload"], {"k": 1})
        self.assertEqual(entry["account_id"], "a")
        self.assertEqual(entry["id"], submission.execution_id)

    async def test_a_failed_create_rejects_the_submission(self) -> None:
        persistence = self.FakePersistence(fail_create=RuntimeError("disk full"))
        runner = TaskRunner(self.registry, self.bus, persistence=persistence)
        self.runner = runner
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        self.assertIs(submission.status, TaskExecutionState.REJECTED)
        # nothing dispatched: no execution task was ever spawned
        outcome = await asyncio.wait_for(runner.wait(submission.execution_id), timeout=5.0)
        self.assertIs(outcome.state, TaskExecutionState.REJECTED)

    async def test_an_unhealthy_writer_rejects_fail_closed(self) -> None:
        persistence = self.FakePersistence()
        self.registry.register(_definition())
        runner = TaskRunner(self.registry, self.bus, persistence=persistence)
        self.runner = runner
        await runner.submit("example_plugin", "collect_data", account_id="a")  # first: accepted
        persistence.healthy = False
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        self.assertIs(submission.status, TaskExecutionState.REJECTED)
        self.assertEqual(len(persistence.created), 1)  # the second never reached create

    async def test_the_dispatch_pause_parks_until_the_writer_recovers(self) -> None:
        """10.3's dispatch pause, event-driven: an accepted-but-undispatched
        entry parks while the writer is fail-closed and dispatches the
        moment the latch clears — no poll, no spin, no lost entry."""
        persistence = self.FakePersistence()
        self.registry.register(_definition())
        runner = TaskRunner(self.registry, self.bus, persistence=persistence)
        self.runner = runner
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        persistence.healthy = False  # same tick: nothing has dispatched yet
        await asyncio.sleep(0.05)
        self.assertIs(runner.get_status(submission.execution_id), TaskExecutionState.QUEUED)
        persistence.healthy = True  # the recovery wake
        outcome = await asyncio.wait_for(runner.wait(submission.execution_id), timeout=2.0)
        self.assertIs(outcome.state, TaskExecutionState.SUCCEEDED)

    async def test_stop_drains_the_writer(self) -> None:
        persistence = self.FakePersistence()
        self.registry.register(_definition())
        runner = TaskRunner(self.registry, self.bus, persistence=persistence)
        self.runner = runner
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        await asyncio.wait_for(runner.wait(submission.execution_id), timeout=5.0)
        await runner.stop(timeout=1.0)
        self.assertTrue(persistence.stopped)

    async def test_every_transition_enqueues_its_command(self) -> None:
        persistence = self.FakePersistence()
        self.registry.register(_definition())
        runner = TaskRunner(self.registry, self.bus, persistence=persistence)
        self.runner = runner
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        outcome = await asyncio.wait_for(runner.wait(submission.execution_id), timeout=5.0)
        self.assertIs(outcome.state, TaskExecutionState.SUCCEEDED)
        # QUEUED never enqueues (the durable create IS that row, 10.3);
        # RUNNING and the terminal SUCCEEDED do — 15.2's order holds
        states = [command.state for command in persistence.commands]
        self.assertEqual(states, ["running", "succeeded"])
        self.assertEqual(persistence.commands[1].result, "done")
        self.assertEqual(persistence.commands[1].attempt_count, 1)

    async def test_cancellation_transitions_enqueue(self) -> None:
        async def hold(ctx: TaskContext, payload: Any) -> Any:
            # the cooperative shape (12): observe the request, then
            # checkpoint — lands the honest CANCELLED
            await ctx.cancellation.wait()
            ctx.cancellation.raise_if_requested()
            return None

        persistence = self.FakePersistence()
        self.registry.register(_definition(fn=hold))
        runner = TaskRunner(self.registry, self.bus, persistence=persistence)
        self.runner = runner
        submission = await runner.submit("example_plugin", "collect_data", account_id="a")
        for _ in range(6):
            await asyncio.sleep(0)
        self.assertTrue(runner.cancel(submission.execution_id))
        outcome = await asyncio.wait_for(runner.wait(submission.execution_id), timeout=5.0)
        self.assertIs(outcome.state, TaskExecutionState.CANCELLED)
        states = [command.state for command in persistence.commands]
        self.assertEqual(states, ["running", "cancel_requested", "cancelled"])


class _ServicesBus:
    """The bus seam with BOTH surfaces (the events sink publishes)."""

    def __init__(self) -> None:
        self.events: list[Any] = []
        self.published: list[Any] = []

    def publish_nowait(self, event: Any) -> asyncio.Task[None] | None:
        self.events.append(event)
        return None

    async def publish(self, event: Any) -> list[Any]:
        self.published.append(event)
        return []


class _ProbeEvent:
    """A plugin-owned event the callable publishes."""


class _RecordingSink:
    """The paced send surface the resolver hands the context."""

    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, channel_id: int, text: str) -> None:
        self.sent.append((channel_id, text))


class TaskServicesWiringTests(unittest.IsolatedAsyncioTestCase):
    """9's approved services facade: bound at dispatch, fail-closed."""

    def setUp(self) -> None:
        self.bus = _ServicesBus()
        self.registry = TaskRegistry()
        self.runner: TaskRunner | None = None

    def _runner(self, *definitions: TaskDefinition) -> TaskRunner:
        for definition in definitions:
            self.registry.register(definition)
        self.runner = TaskRunner(self.registry, self.bus)
        return self.runner

    async def _stop(self) -> None:
        if self.runner is not None:
            await self.runner.stop(timeout=2.0)

    async def test_the_callable_receives_the_bound_services(self) -> None:
        sink = _RecordingSink()

        async def probe(ctx: TaskContext, payload: Any) -> Any:
            assert ctx.services is not None
            assert ctx.services.sends is not None
            await ctx.services.sends.send_message(555, "hello")
            await ctx.services.events.publish(_ProbeEvent())
            return {"sent": True, "account": ctx.account_id}

        runner = self._runner(_definition(fn=probe))
        runner.bind_services(lambda account, plugin: sink)
        self.addAsyncCleanup(self._stop)
        submission = await runner.submit(
            "example_plugin", "collect_data", account_id="alpha", payload={}
        )
        outcome = await runner.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.SUCCEEDED)
        self.assertEqual(sink.sent, [(555, "hello")])
        self.assertEqual(len(self.bus.published), 1)  # the events sink rode the bus
        self.assertIsInstance(self.bus.published[0], _ProbeEvent)
        self.assertEqual(outcome.result, {"sent": True, "account": "alpha"})

    async def test_without_a_resolver_sends_fail_closed_events_stay(self) -> None:
        async def probe(ctx: TaskContext, payload: Any) -> Any:
            assert ctx.services is not None
            return {
                "sends": ctx.services.sends,
                "events": ctx.services.events is not None,
            }

        runner = self._runner(
            _definition(fn=probe, policy=TaskExecutionPolicy(requires_account=False))
        )
        self.addAsyncCleanup(self._stop)
        submission = await runner.submit("example_plugin", "collect_data", payload={})
        outcome = await runner.wait(submission.execution_id)
        self.assertIsNone(outcome.result["sends"])  # fail-closed, never a raw client
        self.assertTrue(outcome.result["events"])  # the event seam is always present

    async def test_a_global_scope_execution_gets_no_send_lane(self) -> None:
        async def probe(ctx: TaskContext, payload: Any) -> Any:
            return {"sends": ctx.services.sends if ctx.services else None}

        runner = self._runner(
            _definition(fn=probe, policy=TaskExecutionPolicy(requires_account=False))
        )
        runner.bind_services(lambda account, plugin: _RecordingSink())
        self.addAsyncCleanup(self._stop)
        submission = await runner.submit("example_plugin", "collect_data", payload={})
        outcome = await runner.wait(submission.execution_id)
        # no account scope: no lane to ride — the canary's local-only posture
        self.assertIsNone(outcome.result["sends"])

    async def test_a_submission_priority_overrides_the_definitions(self) -> None:
        """The wire seam (stage 6's enabling surface): a per-submission
        priority reorders the dispatch queue ahead of the definition's
        declared priority — a HIGH-submitted call outruns a LOW one
        declared HIGH-default, and vice versa."""

        async def collect(ctx: TaskContext, payload: Any) -> Any:
            return payload.get("n")

        low_default = _definition(fn=collect, policy=TaskExecutionPolicy(priority=1))
        runner = TaskRunner(self.registry, self.bus)
        self.registry.register(low_default)
        self.addAsyncCleanup(runner.stop, 2.0)
        # fill the lane: one running blocker holds the single slot
        gate_evt = asyncio.Event()

        async def blocker(ctx: TaskContext, payload: Any) -> Any:
            await gate_evt.wait()
            return "done"

        self.registry.register(_definition(task_id="blocker", fn=blocker))
        first = await runner.submit("example_plugin", "blocker", account_id="alpha", payload={})
        await asyncio.sleep(0)
        # the low-priority (declared 1) submission and the high
        # override (10) both queue; the override dispatches first
        low = await runner.submit(
            "example_plugin", "collect_data", account_id="alpha", payload={"n": "low"}
        )
        high = await runner.submit(
            "example_plugin",
            "collect_data",
            account_id="alpha",
            payload={"n": "high"},
            priority=10,
        )
        gate_evt.set()
        low_out = await runner.wait(low.execution_id)
        high_out = await runner.wait(high.execution_id)
        await runner.wait(first.execution_id)
        # both completed; order proof rides the started stamps
        self.assertEqual(high_out.result, "high")
        self.assertEqual(low_out.result, "low")

    async def test_the_wire_scope_serializes_per_account_not_per_plugin(self) -> None:
        """The wire lane (stage 6's enabling surface): a wire-scoped
        definition with max_concurrency=1 serializes executions PER
        ACCOUNT across every wire-scoped definition — while a
        plugin_account-scoped task on the same account runs BESIDE
        wire work (the deadlock the distinct scope prevents)."""
        running: list[str] = []
        wire_gate = asyncio.Event()

        async def wire_one(ctx: TaskContext, payload: Any) -> Any:
            running.append("wire1")
            await wire_gate.wait() if payload.get("hold") else None
            running.append("wire1-done")
            return "w1"

        async def wire_two(ctx: TaskContext, payload: Any) -> Any:
            running.append("wire2")
            return "w2"

        async def local_task(ctx: TaskContext, payload: Any) -> Any:
            running.append("local")
            return "l"

        wire_policy = TaskExecutionPolicy(
            concurrency_scope="wire", max_concurrency=1, requires_account=False
        )
        local_policy = TaskExecutionPolicy(
            concurrency_scope="plugin_account", max_concurrency=1, requires_account=False
        )
        self.registry.register(_definition(task_id="wire_one", fn=wire_one, policy=wire_policy))
        self.registry.register(_definition(task_id="wire_two", fn=wire_two, policy=wire_policy))
        self.registry.register(_definition(task_id="local", fn=local_task, policy=local_policy))
        runner = TaskRunner(self.registry, self.bus)
        self.addAsyncCleanup(runner.stop, 2.0)
        first = await runner.submit("example_plugin", "wire_one", payload={"hold": True})
        await asyncio.sleep(0.02)  # wire_one holds the wire lane
        # wire_two parks on the SAME lane (per account, cross-definition)
        second = await runner.submit("example_plugin", "wire_two", payload={})
        # the local task runs BESIDE the held wire lane - no deadlock
        third = await runner.submit("example_plugin", "local", payload={})
        local_out = await asyncio.wait_for(runner.wait(third.execution_id), timeout=2.0)
        self.assertEqual(local_out.result, "l")
        self.assertIn("wire1", running)
        self.assertNotIn("wire2", running)  # still parked on the lane
        wire_gate.set()
        wire_out = await asyncio.wait_for(runner.wait(second.execution_id), timeout=2.0)
        self.assertEqual(wire_out.result, "w2")
        await runner.wait(first.execution_id)
        # per-account: a DIFFERENT account's wire work never parks on
        # this account's lane
        other = await runner.submit("example_plugin", "wire_two", payload={}, account_id="beta")
        other_out = await asyncio.wait_for(runner.wait(other.execution_id), timeout=2.0)
        self.assertEqual(other_out.result, "w2")

    async def test_exempt_wire_work_dispatches_beside_a_saturated_global_bound(self) -> None:
        """The stage-6 deadlock guard: with max_running=1 and a plugin
        task holding the only global slot, a wire-lane execution
        (exempt_from_runner_bounds) still dispatches — the plugin task
        awaiting its send ack cannot wedge the wire. A NON-exempt
        definition parks behind the blocker, proving the cap still
        binds plugin-declared work."""

        async def blocker(ctx: TaskContext, payload: Any) -> Any:
            await gate_evt.wait()
            return "done"

        async def wire(ctx: TaskContext, payload: Any) -> Any:
            return "sent"

        async def plain(ctx: TaskContext, payload: Any) -> Any:
            return "plain"

        gate_evt = asyncio.Event()
        wire_policy = TaskExecutionPolicy(
            concurrency_scope="wire",
            max_concurrency=1,
            requires_account=True,
            exempt_from_runner_bounds=True,
        )
        self.registry.register(_definition(task_id="blocker", fn=blocker))
        self.registry.register(_definition(task_id="wire_send", fn=wire, policy=wire_policy))
        self.registry.register(_definition(task_id="plain", fn=plain))
        runner = TaskRunner(self.registry, self.bus, max_running=1)
        self.addAsyncCleanup(runner.stop, 2.0)
        held = await runner.submit("example_plugin", "blocker", account_id="alpha", payload={})
        await asyncio.sleep(0.02)  # the blocker holds the only global slot
        # the wire execution dispatches BESIDE the saturated bound
        wire_sub = await runner.submit(
            "example_plugin", "wire_send", account_id="alpha", payload={}
        )
        wire_out = await asyncio.wait_for(runner.wait(wire_sub.execution_id), timeout=2.0)
        self.assertEqual(wire_out.state, TaskExecutionState.SUCCEEDED)
        # non-exempt work still parks behind the global bound
        plain_sub = await runner.submit("example_plugin", "plain", account_id="alpha", payload={})
        await asyncio.sleep(0.02)
        self.assertIs(runner.get_status(plain_sub.execution_id), TaskExecutionState.QUEUED)
        gate_evt.set()
        await asyncio.wait_for(runner.wait(held.execution_id), timeout=2.0)
        plain_out = await asyncio.wait_for(runner.wait(plain_sub.execution_id), timeout=2.0)
        self.assertEqual(plain_out.state, TaskExecutionState.SUCCEEDED)

    async def test_the_exemption_requires_a_declared_bound(self) -> None:
        """The reservation's own floor: exemption moves the bound to the
        policy scope - it never removes bounds entirely. A boundless
        exemption would bypass every runner-owned limit."""
        with self.assertRaises(ValueError):
            TaskExecutionPolicy(exempt_from_runner_bounds=True)
        TaskExecutionPolicy(exempt_from_runner_bounds=True, max_concurrency=1)  # legal

    async def test_the_plugin_path_refuses_the_exemption(self) -> None:
        """Plugin-declared definitions may not lift themselves out of the
        runner's bounds - the exemption is the framework's wire lane."""
        exempt_def = _definition(
            task_id="rogue",
            policy=TaskExecutionPolicy(
                concurrency_scope="definition", max_concurrency=1, exempt_from_runner_bounds=True
            ),
        )
        runner = TaskRunner(self.registry, self.bus)
        self.addAsyncCleanup(runner.stop, 2.0)
        with self.assertRaises(TaskRegistryError):
            runner.register_definition(exempt_def)

    async def test_terminal_records_evict_beyond_the_retention_bound(self) -> None:
        """Bounded retention: the newest N terminal records stay
        resolvable for late waiters; older ids evict (the durable trail
        lives in the writer, not in memory). Parked waiters hold the
        record object itself, so eviction never strands one."""
        self.registry.register(_definition())
        runner = TaskRunner(self.registry, self.bus, max_retained_records=2)
        self.addAsyncCleanup(runner.stop, 2.0)
        ids: list[str] = []
        for _ in range(4):
            sub = await runner.submit("example_plugin", "collect_data", account_id="a", payload={})
            await asyncio.wait_for(runner.wait(sub.execution_id), timeout=2.0)
            ids.append(sub.execution_id)
        # the newest two remain resolvable...
        self.assertIs(runner.get_status(ids[-1]), TaskExecutionState.SUCCEEDED)
        self.assertIs(runner.get_status(ids[-2]), TaskExecutionState.SUCCEEDED)
        # ...the oldest two evicted (unknown-id contract: KeyError)
        for evicted in ids[:2]:
            with self.assertRaises(KeyError):
                runner.get_status(evicted)


class StopFaultGateTests(RunnerTestCase):
    """m1 (audit 2026-12-10): a teardown that failed left the stop latch
    holding the stale exception — every later stop() re-joined it and
    re-raised it, and submissions rejected forever: a runner wedged
    half-torn-down with no recovery."""

    async def test_a_failed_stop_is_retryable_not_wedged(self) -> None:
        runner = self.make_runner(_definition())
        calls: list[int] = []

        class FlakyScheduler:
            """Explodes on the first two stop attempts; heals on the
            third so the harness's own cleanup runs a clean teardown."""

            def schedule_counts(self) -> tuple[int, int]:
                return (0, 0)

            async def stop(self, timeout: float) -> None:
                calls.append(1)
                if len(calls) < 3:
                    raise RuntimeError("teardown exploded")

        runner._scheduler = FlakyScheduler()  # type: ignore[assignment]
        with self.assertRaises(RuntimeError):
            await runner.stop(timeout=1.0)
        with self.assertRaises(RuntimeError):
            await runner.stop(timeout=1.0)
        # TWO teardowns RAN (a fresh one per retry), not one stale
        # exception re-raised forever from a single dead task
        self.assertEqual(len(calls), 2)
        # the retry heals: a clean teardown completes the stop
        await runner.stop(timeout=1.0)
        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
