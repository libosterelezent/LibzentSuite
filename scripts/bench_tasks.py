#!/usr/bin/env python3
"""bench_tasks — Task Runtime performance-contract bench (addendum §18.1).

The first profiling campaign's measurement tool (Stage 1): every leg
prints its measured value against the budget it informs — the budgets
are provisional until this campaign's numbers land back in the
addendum's table (profile first, never guess). OFFLINE: an in-memory
runner, a recording fake bus, a no-op repository fake, and temp-dir
SQLite — cleaned up on exit. Nothing here gates CI (§18.4); the bench
runs on demand and in the weekly health sweep.

LEGS
----
  dispatch latency     submit-to-callable-started on the in-memory
                       runner (no persistence), p50/p99 over N
                       iterations. Budget: p99 <= 5 ms.
  durable acceptance   the same path with the Stage-1 write in it —
                       submit + the AWAITED initial task_executions
                       row over temp-dir SQLite (submit() becomes
                       awaitable in the wiring wave; this measures its
                       cost), p50/p99. Budget: p99 <= 25 ms.
  writer drain         N no-op transitions enqueued through the bounded
                       writer against a no-op repository fake; the
                       sustained drain rate. Budget: >= 1,000/s.
  timer overhead       DEFERRED — recurrence lands in Stage 3.
  health snapshot      DEFERRED — the health surface lands in Stage 4.
  event emit           N publish_nowait emits on a recording fake bus
                       (the dispatch-path emit contract; subscribers
                       are never awaited), per-emit p50/p99.
                       Budget: p99 <= 100 µs.

Mechanical failures (a drain that did not finish, a dropped command,
lost work) crash the bench loudly — a silent bench is a wrong bench.
Over-budget numbers are REPORTED, not failed: the campaign informs
the budget table, it does not gate on it.

MEASURED (first campaign, 2026-12-04, repo checkout, Python 3.13.18,
Windows, quiet loop, single run — your machine WILL differ; rerun
before trusting):

  dispatch latency     p50 0.20 ms   p99 0.76 ms   (budget 5 ms)
  durable acceptance   p50 2.48 ms   p99 4.52 ms   (budget 25 ms)
  writer drain         170,820 transitions/s       (budget 1,000/s)
  event emit           p50 0.30 µs   p99 1.60 µs   (budget 100 µs)

Usage:
    python scripts/bench_tasks.py [--iterations 200] [--transitions 1000]
                                   [--emits 1000]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from libzentsuite.core.task_runtime.definitions import (  # noqa: E402
    TaskDefinition,
    TaskExecutionPolicy,
)
from libzentsuite.core.task_runtime.events import TaskExecutionStarted  # noqa: E402
from libzentsuite.core.task_runtime.execution import TaskExecutionState  # noqa: E402
from libzentsuite.core.task_runtime.persistence import (  # noqa: E402
    ExecutionPersistenceCommand,
    TaskExecutionWriter,
)
from libzentsuite.core.task_runtime.registry import TaskRegistry  # noqa: E402
from libzentsuite.core.task_runtime.runner import TaskRunner  # noqa: E402
from libzentsuite.database.db import Database  # noqa: E402

if TYPE_CHECKING:
    from typing import Any

    from libzentsuite.core.event_bus import Event
    from libzentsuite.core.task_runtime.context import TaskContext

#: addendum §18.1 budget table — provisional until this campaign's
#: numbers land back in the section
DISPATCH_BUDGET_S = 0.005
ACCEPTANCE_BUDGET_S = 0.025
DRAIN_BUDGET_TPS = 1_000.0
EMIT_BUDGET_S = 100e-6

BENCH_PLUGIN_ID = "bench_plugin"
BENCH_TASK_ID = "noop"

#: untimed warmup iterations so the measured window is steady-state
#: (the first submit also spawns the dispatch worker)
WARMUP_ITERATIONS = 5


def _pct(times: list[float], fraction: float) -> float:
    """Nearest-rank percentile of the sample (``fraction`` in [0, 1])."""
    ordered = sorted(times)
    return ordered[round(fraction * (len(ordered) - 1))]


class _RecordingBus:
    """The runner's bus-seam fake (the runner-test precedent): the
    dispatch-path emit contract, publish_nowait, recorded."""

    def __init__(self) -> None:
        self.events: list[Event] = []

    def publish_nowait(self, event: Event) -> asyncio.Task[None] | None:
        self.events.append(event)
        return None


class _StartSignal:
    """The bench callable: sets the current event the moment dispatch
    starts it — submit-to-callable-started is the measured window."""

    def __init__(self) -> None:
        self.current: asyncio.Event | None = None

    async def __call__(self, ctx: TaskContext, payload: Any) -> Any:
        event = self.current
        if event is not None:
            event.set()
        return None


class _NoopRepository:
    """A repository-seam fake whose writes return immediately: the drain
    leg measures the queue machinery, not the disk (real-SQLite costs
    show up in the durable-acceptance leg; disk numbers: bench_db.py)."""

    def __init__(self) -> None:
        self.transitions = 0
        self.creates = 0

    async def create(self, entry: dict[str, Any]) -> None:
        self.creates += 1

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
        self.transitions += 1


def _make_runner() -> tuple[TaskRunner, _StartSignal]:
    """A fresh in-memory runner with one registered no-op task."""
    registry = TaskRegistry()
    signal = _StartSignal()
    registry.register(
        TaskDefinition(
            id=BENCH_TASK_ID,
            name="Bench noop",
            callable=signal,
            plugin_id=BENCH_PLUGIN_ID,
            execution_policy=TaskExecutionPolicy(requires_account=False),
        )
    )
    return TaskRunner(registry, _RecordingBus()), signal


def _acceptance_entry(execution_id: str) -> dict[str, Any]:
    """The write-side entry the runner's submit path lands (Stage 1)."""
    return {
        "id": execution_id,
        "plugin_id": BENCH_PLUGIN_ID,
        "task_id": BENCH_TASK_ID,
        "state": "queued",
        "payload": {},
        "created_at": time.time(),
    }


async def _leg_dispatch(iterations: int) -> dict[str, float]:
    """Leg 1 — submit-to-callable-started, in-memory (no persistence)."""
    runner, signal = _make_runner()
    times: list[float] = []
    try:
        for i in range(WARMUP_ITERATIONS + iterations):
            signal.current = asyncio.Event()
            t0 = time.perf_counter()
            submission = await runner.submit(BENCH_PLUGIN_ID, BENCH_TASK_ID)
            assert submission.status is TaskExecutionState.QUEUED
            async with asyncio.timeout(5.0):
                await signal.current.wait()
            elapsed = time.perf_counter() - t0
            if i >= WARMUP_ITERATIONS:
                times.append(elapsed)
            await runner.wait(submission.execution_id, timeout=5.0)
    finally:
        await runner.stop(timeout=10.0)
    return {"n": float(len(times)), "p50_s": _pct(times, 0.50), "p99_s": _pct(times, 0.99)}


async def _leg_durable_acceptance(iterations: int, tmp: Path) -> dict[str, float]:
    """Leg 2 — the same path with the Stage-1 write in it: submit, the
    AWAITED initial row, dispatch start. The queued transitions ride
    the writer (fire-and-forget, never the measured path) and drain
    concurrently against the same SQLite file — steady-state
    contention, the shape the wired submit() will run in."""
    db = Database(tmp / "acceptance.db")
    await db.connect()
    writer = TaskExecutionWriter(db.task_executions)
    await writer.start()
    runner, signal = _make_runner()
    times: list[float] = []
    try:
        for i in range(WARMUP_ITERATIONS + iterations):
            signal.current = asyncio.Event()
            t0 = time.perf_counter()
            submission = await runner.submit(BENCH_PLUGIN_ID, BENCH_TASK_ID)
            assert submission.status is TaskExecutionState.QUEUED
            await writer.create(_acceptance_entry(submission.execution_id))
            async with asyncio.timeout(5.0):
                await signal.current.wait()
            elapsed = time.perf_counter() - t0
            if i >= WARMUP_ITERATIONS:
                times.append(elapsed)
            assert writer.enqueue_nowait(
                ExecutionPersistenceCommand(submission.execution_id, "running")
            )
            assert writer.enqueue_nowait(
                ExecutionPersistenceCommand(
                    submission.execution_id, "succeeded", result={"ok": True}
                )
            )
            await runner.wait(submission.execution_id, timeout=5.0)
        assert await writer.flush(timeout=30.0), "durable-acceptance leg did not drain"
        assert writer.dropped_commands == 0, (
            f"durable-acceptance leg dropped {writer.dropped_commands} commands"
        )
    finally:
        await runner.stop(timeout=10.0)
        await writer.stop(timeout=10.0)
        await db.close()
    return {"n": float(len(times)), "p50_s": _pct(times, 0.50), "p99_s": _pct(times, 0.99)}


async def _leg_writer_drain(transitions: int) -> dict[str, float]:
    """Leg 3 — the bounded writer's sustained drain rate (queue
    machinery over a no-op repository; flush(5.0) must drain it)."""
    repository = _NoopRepository()
    writer = TaskExecutionWriter(repository)
    await writer.start()
    t0 = time.perf_counter()
    for i in range(transitions):
        assert writer.enqueue_nowait(ExecutionPersistenceCommand(f"exec-{i}", "running"))
    t_enqueued = time.perf_counter()
    assert await writer.flush(timeout=5.0), "drain leg did not flush within its budget"
    t_drained = time.perf_counter()
    assert repository.transitions == transitions, (
        f"drain leg applied {repository.transitions}/{transitions} transitions"
    )
    assert writer.dropped_commands == 0, f"drain leg dropped {writer.dropped_commands}"
    await writer.stop(timeout=5.0)
    total_s = max(t_drained - t0, 1e-9)
    return {
        "n": float(transitions),
        "enqueue_s": t_enqueued - t0,
        "flush_s": t_drained - t_enqueued,
        "total_s": total_s,
        "tps": transitions / total_s,
    }


def _leg_event_emit(emits: int) -> dict[str, float]:
    """Leg 6 — per-emit cost of publish_nowait on the dispatch path."""
    bus = _RecordingBus()
    events = [
        TaskExecutionStarted(
            execution_id=f"exec-{i}",
            plugin_id=BENCH_PLUGIN_ID,
            task_id=BENCH_TASK_ID,
        )
        for i in range(emits)
    ]
    times: list[float] = []
    for event in events:
        t0 = time.perf_counter()
        bus.publish_nowait(event)
        times.append(time.perf_counter() - t0)
    assert len(bus.events) == emits, "emit leg lost events"
    return {"n": float(emits), "p50_s": _pct(times, 0.50), "p99_s": _pct(times, 0.99)}


def _print_latency(label: str, summary: dict[str, float], budget_s: float, *, unit: str) -> None:
    scale = 1e3 if unit == "ms" else 1e6
    over = summary["p99_s"] > budget_s
    note = "  << OVER BUDGET (informational: budgets are provisional)" if over else ""
    print(
        f"  {label} p50: {summary['p50_s'] * scale:.2f} {unit}   "
        f"{label} p99: {summary['p99_s'] * scale:.2f} {unit}   "
        f"(budget: p99 <= {budget_s * scale:.0f} {unit}; n = {int(summary['n'])}){note}"
    )


def _print_drain(summary: dict[str, float]) -> None:
    under = summary["tps"] < DRAIN_BUDGET_TPS
    note = "  << UNDER BUDGET (informational: budgets are provisional)" if under else ""
    print(
        f"  {int(summary['n'])} no-op transitions — enqueue {summary['enqueue_s'] * 1e3:.2f} ms, "
        f"flush {summary['flush_s'] * 1e3:.2f} ms — {summary['tps']:,.0f} transitions/s "
        f"(budget: >= {DRAIN_BUDGET_TPS:,.0f}/s){note}"
    )


async def main_async(iterations: int, transitions: int, emits: int) -> int:
    print(f"bench_tasks — Task Runtime performance contract (python {sys.version.split()[0]})")
    print("the first profiling campaign's evidence; budgets are provisional (addendum §18.1)\n")
    with tempfile.TemporaryDirectory(prefix="task-bench-") as raw:
        tmp = Path(raw)
        print("leg 1 — dispatch latency (in-memory runner, no persistence)")
        _print_latency("dispatch", await _leg_dispatch(iterations), DISPATCH_BUDGET_S, unit="ms")
        print("leg 2 — durable acceptance (submit + awaited row + dispatch start, temp-dir SQLite)")
        _print_latency(
            "acceptance",
            await _leg_durable_acceptance(iterations, tmp),
            ACCEPTANCE_BUDGET_S,
            unit="ms",
        )
        print("leg 3 — writer drain (bounded writer, no-op repository fake)")
        _print_drain(await _leg_writer_drain(transitions))
        print("leg 4 — timer overhead: deferred (recurrence lands in Stage 3)")
        print("leg 5 — health snapshot: deferred (the health surface lands in Stage 4)")
        print("leg 6 — event emit (fake bus, publish_nowait)")
        _print_latency("emit", _leg_event_emit(emits), EMIT_BUDGET_S, unit="µs")
    print(
        "\nNumbers are machine-dependent; rerun before trusting. Over-budget lines are"
        "\ninformational — the campaign informs the budget table; CI stays ungated (§18.4)."
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Task Runtime performance-contract bench (addendum §18.1)"
    )
    parser.add_argument("--iterations", type=int, default=200, help="latency-leg iterations")
    parser.add_argument("--transitions", type=int, default=1_000, help="drain-leg transitions")
    parser.add_argument("--emits", type=int, default=1_000, help="emit-leg events")
    args = parser.parse_args()
    return asyncio.run(
        main_async(max(1, args.iterations), max(1, args.transitions), max(1, args.emits))
    )


if __name__ == "__main__":
    raise SystemExit(main())
