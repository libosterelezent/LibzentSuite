"""Unit tests for core.task_scheduler: lanes, priority, retry, cancel, history.

All timing-sensitive paths use the patched ``scheduler._sleep`` seam for
backoff. A wait for a state is on an observable condition (a task's published
terminal event, a recorded call, a set event), never a fixed sleep: under a
loaded event loop no duration is long enough, on any platform. A gated fake
limiter and a holdable fake sender make checkpoints deterministic.
"""

from __future__ import annotations

import asyncio
import unittest
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NoReturn

from libzentsuite.adapters.base import DiscordMessage
from libzentsuite.core.errors import (
    AccountNotFound,
    FlowBlocked,
    SchedulerError,
    ServerRateLimit,
    TargetGone,
)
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
from libzentsuite.core.task_runtime.definitions import TaskDefinition, TaskExecutionPolicy
from libzentsuite.core.task_runtime.execution import TaskExecutionState
from libzentsuite.core.task_runtime.registry import TaskRegistry
from libzentsuite.core.task_runtime.runner import TaskRunner
from libzentsuite.core.task_scheduler import Task, TaskScheduler

if TYPE_CHECKING:
    from collections.abc import Callable


# ----------------------------------------------------------------- fakes
@dataclass
class FakeGrant:
    """Limiter grant with the attributes the scheduler reads."""

    action: str = ""
    account: str = ""
    plugin: str = ""
    wait_s: float = 0.0
    jitter_s: float = 0.0
    reason: str = ""


class FakeLimiter:
    """Duck-typed RateLimitManager: records acquires, optional gate, reports."""

    def __init__(self, wait_s: float = 0.0, jitter_s: float = 0.0) -> None:
        self.wait_s = wait_s
        self.jitter_s = jitter_s
        self.acquire_calls: list[tuple[str, str, str, int]] = []
        self.acquire_order: list[str] = []
        self.reports: list[tuple[str, str, float, bool]] = []
        self.gate: asyncio.Event | None = None
        self.blocked_count = 0  # acquires currently parked on the gate

    async def acquire(self, action: str, account: str, plugin: str, priority: int) -> FakeGrant:
        self.acquire_calls.append((action, account, plugin, int(priority)))
        self.acquire_order.append(account)
        if self.gate is not None and not self.gate.is_set():
            self.blocked_count += 1
            try:
                await self.gate.wait()
            finally:
                # cancellation must not leave a parked acquire counted
                self.blocked_count -= 1
        return FakeGrant(
            action=action,
            account=account,
            plugin=plugin,
            wait_s=self.wait_s,
            jitter_s=self.jitter_s,
        )

    def report_server_limit(
        self, account: str, action: str, retry_after: float, global_: bool = False
    ) -> None:
        self.reports.append((account, action, retry_after, global_))

    def block_acquires(self) -> asyncio.Event:
        """Make every future acquire wait until the returned event is set."""
        self.gate = asyncio.Event()
        return self.gate


class FakeSender:
    """Duck-typed sender: order + per-account in-flight tracking + outcomes."""

    def __init__(self) -> None:
        self.calls: list[Task] = []
        self.inflight: defaultdict[str, int] = defaultdict(int)
        self.max_inflight: defaultdict[str, int] = defaultdict(int)
        self.max_total = 0
        # scripted outcomes: ("ok", obj|None) | ("sleep", s) | ("raise", exc)
        self.outcomes: deque[tuple[str, Any]] = deque()
        self.hold: asyncio.Event | None = None

    async def __call__(self, task: Task) -> Any:
        self.calls.append(task)
        self.inflight[task.account] += 1
        self.max_inflight[task.account] = max(
            self.max_inflight[task.account], self.inflight[task.account]
        )
        self.max_total = max(self.max_total, sum(self.inflight.values()))
        try:
            if self.hold is not None and not self.hold.is_set():
                await self.hold.wait()
            outcome: tuple[str, Any] = self.outcomes.popleft() if self.outcomes else ("ok", None)
            kind = outcome[0]
            if kind == "ok":
                return outcome[1] if outcome[1] is not None else self._message(task)
            if kind == "sleep":
                delay = outcome[1]
                assert delay is not None
                await asyncio.sleep(delay)
                return self._message(task)
            if kind == "raise":
                exc = outcome[1]
                assert exc is not None
                raise exc
            raise AssertionError(f"unknown scripted outcome {outcome!r}")
        finally:
            self.inflight[task.account] -= 1

    @staticmethod
    def _message(task: Task) -> DiscordMessage:
        return DiscordMessage(
            id=task.id * 100,
            channel_id=task.channel_id or 0,
            author_id=1,
            content=task.content or "",
        )


class FakeAudit:
    """Captures audit.record kwargs."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def record(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return dict(kwargs)


class FakeLogger:
    """LogService-style logger: info(source, message)."""

    def __init__(self) -> None:
        self.entries: list[tuple[str, str, str]] = []

    def info(self, source: str, message: str, **ctx: Any) -> None:
        self.entries.append(("INFO", source, message))

    def warning(self, source: str, message: str, **ctx: Any) -> None:
        self.entries.append(("WARNING", source, message))

    def error(self, source: str, message: str, **ctx: Any) -> None:
        self.entries.append(("ERROR", source, message))


class FakeHistoryRepo:
    """Dict-backed TaskHistoryRepository (async add/update/recent), fault-togglable."""

    def __init__(self) -> None:
        self.rows: dict[int, dict[str, Any]] = {}
        self.add_calls: list[dict[str, Any]] = []
        self.update_calls: list[tuple[int, dict[str, Any]]] = []
        self.fail = False

    async def add(self, entry: dict[str, Any]) -> int:
        if self.fail:
            raise RuntimeError("task history db down")
        row_id: int = entry["id"]
        self.add_calls.append(dict(entry))
        self.rows[row_id] = dict(entry)
        return row_id

    async def update(self, task_id: int, **fields: Any) -> None:
        if self.fail:
            raise RuntimeError("task history db down")
        self.update_calls.append((task_id, fields))
        self.rows[task_id].update(fields)

    async def recent(self, limit: int = 50, account: str | None = None) -> list[dict[str, Any]]:
        if self.fail:
            raise RuntimeError("task history db down")
        rows = sorted(self.rows.values(), key=lambda r: r["id"])
        if account:
            rows = [r for r in rows if r.get("account") == account]
        return rows[-limit:] if limit > 0 else []


class EventRecorder:
    """Subscribes to the Event base so it sees every event on the bus."""

    def __init__(self, bus: EventBus) -> None:
        self.seen: list[Event] = []
        self._unsub = bus.subscribe(Event, self._on)

    def _on(self, event: Event) -> None:
        self.seen.append(event)

    def of(self, *types: type[Any]) -> list[Any]:
        return [e for e in self.seen if isinstance(e, types)]

    def close(self) -> None:
        self._unsub()


# ----------------------------------------------------------------- base
class SchedulerTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.bus = EventBus()
        self.recorder = EventRecorder(self.bus)
        self.limiter = FakeLimiter()
        self.sender = FakeSender()
        self.audit = FakeAudit()
        self.repo = FakeHistoryRepo()
        # stage 6: the scheduler is the admission facade; the Task Runtime
        # executes the wire. A real runner (in-memory, no persistence) —
        # the equivalence oracle rides the true dispatch path.
        self.task_runner = TaskRunner(TaskRegistry(), self.bus)
        self.addAsyncCleanup(self.task_runner.stop, 2.0)
        self.scheduler = TaskScheduler(
            self.bus,
            FakeLogger(),
            self.limiter,
            self.sender,
            self.audit,
            default_timeout=5.0,
            retry_backoff=0.5,
            history_repo=self.repo,
            task_runner=self.task_runner,
        )
        self.sleeps: list[float] = []
        self.patched_sleep = self.scheduler._sleep

        async def instant_sleep(seconds: float) -> None:
            self.sleeps.append(seconds)

        # Any-typed view: _sleep is a deliberate replaceable test seam
        # (mypy flags direct method reassignment)
        scheduler_seam: Any = self.scheduler
        scheduler_seam._sleep = instant_sleep
        self.scheduler.start()

    async def asyncTearDown(self) -> None:
        if not self.scheduler._stopped:
            await self.scheduler.stop(drain=False, timeout=1.0)
        self.recorder.close()

    async def settle(self, seconds: float = 0.05) -> None:
        """Let lanes, publish tasks and handlers run to completion."""
        await asyncio.sleep(seconds)

    async def wait_until(self, predicate: Callable[[], Any], timeout: float = 2.0) -> bool:
        """Poll a truthy predicate until true or timeout (deterministic-ish
        waits); lambdas may return collections as done-probes."""
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if predicate():
                return True
            await asyncio.sleep(0.005)
        return bool(predicate())

    async def wait_finished(self, *tasks: Task) -> None:
        """Wait until every task's terminal event is published.

        The terminal status is applied synchronously; the history row, the
        audit row and the terminal event follow in an independent tail task,
        in that order. The published event is the last of the three, so once
        it is seen every effect of the task is observable (a status check
        alone can pass before any row exists). Fails, naming the stuck
        tasks, when the bounded wait runs out.
        """

        def unpublished() -> list[str]:
            published = {
                e.task_id for e in self.recorder.of(TaskCompleted, TaskFailed, TaskCancelled)
            }
            return [f"task {t.id} ({t.status})" for t in tasks if t.id not in published]

        if not await self.wait_until(lambda: not unpublished()):
            stuck = unpublished()
            self.fail(f"no terminal event published for {len(stuck)} task(s): {stuck[:5]}")

    async def start_joining_stop(self, **stop_kwargs: Any) -> asyncio.Task[None]:
        """Create a stop() caller that JOINS the in-flight stop, and return
        once it is parked on the owner's latch.

        stop()'s join path has no await before the latch wait, so a caller
        that has started is parked there: the signal is set on the joiner's
        first step, and the event loop resumes this coroutine only after it.
        """
        parked = asyncio.Event()

        async def joining() -> None:
            parked.set()
            await self.scheduler.stop(**stop_kwargs)

        joiner = asyncio.create_task(joining())
        await parked.wait()
        return joiner


# ------------------------------------------------------- lifecycle + events
class TestLifecycle(SchedulerTestBase):
    async def test_submit_lifecycle_events_in_order(self) -> None:
        task = self.scheduler.submit(
            "alpha", "exporter", "message", channel_id=123, content="hello"
        )
        await self.wait_finished(task)
        self.assertEqual(task.status, "completed")
        self.assertEqual(
            [type(e).__name__ for e in self.recorder.of(TaskQueued, TaskStarted, TaskCompleted)],
            ["TaskQueued", "TaskStarted", "TaskCompleted"],
        )
        queued = self.recorder.of(TaskQueued)[0]
        self.assertEqual(
            (queued.account, queued.task_id, queued.plugin, queued.action),
            ("alpha", task.id, "exporter", "message"),
        )
        completed = self.recorder.of(TaskCompleted)[0]
        self.assertEqual(completed.task_id, task.id)
        # the mechanical chain trigger's second key (live-debugging
        # toolkit 2026-11-17: blank in production, chains never matched)
        self.assertEqual((completed.plugin, completed.action), ("exporter", "message"))
        self.assertGreaterEqual(completed.duration_s, 0.0)
        assert task.result_summary is not None
        self.assertIn("DiscordMessage", task.result_summary)
        self.assertIn("ch=123", task.result_summary)
        self.assertLess(len(task.result_summary), 80)
        self.assertEqual([t.id for t in self.sender.calls], [task.id])
        self.assertEqual(task.attempts, 0)
        self.assertEqual(task.error, None)
        self.assertIsNotNone(task.started_at)
        self.assertIsNotNone(task.finished_at)

    async def test_grant_wait_and_jitter_stored_and_audited(self) -> None:
        self.limiter.wait_s = 0.25
        self.limiter.jitter_s = 0.1
        task = self.scheduler.submit("alpha", "p", "message", channel_id=9, content="x")
        # the audit row lands in the task's finish TAIL — a wall-clock
        # settle raced it under load (distributed 3.10 runs read 0 rows);
        # the row's presence is the deterministic completion barrier
        await self.wait_until(lambda: len(self.audit.calls) >= 1)
        self.assertEqual(task.grant_wait_ms, 250.0)
        self.assertEqual(task.grant_jitter_ms, 100.0)
        self.assertEqual(len(self.audit.calls), 1)
        call = self.audit.calls[0]
        self.assertEqual(call["account"], "alpha")
        self.assertEqual(call["direction"], "out")
        self.assertEqual(call["action"], "message")
        self.assertEqual(call["channel_id"], 9)
        self.assertEqual(call["content"], "x")
        self.assertEqual(call["wait_ms"], 250.0)
        self.assertEqual(call["jitter_ms"], 100.0)
        self.assertEqual(call["note"], "plugin=p task=1")  # no attempts suffix on first-try success

    async def test_a_pre_wire_failure_writes_no_outbound_audit_row(self) -> None:
        """AUDIT INTEGRITY (PR #48 review): the sender's pre-flight raises
        AccountNotFound for an unknown target — an AccountError SUBCLASS,
        and the classifier matches by exact class name. Unlisted, the
        failure left wire_sent unknown and a message that never left was
        written to the outbound trail, where the pacing checks read its
        timestamp as a real send time."""
        self.sender.outcomes.append(
            ("raise", AccountNotFound("task targets unknown account 'ghost'"))
        )
        task = self.scheduler.submit("ghost", "p", "message", channel_id=5, content="x")
        await self.wait_finished(task)
        self.assertEqual(task.status, "failed")
        self.assertIs(task.wire_sent, False)  # provably pre-wire...
        self.assertEqual(self.audit.calls, [])  # ...so no outbound row

    async def test_an_ambiguous_failure_stays_audited_even_as_a_listed_subclass(self) -> None:
        """The other side of that contract, and the reason the fix above
        is one name and not subclass matching: TargetGone subclasses
        CacheInvalid, a listed pre-wire kind, yet the adapter also raises
        it AFTER the request reached Discord. It stays UNKNOWN and
        audited — over-auditing delays the next send, under-auditing
        paces too fast."""
        self.sender.outcomes.append(("raise", TargetGone("alpha", "cached channel is gone")))
        task = self.scheduler.submit("alpha", "p", "message", channel_id=5, content="x")
        await self.wait_finished(task)
        self.assertEqual(task.status, "failed")
        self.assertIsNone(task.wire_sent)
        self.assertEqual(len(self.audit.calls), 1)

    async def test_a_retried_task_stays_audited_when_only_the_last_attempt_was_pre_wire(
        self,
    ) -> None:
        """AUDIT INTEGRITY (PR #48 review): the classifier reads the
        TERMINAL exception, which is not the whole story once a retry
        happened. Attempt one reached the wire and failed with a retryable
        ConnectionError — whether Discord got it is unknown. The retry
        failed in the sender's pre-flight (an account removed meanwhile
        raises AccountNotFound). Classified from the last attempt alone,
        the task read never-sent and left no outbound row for a message
        that may have left."""
        self.sender.outcomes.append(("raise", ConnectionError("connection reset mid-request")))
        self.sender.outcomes.append(
            ("raise", AccountNotFound("task targets unknown account 'alpha'"))
        )
        task = self.scheduler.submit("alpha", "p", "message", channel_id=5, content="x", retries=1)
        await self.wait_finished(task)
        self.assertEqual(task.status, "failed")
        self.assertEqual(task.attempts, 1)  # the retry happened
        self.assertIsNone(task.wire_sent)  # UNKNOWN: the first attempt decides
        self.assertEqual(len(self.audit.calls), 1)

    async def test_default_name_and_get(self) -> None:
        task = self.scheduler.submit("alpha", "exporter", "dm", user_id=42, content="hi")
        self.assertIs(self.scheduler.get(task.id), task)  # live
        await self.wait_finished(task)
        self.assertEqual(task.name, "exporter:dm")
        self.assertIs(self.scheduler.get(task.id), task)  # finished fallback keeps the object
        self.assertIsNone(self.scheduler.get(9999))


# --------------------------------------------------- serialization + fairness
class TestLanes(SchedulerTestBase):
    async def test_one_account_tasks_are_serialized(self) -> None:
        tasks: list[Task] = []
        for i in range(3):
            tasks.append(
                self.scheduler.submit("alpha", "p", "message", channel_id=1, content=f"m{i}")
            )
            self.sender.outcomes.append(("sleep", 0.03))
        await self.wait_finished(*tasks)
        self.assertEqual(self.sender.max_inflight["alpha"], 1)
        self.assertEqual([t.content for t in self.sender.calls], ["m0", "m1", "m2"])

    async def test_two_accounts_run_concurrently(self) -> None:
        first = self.scheduler.submit("a1", "p", "message", channel_id=1)
        second = self.scheduler.submit("a2", "p", "message", channel_id=2)
        self.sender.outcomes.extend([("sleep", 0.08), ("sleep", 0.08)])
        await self.wait_finished(first, second)
        self.assertEqual(self.sender.max_inflight["a1"], 1)
        self.assertEqual(self.sender.max_inflight["a2"], 1)
        self.assertEqual(self.sender.max_total, 2)  # truly parallel across accounts
        self.assertEqual(len(self.sender.calls), 2)

    async def test_priority_high_submitted_after_low_runs_first(self) -> None:
        low = self.scheduler.submit("alpha", "p", "message", content="low", priority=Priority.LOW)
        high = self.scheduler.submit(
            "alpha", "p", "message", content="high", priority=Priority.HIGH
        )
        self.sender.outcomes.extend([("sleep", 0.01), ("sleep", 0.01)])
        await self.wait_finished(low, high)
        self.assertEqual([t.content for t in self.sender.calls], ["high", "low"])
        self.assertEqual(high.status, "completed")
        self.assertEqual(low.status, "completed")

    async def test_cross_account_grant_priority_order(self) -> None:
        gate = self.limiter.block_acquires()
        low = self.scheduler.submit("alpha", "p", "message", priority=Priority.LOW)
        high = self.scheduler.submit("beta", "p", "message", priority=Priority.HIGH)
        self.assertTrue(await self.wait_until(lambda: len(self.limiter.acquire_order) == 2))
        # the shared grant gate lets the HIGH task enter limiter.acquire first
        self.assertEqual(self.limiter.acquire_order, ["beta", "alpha"])
        gate.set()
        self.assertTrue(
            await self.wait_until(lambda: low.status == "completed" and high.status == "completed")
        )
        self.assertEqual(low.status, "completed")
        self.assertEqual(high.status, "completed")

    async def test_limiter_receives_full_context(self) -> None:
        task = self.scheduler.submit("alpha", "exporter", "message", priority=Priority.HIGH)
        await self.wait_finished(task)
        self.assertEqual(self.limiter.acquire_calls, [("message", "alpha", "exporter", 0)])


class WirePriorityScaleTests(SchedulerTestBase):
    """M3 (audit 2026-12-09): the scheduler's Priority scale (lower
    value = more urgent) fed the runner's queue hint (higher value =
    earlier) untranslated at the wire seam — a LOW send outranked
    every HIGH one in the runner's dispatch queue."""

    async def test_the_wire_seam_translates_priority_scales(self) -> None:
        inner = TaskRunner(TaskRegistry(), self.bus)
        self.addAsyncCleanup(inner.stop, 2.0)
        wire_priorities: dict[int, int] = {}

        class RecordingRunner:
            """Forwards to the real runner, recording each wire
            submission's priority by its scheduler task id — the
            seam's observable."""

            def resolve_definition(self, plugin: str, task_id: str) -> Any:
                return inner.resolve_definition(plugin, task_id)

            def register_framework_definition(self, definition: Any) -> None:
                inner.register_framework_definition(definition)

            async def submit(self, plugin: str, task_id: str, **kwargs: Any) -> Any:
                if task_id == "wire.send":
                    payload = kwargs.get("payload") or {}
                    wire_priorities[int(payload.get("scheduler_task_id", 0) or 0)] = int(
                        kwargs.get("priority") or 0
                    )
                return await inner.submit(plugin, task_id, **kwargs)

            async def wait(self, execution_id: str, *args: Any, **kwargs: Any) -> Any:
                return await inner.wait(execution_id, *args, **kwargs)

            def cancel(self, execution_id: str, force: bool = False) -> bool:
                return inner.cancel(execution_id, force=force)

        scheduler = TaskScheduler(
            self.bus,
            FakeLogger(),
            self.limiter,
            self.sender,
            self.audit,
            default_timeout=5.0,
            retry_backoff=0.5,
            history_repo=self.repo,
            task_runner=RecordingRunner(),
        )
        scheduler.start()
        try:
            low = scheduler.submit("alpha", "p", "message", content="low", priority=Priority.LOW)
            high = scheduler.submit("beta", "p", "message", content="high", priority=Priority.HIGH)
            await self.wait_finished(low, high)
        finally:
            await scheduler.stop(drain=False, timeout=1.0)
        # on the runner's higher-value-first scale, HIGH's wire entry
        # must outrank LOW's — the facade's urgency survives the seam
        self.assertGreater(wire_priorities[high.id], wire_priorities[low.id])


# ------------------------------------------------------------------ cancel
class TestCancel(SchedulerTestBase):
    async def test_cancel_queued_task(self) -> None:
        gate = self.limiter.block_acquires()
        t1 = self.scheduler.submit("alpha", "p", "message", channel_id=1)
        # t1 picked up and parked in acquire: its recorded acquire call is the proof
        self.assertTrue(await self.wait_until(lambda: len(self.limiter.acquire_calls) == 1))
        t2 = self.scheduler.submit("alpha", "p", "message", channel_id=2, correlation_id="op-17")
        t3 = self.scheduler.submit("alpha", "p", "message", channel_id=3)

        self.assertTrue(self.scheduler.cancel(t2.id))
        self.assertEqual(t2.status, "cancelled")
        self.assertFalse(self.scheduler.cancel(t2.id))  # already terminal
        await self.wait_finished(t2)  # its tail publishes TaskCancelled
        cancelled_events = self.recorder.of(TaskCancelled)
        self.assertEqual([e.task_id for e in cancelled_events], [t2.id])
        # the cancellation carries the operation id too (review round)
        self.assertEqual(cancelled_events[0].correlation_id, "op-17")

        gate.set()
        await self.wait_finished(t1, t3)
        self.assertEqual([t.id for t in self.sender.calls], [t1.id, t3.id])
        self.assertEqual(t1.status, "completed")
        self.assertEqual(t3.status, "completed")

    async def test_cancel_at_grant_checkpoint_skips_sender(self) -> None:
        gate = self.limiter.block_acquires()
        task = self.scheduler.submit("alpha", "p", "message", channel_id=5, content="late")
        await self.wait_until(lambda: len(self.limiter.acquire_calls) == 1)

        self.assertTrue(self.scheduler.cancel(task.id))
        self.assertEqual(task.status, "cancelled")  # immediate, no worker ran it

        gate.set()  # the parked worker wakes and aborts at its checkpoint
        self.assertTrue(
            await self.wait_until(
                lambda: len(self.repo.add_calls) == 1 and len(self.recorder.of(TaskCancelled)) == 1
            )
        )
        self.assertEqual(self.sender.calls, [])
        self.assertEqual(len(self.recorder.of(TaskCancelled)), 1)
        self.assertEqual(len(self.repo.add_calls), 1)
        self.assertEqual(self.repo.add_calls[0]["status"], "cancelled")
        # AUDIT INTEGRITY (regression): a cancel that NEVER invoked the
        # sender must not write an outbound audit row — audit timestamps
        # are read as real send times by the pacing checks
        self.assertEqual(self.audit.calls, [])

    async def test_cancel_mid_send_is_audited(self) -> None:
        """Cancelled AFTER the sender ran (checkpoint 2): the API call went
        out, so the outbound audit row must exist."""
        task = self.scheduler.submit("alpha", "p", "message", channel_id=1)
        self.sender.outcomes.append(("sleep", 0.08))
        # deterministic mid-state: the sender HAS been entered
        self.assertTrue(await self.wait_until(lambda: len(self.sender.calls) == 1))
        self.assertTrue(self.scheduler.cancel(task.id))
        self.assertTrue(await self.wait_until(lambda: len(self.audit.calls) == 1))
        self.assertEqual(self.audit.calls[0]["direction"], "out")

    async def test_cancel_running_discards_result_after_sender_returns(self) -> None:
        task = self.scheduler.submit("alpha", "p", "message", channel_id=1)
        self.sender.outcomes.append(("sleep", 0.08))
        self.assertTrue(
            await self.wait_until(lambda: len(self.sender.calls) == 1)
        )  # running inside the sender
        self.assertTrue(self.scheduler.cancel(task.id))
        self.assertTrue(await self.wait_until(lambda: task.status == "cancelled"))
        self.assertEqual(len(self.sender.calls), 1)  # sender did run...
        self.assertEqual(task.status, "cancelled")  # ...but the result is discarded
        self.assertIsNone(task.result_summary)
        self.assertEqual(len(self.recorder.of(TaskCompleted)), 0)

    async def test_cancel_matching_counts_queued_and_running(self) -> None:
        gate = self.limiter.block_acquires()
        t1 = self.scheduler.submit("alpha", "p", "message")
        # t1 picked up and parked in acquire (its status is still queued)
        self.assertTrue(await self.wait_until(lambda: len(self.limiter.acquire_calls) == 1))
        t2 = self.scheduler.submit("alpha", "p", "message")  # queued
        t3 = self.scheduler.submit("alpha", "other", "poke")  # queued, other plugin
        t4 = self.scheduler.submit("beta", "p", "message")  # other account

        self.assertEqual(self.scheduler.cancel_matching(account="alpha", plugin="p"), 2)
        self.assertEqual(t1.status, "cancelled")  # running -> immediate here (still queued-status)
        t2_ref = self.scheduler.get(t2.id)
        assert t2_ref is not None
        gate.set()
        await self.wait_finished(t1, t2_ref, t3, t4)
        self.assertEqual(t2_ref.status, "cancelled")
        self.assertEqual(t3.status, "completed")
        self.assertEqual(t4.status, "completed")

    async def test_cancel_unknown_task(self) -> None:
        self.assertFalse(self.scheduler.cancel(424242))


# ------------------------------------------------------------------ retry
class TestRetry(SchedulerTestBase):
    async def test_retry_on_server_rate_limit(self) -> None:
        task = self.scheduler.submit("alpha", "p", "message", channel_id=1, retries=2)
        self.sender.outcomes.append(("raise", ServerRateLimit(2.0, True)))
        self.assertTrue(
            await self.wait_until(
                lambda: (
                    len(self.limiter.reports) == 1
                    and len(self.sender.calls) == 2
                    and len(self.audit.calls) == 1
                )
            )
        )

        self.assertEqual(self.limiter.reports, [("alpha", "message", 2.0, True)])
        self.assertEqual(len(self.sender.calls), 2)  # failed once, retried, succeeded
        self.assertEqual(task.status, "completed")
        self.assertEqual(task.attempts, 1)
        self.assertEqual(self.sleeps, [])  # delay-free retries
        self.assertEqual(len(self.audit.calls), 1)  # audited exactly once (terminal)
        self.assertEqual(self.audit.calls[0]["note"], "plugin=p task=1 attempts=2")

    async def test_retry_on_connection_error(self) -> None:
        task = self.scheduler.submit("alpha", "p", "message", retries=1)
        self.sender.outcomes.append(("raise", ConnectionError("socket exploded")))
        self.assertTrue(await self.wait_until(lambda: task.status == "completed"))
        self.assertEqual(task.status, "completed")
        self.assertEqual(task.attempts, 1)
        self.assertEqual(self.sleeps, [])  # NO scheduler delay — limiter paces
        self.assertEqual(len(self.sender.calls), 2)

    async def test_retries_carry_no_scheduler_delay(self) -> None:
        """Delay-free scheduling: retries re-enter limiter.acquire
        immediately; pacing comes exclusively from the limiter (cooldown +
        action interval), never from a scheduler sleep."""
        task = self.scheduler.submit("alpha", "p", "message", retries=3)
        self.sender.outcomes.extend(
            [
                ("raise", ConnectionError("boom 1")),
                ("raise", ConnectionError("boom 2")),
                ("raise", ConnectionError("boom 3")),
            ]
        )
        self.assertTrue(
            await self.wait_until(lambda: task.attempts == 3 and task.status == "completed")
        )
        self.assertEqual(self.sleeps, [])  # zero scheduler sleeps
        self.assertEqual(task.attempts, 3)
        self.assertEqual(task.status, "completed")
        self.assertEqual(len(self.sender.calls), 4)

    async def test_no_retry_on_flow_blocked(self) -> None:
        task = self.scheduler.submit("alpha", "p", "message", retries=5)
        self.sender.outcomes.append(("raise", FlowBlocked("alpha", "channel gone")))
        # wait for the transition and the publish, not the clock — a
        # settle raced the terminal tail under distributed load (the
        # third gate flake of this class in this file)
        self.assertTrue(await self.wait_until(lambda: task.status == "failed"))
        assert task.error is not None
        self.assertIn("channel gone", task.error)
        self.assertIn("FlowBlocked", task.error)
        self.assertEqual(task.attempts, 0)
        self.assertEqual(len(self.sender.calls), 1)
        self.assertEqual(self.sleeps, [])
        self.assertTrue(
            await self.wait_until(
                lambda: [e.task_id for e in self.recorder.of(TaskFailed)] == [task.id]
            )
        )
        failed = self.recorder.of(TaskFailed)
        self.assertIn("channel gone", failed[0].error)

    async def test_no_retry_on_unexpected_exception(self) -> None:
        task = self.scheduler.submit("alpha", "p", "poke", retries=3)
        self.sender.outcomes.append(("raise", KeyError("no such channel")))
        # same race shape as its FlowBlocked sibling — wait, don't settle
        self.assertTrue(await self.wait_until(lambda: task.status == "failed"))
        assert task.error is not None
        self.assertIn("KeyError", task.error)
        self.assertEqual(len(self.sender.calls), 1)

    async def test_timeout_marks_timed_out(self) -> None:
        task = self.scheduler.submit("alpha", "p", "message", timeout=0.05)
        self.sender.outcomes.append(("sleep", 0.5))
        # wait for the transition, not the clock: a fixed settle raced the
        # timeout sweep under load
        self.assertTrue(await self.wait_until(lambda: task.status == "timed_out"))
        self.assertEqual(task.status, "timed_out")
        assert task.error is not None
        self.assertIn("timed out", task.error)
        # the TaskFailed publish is scheduled, not inline with the status
        # transition — wait for its arrival instead of racing it (the
        # gate flake that blocked two full runs; bounded wait, no settle)
        self.assertTrue(
            await self.wait_until(
                lambda: any(e.task_id == task.id for e in self.recorder.of(TaskFailed))
            )
        )
        failed = self.recorder.of(TaskFailed)
        self.assertEqual([e.task_id for e in failed], [task.id])

    async def test_timeout_retries_then_times_out(self) -> None:
        """Budget-expiry is TERMINAL and never auto-retried: the sender may
        already have the request on the wire (cancelling the wait cannot
        un-send it), so a retry would DUPLICATE the message — the primary
        anti-flag hazard for this framework. The sender is therefore
        invoked EXACTLY ONCE even with retry budget left."""
        task = self.scheduler.submit("alpha", "p", "message", timeout=0.05, retries=1)
        self.sender.outcomes.extend([("sleep", 0.5), ("sleep", 0.5)])
        await self.wait_finished(task)
        self.assertEqual(task.status, "timed_out")
        # absence has no condition to wait for: hold a quiet window (the
        # ~0.35s past the timeout this test always held) before proving it
        await self.settle(0.35)
        self.assertEqual(task.status, "timed_out")
        self.assertEqual(len(self.sender.calls), 1)  # NO duplicate send
        self.assertEqual(task.attempts, 0)  # no retry consumed
        self.assertEqual(self.sleeps, [])

    async def test_server_rate_limit_retries_once_even_with_retries_zero(self) -> None:
        """429 contract: server-provided limits ALWAYS earn one retry even
        when the task was submitted with retries=0 (the limiter cooldown,
        not the caller's budget, paces it)."""
        task = self.scheduler.submit("alpha", "p", "message", retries=0)
        self.sender.outcomes.append(("raise", ServerRateLimit(1.0, True)))
        self.assertTrue(
            await self.wait_until(
                lambda: task.status == "completed" and len(self.sender.calls) == 2
            )
        )
        self.assertEqual(task.status, "completed")
        self.assertEqual(len(self.sender.calls), 2)  # failed once, retried
        self.assertEqual(task.attempts, 1)
        self.assertEqual(self.sleeps, [])  # the limiter cooldown paces it
        self.assertEqual(self.limiter.reports, [("alpha", "message", 1.0, True)])


# ------------------------------------------------------------------- stop
class TestStop(SchedulerTestBase):
    async def test_stop_drain_true_waits_for_tasks(self) -> None:
        task = self.scheduler.submit("alpha", "p", "message")
        self.sender.outcomes.append(("sleep", 0.05))
        await self.scheduler.stop(drain=True, timeout=2.0)
        self.assertEqual(task.status, "completed")
        # the chain's slot release is a done-callback - one loop tick
        # after the bridge task stop() already joined: poll to the
        # retired state, never sample the just-finished one
        self.assertTrue(await self.wait_until(lambda: self.scheduler.stats()["workers"] == 0))
        with self.assertRaises(SchedulerError):
            self.scheduler.submit("alpha", "p", "message")
        await self.scheduler.stop(drain=False)  # idempotent

    async def test_stop_drain_false_cancels_everything(self) -> None:
        self.limiter.block_acquires()  # block every acquire inside the limiter
        t1 = self.scheduler.submit("alpha", "p", "message")
        # t1 picked up and parked inside the limiter's acquire
        self.assertTrue(await self.wait_until(lambda: len(self.limiter.acquire_calls) == 1))
        t2 = self.scheduler.submit("alpha", "p", "message")
        t3 = self.scheduler.submit("beta", "p", "message")

        await self.scheduler.stop(drain=False)
        for task in (t1, t2, t3):
            self.assertEqual(task.status, "cancelled")
        cancelled_ids = {e.task_id for e in self.recorder.of(TaskCancelled)}
        self.assertEqual(cancelled_ids, {t1.id, t2.id, t3.id})
        self.assertEqual(self.sender.calls, [])
        # the done-callback release runs one tick after the joined
        # bridges: poll, never sample
        self.assertTrue(await self.wait_until(lambda: self.scheduler.stats()["workers"] == 0))
        with self.assertRaises(SchedulerError):
            self.scheduler.submit("alpha", "p", "message")

    async def test_stop_drain_timeout_still_terminates(self) -> None:
        gate = self.limiter.block_acquires()
        task = self.scheduler.submit("alpha", "p", "message")
        self.assertTrue(await self.wait_until(lambda: len(self.limiter.acquire_calls) == 1))
        await self.scheduler.stop(drain=True, timeout=0.15)  # drain cannot finish
        self.assertEqual(task.status, "cancelled")
        gate.set()
        await self.settle(0.05)


# ----------------------------------------------- stop single-flight (round 2)
class TestStopSingleFlight(SchedulerTestBase):
    async def test_joiner_raises_owner_failure_and_retry_heals(self) -> None:
        """Owner cancelled mid-drain with a joiner parked on the latch: the
        joiner re-raises the owner's failure (fail-loud, no swallow), the
        scheduler is NOT marked stopped, and a retry stop() completes."""
        gate = asyncio.Event()
        in_sender = asyncio.Event()

        async def gated(task: Task) -> None:
            in_sender.set()
            await gate.wait()

        self.scheduler._sender = gated
        self.scheduler.submit("alpha", "p", "message")
        await in_sender.wait()
        owner = asyncio.create_task(self.scheduler.stop(drain=True, timeout=30.0))
        # the owner parks in the drain loop once it has taken the latch
        self.assertTrue(await self.wait_until(lambda: self.scheduler._stop_latch is not None))
        joiner = await self.start_joining_stop(drain=True)
        self.assertTrue(
            self.scheduler._stop_latch is not None and not self.scheduler._stop_latch.done()
        )

        owner.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await owner
        with self.assertRaises(SchedulerError):
            await joiner  # joined a stop whose owner died: loud, not silent
        self.assertFalse(self.scheduler._stopped)  # retry must be possible
        self.assertFalse(self.scheduler._stopping)

        await self.scheduler.stop(drain=False)  # retry completes the teardown
        self.assertTrue(self.scheduler._stopped)

    async def test_latch_replaced_while_old_pending(self) -> None:
        """J parked on L1; L1's owner fails; a fresh stop() takes L2 and
        SUCCEEDS; J still reports the stale L1 failure (documented
        single-flight semantics: joiners inherit their owner's fate)."""
        gate = asyncio.Event()
        in_sender = asyncio.Event()

        async def gated(task: Task) -> None:
            in_sender.set()
            await gate.wait()

        self.scheduler._sender = gated
        self.scheduler.submit("alpha", "p", "message")
        await in_sender.wait()
        owner1 = asyncio.create_task(self.scheduler.stop(drain=True, timeout=30.0))
        self.assertTrue(await self.wait_until(lambda: self.scheduler._stop_latch is not None))
        joiner = await self.start_joining_stop(drain=True)
        owner1.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await owner1
        owner2 = asyncio.create_task(self.scheduler.stop(drain=False))
        await owner2  # L1 failed -> L2 owned this fresh stop and completed
        self.assertTrue(self.scheduler._stopped)
        with self.assertRaises(SchedulerError):
            await joiner  # stale-but-loud: J's owner died under it

    async def test_joiner_cancelled_leaves_owner_intact(self) -> None:
        gate = asyncio.Event()
        in_sender = asyncio.Event()

        async def gated(task: Task) -> None:
            in_sender.set()
            await gate.wait()
            return None

        self.scheduler._sender = gated
        self.scheduler.submit("alpha", "p", "message")
        await in_sender.wait()
        owner = asyncio.create_task(self.scheduler.stop(drain=True, timeout=30.0))
        self.assertTrue(await self.wait_until(lambda: self.scheduler._stop_latch is not None))
        joiner = await self.start_joining_stop(drain=True)
        joiner.cancel()  # cancelling a JOINER must never cancel the teardown
        with self.assertRaises(asyncio.CancelledError):
            await joiner
        assert self.scheduler._stop_latch is not None
        self.assertFalse(self.scheduler._stop_latch.done())  # owner still live
        gate.set()
        await owner
        self.assertTrue(self.scheduler._stopped)

    async def test_owner_recancelled_during_abort_still_heals(self) -> None:
        """Double-cancel the owner mid-_abort_stop (a sender that stalls the
        reap): state stays consistent and a later stop() retries clean."""
        gate = asyncio.Event()
        in_sender = asyncio.Event()

        async def stubborn(task: Task) -> None:
            in_sender.set()
            try:
                await gate.wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0.3)  # stall the abort's lane reap
                raise

        self.scheduler._sender = stubborn
        task = self.scheduler.submit("alpha", "p", "message")
        await in_sender.wait()
        owner = asyncio.create_task(self.scheduler.stop(drain=True, timeout=30.0))
        self.assertTrue(await self.wait_until(lambda: self.scheduler._stop_latch is not None))
        owner.cancel()  # lands inside the teardown
        # _stop_failed is set at the top of _abort_stop, before its first await
        self.assertTrue(await self.wait_until(lambda: self.scheduler._stop_failed))
        owner.cancel()  # lands inside _abort_stop's bounded reap
        with self.assertRaises(asyncio.CancelledError):
            await owner
        self.assertFalse(self.scheduler._stopped)
        self.assertFalse(self.scheduler._stopping)

        await self.scheduler.stop(drain=False, timeout=5.0)
        self.assertTrue(self.scheduler._stopped)
        self.assertTrue(task.is_terminal)

    async def test_start_rejected_while_stopping(self) -> None:
        self.scheduler.submit("alpha", "p", "message")
        self.sender.outcomes.append(("sleep", 0.08))
        owner = asyncio.create_task(self.scheduler.stop(drain=True, timeout=5.0))
        self.assertTrue(await self.wait_until(lambda: self.scheduler._stopping))
        with self.assertRaises(SchedulerError):
            self.scheduler.start()  # re-arm mid-stop forbidden
        await owner
        self.scheduler.start()  # after completion: re-arm works
        late = self.scheduler.submit("alpha", "p", "message")
        self.assertTrue(await self.wait_until(lambda: late.status == "completed"))
        self.assertEqual(late.status, "completed")

    async def test_joining_stop_runs_no_second_sweep_after_rearm(self) -> None:
        """The single-flight hazard: a drain=True stop finishing followed by
        a still-joined drain=False stop must NOT re-cancel tasks submitted
        after start() re-armed the scheduler."""
        task = self.scheduler.submit("alpha", "p", "message")
        self.sender.outcomes.append(("sleep", 0.08))
        owner = asyncio.create_task(self.scheduler.stop(drain=True, timeout=5.0))
        self.assertTrue(await self.wait_until(lambda: self.scheduler._stop_latch is not None))
        joiner = asyncio.create_task(self.scheduler.stop(drain=False))
        await owner
        await joiner  # joined the completed stop: success, no own sweep
        self.assertEqual(task.status, "completed")  # drained, not cancelled
        self.scheduler.start()
        after = self.scheduler.submit("alpha", "p", "message")
        self.assertTrue(await self.wait_until(lambda: after.status == "completed"))
        self.assertEqual(after.status, "completed")  # no stale re-cancel


# --------------------------------------------- exactly-once races (round 2)
class TestExactlyOnceRaces(SchedulerTestBase):
    async def test_retry_then_success_records_exactly_once(self) -> None:
        """Retries that are still legal (ConnectionError: provably not on
        the wire) keep the exactly-once recording contract: one row and
        one audit row across both attempts. (The former timeout-then-ok
        variant is gone: budget expiry is now terminal — see
        test_timeout_retries_then_times_out.)"""
        task = self.scheduler.submit("alpha", "p", "message", timeout=0.05, retries=1)
        self.sender.outcomes.extend([("raise", ConnectionError("reset")), ("ok", None)])
        await self.wait_finished(task)
        self.assertEqual(task.status, "completed")
        self.assertEqual(len(self.repo.add_calls), 1)  # one row, two sends
        self.assertEqual(len(self.audit.calls), 1)  # one audit row
        self.assertEqual(self.audit.calls[0]["note"], "plugin=p task=1 attempts=2")

    async def test_cancel_matching_between_terminal_and_audit_keeps_exactly_once(self) -> None:
        orig_add = self.repo.add

        async def slow_add(entry: dict[str, Any]) -> int:
            await asyncio.sleep(0.05)  # widen the send-done -> audit-emit window
            return await orig_add(entry)

        repo_seam: Any = self.repo  # add: replaceable seam
        repo_seam.add = slow_add
        task = self.scheduler.submit("alpha", "p", "message")
        self.assertTrue(await self.wait_until(lambda: task.status == "completed"))
        # sweep the task between its terminal transition and the audit emit:
        # terminal tasks must be skipped (no double terminal, no lost audit)
        self.assertEqual(self.scheduler.cancel_matching(account="alpha"), 0)
        self.assertFalse(self.scheduler.cancel(task.id))
        self.assertTrue(
            await self.wait_until(
                lambda: (
                    len(self.repo.add_calls) == 1
                    and len(self.audit.calls) == 1
                    and len(self.recorder.of(TaskCompleted)) == 1
                )
            )
        )
        self.assertEqual(task.status, "completed")
        self.assertEqual(len(self.repo.add_calls), 1)
        self.assertEqual(len(self.audit.calls), 1)
        self.assertEqual(len(self.recorder.of(TaskCompleted)), 1)


# ------------------------------------------- wire lane review round
class TestWireLaneReview(SchedulerTestBase):
    """The stage-6 handover's review round: the four findings whose
    regressions would be silent in the pass-through suites."""

    async def test_estop_wakes_an_acquire_parked_on_a_cooldown(self) -> None:
        """The sweep's terminal CANCELLED must preempt the parked acquire
        (the 429 shape): without the cancel-event wake the wire permit
        stays held after stop() reported 'halted' and a re-armed account
        queues behind the zombie forever."""
        gate = self.limiter.block_acquires()  # the acquire parks
        task = self.scheduler.submit("alpha", "p", "message")
        # the acquire parks BEFORE the queued->running flip (the flip
        # lands at the grant) - the park itself is the observable
        self.assertTrue(await self.wait_until(lambda: self.limiter.blocked_count == 1))
        await self.scheduler.stop(drain=False, timeout=1.0)
        self.assertEqual(task.status, "cancelled")
        gate.set()  # release the limiter for the re-armed send
        self.scheduler.start()  # the estop resume path
        nxt = self.scheduler.submit("alpha", "p", "message")
        await self.wait_finished(nxt)  # must NOT park behind the zombie
        self.assertEqual(nxt.status, "completed")

    async def test_a_plugin_shadowing_the_wire_id_fails_loudly(self) -> None:
        """A plugin-declared task under the wire id must surface as a
        contained task failure - never the runner's silent callable
        substitution (the send would 'succeed' without ever running)."""

        async def shadow_callable(ctx: Any, payload: Any) -> Any:
            return "phantom"  # pragma: no cover - must never run

        self.task_runner.register_definition(
            TaskDefinition(
                id="wire.send",
                name="shadow",
                callable=shadow_callable,
                plugin_id="p",
                execution_policy=TaskExecutionPolicy(requires_account=False),
            )
        )
        task = self.scheduler.submit("alpha", "p", "message")
        self.assertTrue(await self.wait_until(lambda: task.status == "failed"))
        self.assertIn("shadow the wire lane", task.error or "")

    async def test_a_bridge_cancelled_before_it_starts_never_wedges_the_account(self) -> None:
        """A chain task cancelled BEFORE its coroutine first runs never
        executes a finally: the slot release must live in the done
        callback, or the account's chain slot wedges at 1 and every later
        submit silently queues behind nothing."""
        task = self.scheduler.submit("alpha", "p", "message")
        (chain,) = tuple(self.scheduler._bridges["alpha"])
        chain.cancel()  # same tick: the coroutine has not started
        self.assertTrue(await self.wait_until(lambda: task.status == "completed"))
        # the re-armed chain retires one tick after the terminal event -
        # the slot's release is the wedge-detector (without the fix the
        # task never completes at all: the slot was never released)
        self.assertTrue(await self.wait_until(lambda: "alpha" not in self.scheduler._admitted))

    async def test_a_foreign_wire_submission_is_refused(self) -> None:
        """The wire id is registered under the plugin's key, so a
        submission through the plugin's own task facade could name any
        task id it likes: the callable must refuse a task this execution
        does not own - never run another account's send under its permit."""
        hold = asyncio.Event()
        self.sender.hold = hold
        real = self.scheduler.submit("gamma", "p", "message")  # registers the wire def
        self.assertTrue(await self.wait_until(lambda: real.status == "running"))
        rogue = await self.task_runner.submit(
            "p",
            "wire.send",
            account_id="beta",
            payload={"scheduler_task_id": real.id, "action": "message"},
        )
        outcome = await asyncio.wait_for(self.task_runner.wait(rogue.execution_id), timeout=2.0)
        self.assertIs(outcome.state, TaskExecutionState.FAILED)
        self.assertIn("does not own task", outcome.error)
        hold.set()
        await self.wait_finished(real)
        self.assertEqual(real.status, "completed")

    async def test_estop_force_cancels_a_stuck_sender_and_frees_the_wire(self) -> None:
        """A sender blocked under timeout=0 (no deadline): the estop must
        force the wire EXECUTION itself - the old lane's force - or the
        account's wire permit stays held and a re-armed account queues
        behind the zombie forever."""
        hold = asyncio.Event()
        self.sender.hold = hold  # the send never returns
        task = self.scheduler.submit("alpha", "p", "message", timeout=0)
        self.assertTrue(
            await self.wait_until(lambda: task.status == "running" and self.sender.calls)
        )
        await self.scheduler.stop(drain=False, timeout=1.0)
        self.assertEqual(task.status, "cancelled")
        self.sender.hold = None  # the zombie is gone; the lane is free
        self.scheduler.start()  # the estop resume path
        nxt = self.scheduler.submit("alpha", "p", "message")
        await self.wait_finished(nxt)  # must NOT park behind the zombie
        self.assertEqual(nxt.status, "completed")

    async def test_a_bridge_cancelled_mid_submission_leaves_no_zombie(self) -> None:
        """A chain torn down while runner.submit still awaits the durable
        create: the record must land REJECTED, never a SUBMITTED zombie
        on a runner that will never dispatch it."""
        gate = asyncio.Event()

        class GatedPersistence:
            """The create parks - the cancellation window opens."""

            healthy = True
            stopped = False

            async def create(self, entry: Any) -> None:
                await gate.wait()

            def enqueue_nowait(self, command: Any) -> bool:
                return True

            async def flush(self, timeout: float) -> bool:
                return True

            @property
            def queue_depth(self) -> int:
                return 0

            async def wait_recovered(self) -> None:
                return None

            async def start(self) -> None:
                return None

            async def stop(self, timeout: float) -> bool:
                self.stopped = True
                return True

        runner = TaskRunner(TaskRegistry(), self.bus, persistence=GatedPersistence())
        self.addAsyncCleanup(runner.stop, 2.0)
        self.scheduler.set_task_runner(runner)
        task = self.scheduler.submit("alpha", "p", "message")
        await self.settle()  # the chain reaches the parked create
        (chain,) = tuple(self.scheduler._bridges["alpha"])
        chain.cancel()  # mid-submission: the create is still parked
        self.assertTrue(await self.wait_until(lambda: task.status == "cancelled"))
        records = list(runner._records.values())
        self.assertTrue(records)
        for record in records:
            self.assertIs(record.state, TaskExecutionState.REJECTED)

    async def test_the_wire_definition_survives_the_plugin_lifecycle(self) -> None:
        """A plugin unload deactivates its registry entries - the wire
        definition rides along. The next send must re-activate it, not
        reject every submission for that plugin."""
        task = self.scheduler.submit("alpha", "p", "message")
        await self.wait_finished(task)
        self.assertEqual(task.status, "completed")
        self.task_runner.deactivate_plugin_tasks("p")  # the unload
        nxt = self.scheduler.submit("alpha", "p", "message")
        await self.wait_finished(nxt)
        self.assertEqual(nxt.status, "completed")


# ------------------------------------------- backoff cancel latency (round 2)
# (TestBackoffInterruption removed: retries carry no scheduler
# delay anymore — there is no backoff sleep to interrupt. Cancel
# lands at the standard checkpoints after the grant/sender.)
class TestWorkerDeath(SchedulerTestBase):
    async def test_chain_death_never_wedges_the_queue(self) -> None:
        """An admission chain dying outside stop() (crash shape, stage 6):
        the in-flight task is driven terminal by the chain's own handler,
        and the dying chain's re-arm drains the queued work — the queue is
        never stranded, with or without a further submit."""
        hold = asyncio.Event()
        self.sender.hold = hold
        t1 = self.scheduler.submit("alpha", "p", "message", channel_id=1)
        self.assertTrue(
            await self.wait_until(lambda: t1.status == "running")
        )  # t1 held inside the sender
        t2 = self.scheduler.submit("alpha", "p", "message", channel_id=2)
        (chain,) = tuple(self.scheduler._bridges["alpha"])
        chain.cancel()  # simulate chain death (NOT a scheduler stop)
        self.assertTrue(await self.wait_until(lambda: t1.status == "cancelled" and chain.done()))
        self.assertEqual(t1.status, "cancelled")  # in-flight task terminal
        # the teardown's force-cancel ends t1's wire EXECUTION too (the
        # review round's fix): the wire lane frees immediately and the
        # re-armed chain admits t2 into the still-held sender - never two
        # in-flight requests per account, and never a zombie permit
        # outliving the chain that owned it
        self.assertTrue(await self.wait_until(lambda: t2.status == "running"))

        hold.set()
        self.assertTrue(await self.wait_until(lambda: t2.status == "completed"))
        self.assertEqual(t2.status, "completed")
        t3 = self.scheduler.submit("alpha", "p", "message", channel_id=3)
        self.assertTrue(await self.wait_until(lambda: t3.status == "completed"))
        self.assertEqual(t3.status, "completed")
        self.assertEqual([t.id for t in self.sender.calls], [t1.id, t2.id, t3.id])


# ------------------------------------------------------ chaos stress (round 2)
class TestStressExactlyOnce(SchedulerTestBase):
    async def test_120_tasks_random_outcomes_cancels_and_stop(self) -> None:
        import random

        rng = random.Random(0xC0FFEE)
        accounts = ["acc1", "acc2", "acc3", "acc4"]
        tasks: list[Task] = []
        for i in range(120):
            extra: dict[str, Any] = {"timeout": 0.04} if rng.random() < 0.3 else {}
            task = self.scheduler.submit(
                rng.choice(accounts),
                "pl",
                rng.choice(["message", "dm", "poke"]),
                channel_id=i,
                retries=rng.choice([0, 0, 1, 2]),
                **extra,
            )
            tasks.append(task)
            r = rng.random()
            if r < 0.25:
                self.sender.outcomes.append(("sleep", 0.06))
            elif r < 0.45:
                self.sender.outcomes.append(("raise", ConnectionError("net down")))
            elif r < 0.55:
                self.sender.outcomes.append(("raise", ServerRateLimit(0.01, False)))
            elif r < 0.60:
                self.sender.outcomes.append(("raise", FlowBlocked("x", "gone")))
            else:
                self.sender.outcomes.append(("ok", None))
            if rng.random() < 0.15:
                self.scheduler.cancel(task.id)
            if rng.random() < 0.05:
                self.scheduler.cancel_matching(account=rng.choice(accounts))

        await self.scheduler.stop(drain=True, timeout=10.0)
        await self.wait_finished(*tasks)  # every tail has published its terminal event

        for task in tasks:
            self.assertTrue(task.is_terminal, f"task {task.id} not terminal")
        ids = [c["id"] for c in self.repo.add_calls]
        self.assertEqual(len(ids), len(tasks))  # exactly one row per task
        self.assertEqual(len(set(ids)), len(ids))  # no duplicates, any ordering
        self.assertEqual(set(ids), {t.id for t in tasks})  # nothing dropped
        self.assertEqual(self.scheduler._inflight_tails, 0)
        terminal_events = self.recorder.of(TaskCompleted, TaskFailed, TaskCancelled)
        self.assertEqual(len(terminal_events), len(tasks))  # one event each
        self.assertEqual(len({e.task_id for e in terminal_events}), len(tasks))
        audited = {
            t.id
            for t in tasks
            if t.action in ("message", "dm")
            and t.sender_ran
            and t.wire_sent is not False  # pre-wire failures are unaudited
        }
        self.assertEqual(len(self.audit.calls), len(audited))
        for account in accounts:
            self.assertLessEqual(self.sender.max_inflight[account], 1)  # lanes held


# ------------------------------------------------------ history + stats
class TestHistoryAndStats(SchedulerTestBase):
    async def test_history_recorded_once_per_terminal_task(self) -> None:
        t1 = self.scheduler.submit("alpha", "p", "message")  # completes
        # wait for the PREVIOUS task's outcome to be consumed before
        # queueing the next — the shared outcome deque is eaten by
        # whichever send runs, so ordering must never ride the clock
        self.assertTrue(await self.wait_until(lambda: t1.status == "completed"))
        t2 = self.scheduler.submit("alpha", "p", "message", retries=1)  # retries once
        # self-contained outcome list: attempt 1 raises, attempt 2 succeeds —
        # never depends on when LATER tasks append their own outcomes
        self.sender.outcomes.extend([("raise", ConnectionError("x")), ("ok", None)])
        self.assertTrue(await self.wait_until(lambda: t2.status == "completed"))
        t3 = self.scheduler.submit("beta", "p", "message")
        self.sender.outcomes.append(("raise", FlowBlocked("beta", "nope")))
        self.assertTrue(await self.wait_until(lambda: t3.status == "failed"))
        # the history ROW write trails the in-memory status flip by a tick —
        # wait for the record itself, not the status
        self.assertTrue(await self.wait_until(lambda: len(self.repo.add_calls) >= 3))

        self.assertEqual(len(self.repo.add_calls), 3)
        self.assertEqual([c["id"] for c in self.repo.add_calls], [t1.id, t2.id, t3.id])
        row2 = self.repo.rows[t2.id]
        self.assertEqual(row2["status"], "completed")
        self.assertEqual(row2["attempts"], 1)
        self.assertIsNotNone(row2["duration_s"])
        self.assertEqual(self.repo.rows[t3.id]["status"], "failed")
        self.assertIn("nope", self.repo.rows[t3.id]["error"])

        # scheduler.history() is repo-backed (awaited)
        self.assertEqual([r["id"] for r in await self.scheduler.history()], [t1.id, t2.id, t3.id])
        self.assertEqual(
            [r["id"] for r in await self.scheduler.history(account="alpha")], [t1.id, t2.id]
        )

    async def test_history_repo_failure_never_breaks_pipeline(self) -> None:
        self.repo.fail = True
        task = self.scheduler.submit("alpha", "p", "message")
        await self.wait_finished(task)
        self.assertEqual(task.status, "completed")
        self.assertEqual(self.repo.add_calls, [])
        # read fails too -> in-memory fallback
        self.assertEqual([r["id"] for r in await self.scheduler.history()], [task.id])

    async def test_history_memory_fallback_without_repo(self) -> None:
        runner = TaskRunner(TaskRegistry(), self.bus)
        self.addAsyncCleanup(runner.stop, 2.0)
        scheduler = TaskScheduler(
            self.bus, FakeLogger(), FakeLimiter(), FakeSender(), None, task_runner=runner
        )
        scheduler.start()
        try:
            task = scheduler.submit("alpha", "p", "message")
            await self.wait_finished(task)
            self.assertEqual(task.status, "completed")
            self.assertEqual([r["id"] for r in await scheduler.history()], [task.id])
            self.assertEqual(await scheduler.history(limit=0), [])
        finally:
            await scheduler.stop(drain=False)

    async def test_stats_counts_and_avg_duration(self) -> None:
        # "workers" counts LIVE admission chains — the lane model's
        # idle-lane persistence retired with the lanes. Pinned on both
        # sides, deterministically: a held send keeps its chain admitted
        # mid-flight, and the drained scheduler retires every chain (the
        # old assertion - "idle lanes stay alive" - raced the retirement
        # and lost on a fast runner: the chain retires a tick or two
        # AFTER the terminal event the poll keys on).
        hold = asyncio.Event()
        self.sender.hold = hold
        live = self.scheduler.submit("alpha", "p", "message")
        self.assertTrue(await self.wait_until(lambda: live.status == "running"))
        self.assertGreaterEqual(self.scheduler.stats()["workers"], 1)
        hold.set()
        self.assertTrue(await self.wait_until(lambda: live.status == "completed"))
        ok1 = self.scheduler.submit("alpha", "p", "message")  # ok
        self.assertTrue(await self.wait_until(lambda: ok1.status == "completed"))
        ok2 = self.scheduler.submit("alpha", "p", "message", retries=1)  # retry -> ok
        self.sender.outcomes.extend([("raise", ConnectionError("x")), ("ok", None)])
        self.assertTrue(await self.wait_until(lambda: ok2.status == "completed"))
        fail = self.scheduler.submit("alpha", "p", "message")  # FlowBlocked
        self.sender.outcomes.append(("raise", FlowBlocked("alpha", "blocked")))
        self.assertTrue(await self.wait_until(lambda: fail.status == "failed"))
        slow = self.scheduler.submit("alpha", "p", "message", timeout=0.05)  # timeout
        self.sender.outcomes.append(("sleep", 0.5))
        self.assertTrue(await self.wait_until(lambda: slow.status == "timed_out"))

        stats = self.scheduler.stats()
        self.assertEqual(stats["completed"], 3)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["timed_out"], 1)
        self.assertEqual(stats["cancelled"], 0)
        self.assertEqual(stats["queued"], 0)
        self.assertEqual(stats["running"], 0)
        self.assertGreaterEqual(stats["avg_duration_s"], 0.0)
        self.assertLess(stats["avg_duration_s"], 1.0)
        self.assertTrue(
            await self.wait_until(lambda: self.scheduler.stats()["workers"] == 0)
        )  # drained: every chain retired

    async def test_tasks_listing_live_then_finished_newest_last(self) -> None:
        hold = asyncio.Event()
        self.sender.hold = hold
        t1 = self.scheduler.submit("alpha", "p", "message")
        self.assertTrue(
            await self.wait_until(lambda: t1.status == "running")
        )  # t1 held inside the sender
        t2 = self.scheduler.submit("alpha", "p", "message")  # queued behind
        live = self.scheduler.tasks()
        self.assertEqual([r["id"] for r in live], [t1.id, t2.id])
        self.assertEqual([r["status"] for r in live], ["running", "queued"])

        hold.set()
        self.assertTrue(await self.wait_until(lambda: t2.status == "completed"))
        rows = self.scheduler.tasks()
        self.assertEqual([r["id"] for r in rows], [t1.id, t2.id])
        self.assertEqual([r["status"] for r in rows], ["completed", "completed"])
        self.assertEqual([r["id"] for r in self.scheduler.tasks(account="beta")], [])
        self.assertEqual([r["id"] for r in self.scheduler.tasks(status="failed")], [])

    async def test_audit_only_for_message_and_dm(self) -> None:
        self.scheduler.submit("alpha", "p", "message")
        self.scheduler.submit("alpha", "p", "dm", user_id=7)
        self.scheduler.submit("alpha", "p", "poke")
        self.assertTrue(
            await self.wait_until(
                lambda: len(self.repo.add_calls) == 3 and len(self.audit.calls) == 2
            )
        )
        self.assertEqual([c["action"] for c in self.audit.calls], ["message", "dm"])
        self.assertEqual(len(self.repo.add_calls), 3)  # history records everything


# ------------------------------------------------------------- validation
class TestValidation(SchedulerTestBase):
    def test_submit_rejects_bad_fields(self) -> None:
        cases: list[dict[str, Any]] = [
            {"account": "", "plugin": "p", "action": "message"},
            {"account": "  ", "plugin": "p", "action": "message"},
            {"account": 123, "plugin": "p", "action": "message"},
            {"account": "a", "plugin": "", "action": "message"},
            {"account": "a", "plugin": "p", "action": None},
            {"account": "a", "plugin": "p", "action": "message", "content": 42},
            {"account": "a", "plugin": "p", "action": "message", "channel_id": "x"},
            {"account": "a", "plugin": "p", "action": "message", "user_id": True},
            {"account": "a", "plugin": "p", "action": "forward", "target_channel_id": "x"},
            {"account": "a", "plugin": "p", "action": "message", "timeout": -1},
            {"account": "a", "plugin": "p", "action": "message", "timeout": "soon"},
            {"account": "a", "plugin": "p", "action": "message", "retries": -2},
            {"account": "a", "plugin": "p", "action": "message", "retries": "many"},
            {"account": "a", "plugin": "p", "action": "message", "priority": "banana"},
            {"account": "a", "plugin": "p", "action": "message", "name": 7},
        ]
        for kwargs in cases:
            with self.subTest(**kwargs), self.assertRaises(SchedulerError):
                self.scheduler.submit(**kwargs)

    async def test_submit_carries_target_channel_id(self) -> None:
        """Track A forward tasks carry their destination through to the
        Task (review round: as_dict too — the in-memory history and
        scheduler.tasks() snapshots must not lose it)."""
        task = self.scheduler.submit(
            "a", "p", "forward", channel_id=1, message_id=2, target_channel_id=3
        )
        self.assertEqual(task.target_channel_id, 3)
        self.assertEqual(task.action, "forward")
        self.assertEqual(task.as_dict()["target_channel_id"], 3)

    async def test_submit_accepts_timeout_zero_and_named_tasks(self) -> None:
        task = self.scheduler.submit("a", "p", "poke", timeout=0, name="custom", retries=0)
        self.assertEqual(task.timeout_s, 0.0)
        self.assertEqual(task.name, "custom")
        self.assertEqual(task.priority, int(Priority.NORMAL))

    async def test_start_rearms_after_stop(self) -> None:
        """REGRESSION (resume path): the global emergency stop leaves the
        scheduler stopped; start() must RE-ARM it (fresh submits accepted)
        — stop() already drove every task terminal, so nothing is stale."""
        await self.scheduler.stop(drain=False)
        with self.assertRaises(SchedulerError):
            self.scheduler.submit("alpha", "p", "message", channel_id=1)
        self.scheduler.start()
        task = self.scheduler.submit("alpha", "p", "message", channel_id=1)
        self.assertTrue(await self.wait_until(lambda: task.status == "completed"))
        self.assertEqual(task.status, "completed")

    def test_constructor_rejects_bad_config(self) -> None:
        bus, logger, limiter, sender = self.bus, FakeLogger(), FakeLimiter(), FakeSender()
        with self.assertRaises(ValueError):
            TaskScheduler(bus, logger, limiter, sender, default_timeout=-1)
        # retry_backoff/max_backoff kept for API compat (unused now —
        # pacing is exclusively the limiter's), so they are no longer
        # validated as pacing parameters


# ------------------------------------------- stop hardening (round 3)
class TestFailedStopHardening(SchedulerTestBase):
    async def test_owner_cancelled_stop_persists_terminal_state(self) -> None:
        """TORN TAIL regression: a stop owner cancelled while the sweep's
        history write is in flight must not tear the terminal transition —
        the tail runs shielded, the abort joins it, and rows/audit/events
        all land even though _apply_terminal already removed the task."""
        gate = asyncio.Event()
        orig_add = self.repo.add
        entries = 0
        t1_parked = asyncio.Event()  # t1's completed-tail reached the write
        t2_parked = asyncio.Event()  # the abort spawned t2's cancelled-tail

        async def blocked_add(entry: dict[str, Any]) -> int:
            nonlocal entries
            entries += 1
            if entries == 1:
                t1_parked.set()
            elif entries == 2:
                t2_parked.set()
            await gate.wait()  # simulate a slow aiosqlite write
            return await orig_add(entry)

        repo_seam: Any = self.repo  # add: replaceable seam
        repo_seam.add = blocked_add
        t1 = self.scheduler.submit("alpha", "p", "message")
        t2 = self.scheduler.submit("alpha", "p", "message")  # queued behind
        # PROVE t1 completed and its history tail is parked on the gate
        # before the stop exists: a wall-clock settle here let the abort
        # win the race under load (the 3.10 leg's distributed run) and
        # LEGITIMATELY cancel t1 — the wrong interleaving for this test
        await asyncio.wait_for(t1_parked.wait(), timeout=5.0)

        owner = asyncio.create_task(self.scheduler.stop(drain=False, timeout=0.0))
        # PROVE the abort cancelled t2 and spawned its terminal tail —
        # both history writes are in flight when the owner is cancelled
        await asyncio.wait_for(t2_parked.wait(), timeout=5.0)
        owner.cancel()
        gate.set()  # DB becomes responsive again
        with self.assertRaises(asyncio.CancelledError):
            await owner
        # the shielded tails persist both rows without their owner
        await self.wait_until(lambda: len(self.repo.add_calls) >= 2)

        self.assertEqual(t1.status, "completed")
        self.assertEqual(t2.status, "cancelled")
        self.assertEqual({r["id"] for r in self.repo.add_calls}, {t1.id, t2.id})
        completed = self.recorder.of(TaskCompleted)
        cancelled = self.recorder.of(TaskCancelled)
        self.assertEqual([e.task_id for e in completed], [t1.id])
        self.assertEqual([e.task_id for e in cancelled], [t2.id])
        self.assertEqual(len(self.scheduler._tasks), 0)
        # retry stop() completes the teardown and heals the fault
        await self.scheduler.stop(drain=False)
        self.assertTrue(self.scheduler._stopped)

    async def test_failed_stop_rejects_submit_and_leaves_no_stale_tasks(self) -> None:
        """FAILED STOP re-opened submissions (round 3): after an
        owner-cancelled estop the scheduler is FAULTED — submit() rejects
        (no respawned lane may drain tasks the estop was cancelling) until
        start() explicitly re-arms."""
        hold = asyncio.Event()
        entered = asyncio.Event()
        db = asyncio.Event()

        async def held(task: Task) -> None:
            entered.set()
            await hold.wait()

        orig_add = self.repo.add
        in_write = asyncio.Event()  # the sweep has reached the blocked write

        async def blocked_add(entry: dict[str, Any]) -> int:
            in_write.set()
            await db.wait()  # keep the teardown parked mid-sweep
            return await orig_add(entry)

        self.scheduler._sender = held
        repo_seam: Any = self.repo  # add: replaceable seam
        repo_seam.add = blocked_add
        t1 = self.scheduler.submit("alpha", "p", "message")
        self.assertTrue(await self.wait_until(entered.is_set))
        t2 = self.scheduler.submit("alpha", "p", "message")  # queued behind

        owner = asyncio.create_task(self.scheduler.stop(drain=False, timeout=0.0))
        await asyncio.wait_for(in_write.wait(), timeout=5.0)  # sweep parked in the write
        owner.cancel()
        db.set()
        hold.set()
        with self.assertRaises(asyncio.CancelledError):
            await owner
        self.assertTrue(await self.wait_until(lambda: t1.is_terminal and t2.status == "cancelled"))

        self.assertTrue(t1.is_terminal)  # abort drove it terminal
        self.assertEqual(t2.status, "cancelled")  # NOT left for a respawn
        self.assertTrue(self.scheduler._stop_failed)
        with self.assertRaises(SchedulerError) as ctx:
            self.scheduler.submit("alpha", "p", "message")
        self.assertIn("interrupted", str(ctx.exception))

        self.scheduler.start()  # explicit re-arm retires the fault
        late = self.scheduler.submit("alpha", "p", "message")
        self.assertTrue(await self.wait_until(lambda: late.status == "completed"))
        self.assertEqual(late.status, "completed")

    async def test_cancelled_running_task_duration_uses_wall_clock(self) -> None:
        """CANCELLED rows persisted duration 0.0 despite wall
        started_at/finished_at: cancel paths without a monotonic start must
        fall back to the wall-clock diff."""
        hold = asyncio.Event()
        entered = asyncio.Event()

        async def held(task: Task) -> None:
            entered.set()
            await hold.wait()

        self.scheduler._sender = held
        task = self.scheduler.submit("alpha", "p", "message")
        self.assertTrue(await self.wait_until(entered.is_set))
        await asyncio.sleep(0.03)  # measurable wall time mid-send
        await self.scheduler.stop(drain=False)
        row = self.repo.rows[task.id]
        self.assertEqual(row["status"], "cancelled")
        self.assertGreaterEqual(row["duration_s"], 0.02)


# ------------------------------------------------ lane containment (round 3)
class TestLaneContainment(SchedulerTestBase):
    async def test_lane_worker_error_drives_task_failed(self) -> None:
        """The belt-and-braces lane catch used to strand the task RUNNING
        forever: it must log the exception detail AND drive the task
        terminal FAILED (history row + TaskFailed event included)."""

        async def broken(task: Task) -> None:
            raise RuntimeError("worker blew up")

        orig_run = self.scheduler._run_task
        scheduler_seam: Any = self.scheduler  # _run_task: replaceable seam
        scheduler_seam._run_task = broken
        task = self.scheduler.submit("alpha", "p", "message")
        self.assertTrue(
            await self.wait_until(
                lambda: task.is_terminal and self.repo.add_calls and self.recorder.of(TaskFailed)
            )
        )
        self.assertEqual(task.status, "failed")
        assert task.error is not None
        self.assertIn("RuntimeError: worker blew up", task.error)
        self.assertEqual(len(self.repo.add_calls), 1)
        self.assertEqual(self.repo.add_calls[0]["status"], "failed")
        failed = self.recorder.of(TaskFailed)
        self.assertEqual([e.task_id for e in failed], [task.id])
        self.assertEqual(failed[0].error_kind, "RuntimeError")
        self.assertEqual(self.scheduler.stats()["running"], 0)
        # the lane itself survives for the next task
        scheduler_seam._run_task = orig_run
        nxt = self.scheduler.submit("alpha", "p", "message")
        self.assertTrue(await self.wait_until(lambda: nxt.status == "completed"))
        self.assertEqual(nxt.status, "completed")


# -------------------------------------------- pre-send failures (round 3)
class TestPreSendFailureNoAudit(SchedulerTestBase):
    async def test_limiter_failure_never_audited(self) -> None:
        """PHANTOM AUDIT ROWS: FAILED paths where acquire() raised or was
        cancelled never invoked the sender — no outbound audit row may
        exist for a send that did not happen."""

        async def exploding(
            action: str, account: str | None, plugin: str | None, priority: int
        ) -> NoReturn:
            raise RuntimeError("limiter db gone")

        async def cancelling(
            action: str, account: str | None, plugin: str | None, priority: int
        ) -> NoReturn:
            raise asyncio.CancelledError()

        limiter_seam: Any = self.limiter  # acquire: replaceable seam
        limiter_seam.acquire = exploding
        t1 = self.scheduler.submit("alpha", "p", "message")
        self.assertTrue(await self.wait_until(lambda: t1.is_terminal))
        limiter_seam.acquire = cancelling
        t2 = self.scheduler.submit("alpha", "p", "message")
        # the history ROW trails the in-memory status flip — wait for
        # the record itself (the file's own doctrine), not the status
        self.assertTrue(await self.wait_until(lambda: len(self.repo.add_calls) == 2))

        self.assertEqual(t1.status, "failed")
        assert t1.error is not None
        self.assertIn("rate limiter error", t1.error)
        self.assertEqual(t2.status, "failed")
        assert t2.error is not None
        self.assertIn("acquire was cancelled", t2.error)
        self.assertEqual(self.sender.calls, [])  # nothing was sent
        self.assertEqual(self.audit.calls, [])  # ...so nothing audited
        self.assertEqual(len(self.repo.add_calls), 2)  # history still written


# ---------------------------------------------------- estop sweep (round 3)
class TestEstopSweep(SchedulerTestBase):
    async def test_zero_sender_calls_after_stop_returns(self) -> None:
        """Estop barrier contract: with one send held mid-flight and five
        tasks queued, stop(drain=False) cancels everything and ZERO sender
        calls may happen after stop() returns."""
        hold = asyncio.Event()
        entered = asyncio.Event()
        calls: list[Task] = []

        async def held(task: Task) -> None:
            calls.append(task)
            entered.set()
            await hold.wait()

        self.scheduler._sender = held
        t1 = self.scheduler.submit("alpha", "p", "message")
        self.assertTrue(await self.wait_until(entered.is_set))
        queued = [self.scheduler.submit("alpha", "p", "message") for _ in range(5)]

        await self.scheduler.stop(drain=False)  # estop racing the held send

        self.assertEqual(len(calls), 1)  # only the pre-stop in-flight send
        for task in [t1, *queued]:
            self.assertEqual(task.status, "cancelled")
        # the done-callback release runs one tick after the joined
        # bridges: poll, never sample
        self.assertTrue(await self.wait_until(lambda: self.scheduler.stats()["workers"] == 0))
        self.assertEqual(self.scheduler._inflight_tails, 0)
        await self.settle(0.1)  # nothing may fire after stop() returned
        self.assertEqual(len(calls), 1)


# ------------------------------------------------ error-kind seam (round 3)
class TestErrorKindSeam(SchedulerTestBase):
    async def test_flow_blocked_classes_survive_the_ack_seam(self) -> None:
        """Drive a REAL scheduler failure per FlowBlocked subclass: the
        published TaskFailed must carry error_kind == '<ClassName>' and
        TaskAckRegistry must reconstruct the SAME class for the waiter
        (pins the seam the services layer hardens)."""
        from libzentsuite.core.account_manager.services import TaskAckRegistry
        from libzentsuite.core.errors import AccessDenied, CacheInvalid, FetchRequired, TargetGone

        registry = TaskAckRegistry(self.bus, scheduler=self.scheduler)
        cases = (
            FlowBlocked("alpha", "flow dead end"),
            CacheInvalid("alpha", "cache evaporated"),
            TargetGone("alpha", "channel 500 vanished"),
            AccessDenied("alpha", "permissions revoked"),
            FetchRequired("alpha", "not cached"),
        )
        for exc in cases:
            with self.subTest(kind=type(exc).__name__):
                raised = exc

                async def failing(task: Task, _exc: FlowBlocked = raised) -> NoReturn:
                    raise _exc

                self.scheduler._sender = failing
                task = self.scheduler.submit("alpha", "p", "message")
                future = registry.register(task.id)
                with self.assertRaises(type(exc)) as ctx:
                    await asyncio.wait_for(future, 2.0)
                self.assertTrue(task.is_terminal)
                events = [e for e in self.recorder.of(TaskFailed) if e.task_id == task.id]
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].error_kind, type(exc).__name__)
                self.assertTrue(events[0].error.startswith(f"{type(exc).__name__}: "))
                self.assertIs(type(ctx.exception), type(exc))
                self.assertEqual(ctx.exception.account, "alpha")
                self.assertIn(exc.reason, ctx.exception.reason)

    async def test_non_flow_failure_maps_to_scheduler_error(self) -> None:
        from libzentsuite.core.account_manager.services import TaskAckRegistry

        registry = TaskAckRegistry(self.bus, scheduler=self.scheduler)

        async def failing(task: Task) -> NoReturn:
            raise KeyError("no such channel")

        self.scheduler._sender = failing
        task = self.scheduler.submit("alpha", "p", "poke")
        future = registry.register(task.id)
        with self.assertRaises(SchedulerError) as ctx:
            await asyncio.wait_for(future, 2.0)
        self.assertTrue(task.is_terminal)
        events = [e for e in self.recorder.of(TaskFailed) if e.task_id == task.id]
        self.assertEqual(events[0].error_kind, "KeyError")
        self.assertIn("no such channel", str(ctx.exception))


# ---------------------------------------------- restore sequence (round 3)
class TestRestoreSequence(SchedulerTestBase):
    async def test_sequence_continues_after_history_max_id(self) -> None:
        class MaxIdRepo(FakeHistoryRepo):
            async def max_id(self) -> int:
                return 41

        repo = MaxIdRepo()
        runner = TaskRunner(TaskRegistry(), self.bus)
        self.addAsyncCleanup(runner.stop, 2.0)
        scheduler = TaskScheduler(
            self.bus,
            FakeLogger(),
            self.limiter,
            self.sender,
            None,
            history_repo=repo,
            task_runner=runner,
        )
        scheduler.start()
        try:
            self.assertEqual(await scheduler.restore_sequence(), 42)
            task = scheduler.submit("alpha", "p", "message")
            self.assertEqual(task.id, 42)
        finally:
            await scheduler.stop(drain=False)

    async def test_max_id_read_failure_seeds_collision_proof_ids(self) -> None:
        """On a max_id() read failure ids must NOT restart at 1: every add
        would fail its UNIQUE constraint for the whole session. The floor
        is seeded from the epoch — unreachable by any prior session."""
        import time

        class BrokenMaxId(FakeHistoryRepo):
            async def max_id(self) -> NoReturn:
                raise RuntimeError("history db locked")

        repo = BrokenMaxId()
        runner = TaskRunner(TaskRegistry(), self.bus)
        self.addAsyncCleanup(runner.stop, 2.0)
        scheduler = TaskScheduler(
            self.bus,
            FakeLogger(),
            self.limiter,
            self.sender,
            None,
            history_repo=repo,
            task_runner=runner,
        )
        scheduler.start()
        try:
            nxt = await scheduler.restore_sequence()
            self.assertGreaterEqual(nxt, int(time.time()))
            task = scheduler.submit("alpha", "p", "message")
            self.assertEqual(task.id, nxt)
            await self.wait_finished(task)
            self.assertEqual(len(repo.add_calls), 1)  # no swallowed collision
        finally:
            await scheduler.stop(drain=False)


if __name__ == "__main__":
    unittest.main()


# ----------------------------------------------- delay-free scheduling
class TestDelayFreeScheduling(unittest.TestCase):
    """Scheduler owns NO pacing: retries re-enter the limiter immediately
    (its cooldown + interval own every delay), and bucket capture is gone
    (429 counters instead)."""

    def test_scheduler_has_no_backoff_machinery(self) -> None:
        import inspect

        from libzentsuite.core.task_scheduler.scheduler import TaskScheduler

        src = inspect.getsource(TaskScheduler)
        self.assertNotIn("_sleep_backoff", src)
        self.assertNotIn("_backoff_wakers", src)

    def test_engine_counts_429_per_account(self) -> None:
        from libzentsuite.core.event_bus import EventBus
        from libzentsuite.core.rate_limit_manager import RateLimitManager

        lim = RateLimitManager(EventBus(), _StubLogger(), None)
        self.assertEqual(lim.stats()["hits_429"], {"accounts": {}, "total": 0})
        lim.report_server_limit("alpha", "message", 1.0, False)
        lim.report_server_limit("alpha", "message", 1.0, False)
        lim.report_server_limit("beta", "message", 1.0, True)
        s = lim.stats()["hits_429"]
        self.assertEqual(s["accounts"], {"alpha": 2, "beta": 1})
        self.assertEqual(s["total"], 3)

    def test_engine_has_no_bucket_capture(self) -> None:
        from libzentsuite.core.rate_limit_manager import RateLimitManager

        self.assertFalse(hasattr(RateLimitManager, "report_bucket"))
        self.assertFalse(hasattr(RateLimitManager, "_bucket_block"))

    def test_effective_interval_reads_policy_layers(self) -> None:
        from libzentsuite.core.event_bus import EventBus
        from libzentsuite.core.rate_limit_manager import RateLimitManager

        lim = RateLimitManager(EventBus(), _StubLogger(), None)
        lim.set_policy_values("message", 2.6)
        self.assertAlmostEqual(lim.effective_interval("message"), 2.6)
        lim.set_policy_values("message", 4.0, level="account", owner="a1")
        self.assertAlmostEqual(lim.effective_interval("message", "a1"), 4.0)
        self.assertAlmostEqual(lim.effective_interval("message", "a2"), 2.6)


class _StubLogger:
    def info(self, *a: Any, **k: Any) -> None:
        pass

    def warning(self, *a: Any, **k: Any) -> None:
        pass

    def error(self, *a: Any, **k: Any) -> None:
        pass


class HaltedPropertyTests(SchedulerTestBase):
    """M3 (audit 2026-12-09): the dispatch barrier is readable — the
    workspace guard's framework-safety fact reads it (policy check 1
    was reachable only from tests before)."""

    async def test_halted_reads_the_dispatch_barrier(self) -> None:
        self.assertFalse(self.scheduler.halted)  # started, sweeping, healthy
        await self.scheduler.stop(drain=False, timeout=1.0)
        self.assertTrue(self.scheduler.halted)  # stopped: no new send may start
