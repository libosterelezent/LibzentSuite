"""Overseer evaluator tests (phase 3): transitions, incidents, stalls,
and the worker's stop semantics. Deterministic and offline — an
injected clock, in-memory fakes for the incident store and telemetry
(the repository contracts are pinned in test_overseer_incidents.py /
test_overseer_telemetry.py), no real database, no live accounts.
"""

from __future__ import annotations

import asyncio
import time
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from libzentsuite.core.overseer.evaluator import (
    _RETRY_CAP,
    MONITORED_COMPONENTS,
    HealthEvaluator,
)
from libzentsuite.core.overseer.incidents import Incident, IncidentSeverity
from libzentsuite.core.overseer.registry import ComponentRegistry
from libzentsuite.core.overseer.states import HealthState
from libzentsuite.core.task_runtime.health import TaskRunnerHealth


class FakeIncidentRepo:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []
        self.fail = False
        #: per-call outcomes consumed from the head ("fail" | "block" |
        #: "ok"); an exhausted script falls back to ``fail``
        self.script: list[str] = []
        self.blocked = asyncio.Event()

    async def add(self, entry: dict[str, Any]) -> int:
        outcome = self.script.pop(0) if self.script else ("fail" if self.fail else "ok")
        if outcome == "fail":
            raise RuntimeError("incident store down")
        if outcome == "block":
            self.blocked.set()
            await asyncio.Event().wait()  # until the caller is cancelled
        self.entries.append(dict(entry))
        return len(self.entries)


class FakeTelemetry:
    def __init__(self) -> None:
        self.ordinary: list[dict[str, Any]] = []
        self.critical: list[dict[str, Any]] = []
        self._failures = 0

    def record(self, entry: dict[str, Any]) -> None:
        self.ordinary.append(dict(entry))

    def record_critical(self, entry: dict[str, Any]) -> None:
        self.critical.append(dict(entry))

    def stats(self) -> dict[str, int]:
        return {"ordinary_db_failures": self._failures, "critical_lost": 0}

    def fail_writes(self) -> None:
        self._failures += 5


class FakeAccounts:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows if rows is not None else []
        self.raise_on_call = False

    async def accounts(self) -> list[dict[str, Any]]:
        if self.raise_on_call:
            raise RuntimeError("manager unreachable")
        return [dict(r) for r in self.rows]


class FakeScheduler:
    def __init__(self, stats: dict[str, Any] | None = None) -> None:
        self._stats = stats or {}
        self.raise_on_call = False

    def stats(self) -> dict[str, Any]:
        if self.raise_on_call:
            raise RuntimeError("scheduler stats unavailable")
        return dict(self._stats)


class FakePlugins:
    """``states()`` over a per-account map of errored runtime rows."""

    def __init__(self, errored: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self._errored = errored or {}

    def states(self, account: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self._errored.get(account, [])]

    def dispatch_stats(self, account: str) -> dict[str, int]:
        return {"dropped": 0, "in_flight": 0, "running": 0}


class FakeLimiter:
    def warnings(self) -> list[dict[str, Any]]:
        return []


class FakeBus:
    """``stats()`` over a mutable counters dict: a test moves a counter
    between passes to land a loss in the window it chooses."""

    def __init__(self) -> None:
        self.counters = {
            "queued": 0,
            "dropped": 0,
            "control_dropped": 0,
            "unattributed_cancels": 0,
        }

    def stats(self) -> dict[str, int]:
        return dict(self.counters)


class FakeSignals:
    def __init__(self, ages: list[float]) -> None:
        self._rows = [SimpleNamespace(created_at=time.time() - age) for age in ages]

    async def pending(self, limit: int) -> list[Any]:
        return self._rows[:limit]


class FakeRuns:
    def __init__(self, runs: list[dict[str, Any]]) -> None:
        self._runs = runs

    async def chain_runs(
        self, workspace: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        return [dict(r) for r in self._runs]


class FakeWorkspaceSource:
    """The workspace_service binding: anything with .signals/.workspaces."""

    def __init__(self, pending_ages: list[float] | None = None, runs: list[dict] | None = None):
        self.signals = FakeSignals(pending_ages or [])
        self.workspaces = FakeRuns(runs or [])


class _GatedSignals:
    """A signal read that parks until released (or cancelled)."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()

    async def pending(self, limit: int) -> list[Any]:
        self.entered.set()
        await self.gate.wait()
        return []


class GatedWorkspaceSource:
    """The workspace binding whose signal read parks: where a pass is
    caught by a cancellation mid-observation."""

    def __init__(self) -> None:
        self.signals = _GatedSignals()
        self.workspaces = FakeRuns([])


class FakeTaskRuntimeSource:
    """The task_runtime binding: a callable over a swappable snapshot."""

    def __init__(self, snapshot: TaskRunnerHealth) -> None:
        self.snapshot = snapshot

    def __call__(self) -> TaskRunnerHealth:
        return self.snapshot


def _runtime_snapshot(**overrides: Any) -> TaskRunnerHealth:
    """A clean section-14 snapshot with per-test overrides."""
    base: dict[str, Any] = {
        "state": "running",
        "queue_depth": 0,
        "running_count": 0,
        "scheduled_count": 0,
        "blocked_schedule_count": 0,
        "consecutive_dispatch_rejections": 0,
        "persistence_queue_depth": 0,
        "persistence_healthy": True,
        "last_event_at": None,
        "last_dispatch_at": None,
        "last_completion_at": None,
        "oldest_queued_age_s": None,
        "oldest_running_age_s": None,
        "observed_at": datetime.now(UTC),
    }
    base.update(overrides)
    return TaskRunnerHealth(**base)


class EvaluatorCase(unittest.IsolatedAsyncioTestCase):
    def _evaluator(self, **kwargs: Any) -> tuple[HealthEvaluator, FakeIncidentRepo, FakeTelemetry]:
        registry = ComponentRegistry()
        incident_repo = FakeIncidentRepo()
        telemetry = FakeTelemetry()
        evaluator = HealthEvaluator(
            registry, incident_repo, telemetry, clock=lambda: 1000.0, **kwargs
        )
        evaluator.bind("account_manager", FakeAccounts())
        evaluator.bind("plugin_manager", FakePlugins())
        evaluator.bind("scheduler", FakeScheduler())
        evaluator.bind("limiter", FakeLimiter())
        evaluator.bind("bus", FakeBus())
        evaluator.bind("database", telemetry)
        evaluator.bind("workspace_service", FakeWorkspaceSource())
        evaluator.bind("task_runtime", FakeTaskRuntimeSource(_runtime_snapshot()))
        return evaluator, incident_repo, telemetry


class RegistrationTests(unittest.TestCase):
    def test_the_monitored_roster_is_registered_at_construction(self) -> None:
        registry = ComponentRegistry()
        HealthEvaluator(registry, FakeIncidentRepo(), FakeTelemetry(), clock=lambda: 1000.0)
        self.assertEqual(
            registry.component_ids(), tuple(sorted(cid for cid, _, _ in MONITORED_COMPONENTS))
        )
        for cid, _kind, deps in MONITORED_COMPONENTS:
            self.assertEqual(registry.status(cid).unresolved_dependencies, ())
            self.assertEqual(registry.status(cid).health, HealthState.UNKNOWN)

    def test_bind_rejects_unknown_components(self) -> None:
        evaluator = HealthEvaluator(
            ComponentRegistry(), FakeIncidentRepo(), FakeTelemetry(), clock=lambda: 0.0
        )
        with self.assertRaises(ValueError):
            evaluator.bind("nonsense", object())


class EvaluationPassTests(EvaluatorCase):
    async def test_first_pass_transitions_everything_to_healthy(self) -> None:
        evaluator, incidents, _telemetry = self._evaluator()
        report = await evaluator.evaluate()
        # every source is bound in this fixture: an observation failure
        # is a regression, never a reduced expectation (review
        # 2026-12-04 — derive nothing from observed errors)
        self.assertEqual(report["errors"], {})
        self.assertEqual(len(report["transitions"]), len(MONITORED_COMPONENTS))
        self.assertTrue(all(t["to"] == "healthy" for t in report["transitions"]))
        self.assertEqual(report["incidents_opened"], 0)
        self.assertEqual(incidents.entries, [])
        self.assertEqual(evaluator.evaluations, 1)

    async def test_failure_opens_one_incident_and_persists_it(self) -> None:
        evaluator, incidents, _ = self._evaluator()
        evaluator.bind(
            "account_manager",
            FakeAccounts([{"name": "beta", "status": "failed", "last_error": "boom"}]),
        )
        report = await evaluator.evaluate()
        self.assertEqual(report["components"]["account_manager"]["health"], "degraded")
        self.assertEqual(report["incidents_opened"], 1)
        self.assertEqual(len(incidents.entries), 1)
        entry = incidents.entries[0]
        self.assertEqual(entry["severity"], IncidentSeverity.MEDIUM)
        self.assertEqual(entry["category"], "health")
        self.assertEqual(entry["component_id"], "account_manager")

    async def test_same_level_second_pass_opens_no_second_incident(self) -> None:
        evaluator, incidents, _ = self._evaluator()
        failing = FakeAccounts([{"name": "beta", "status": "failed", "last_error": "boom"}])
        evaluator.bind("account_manager", failing)
        await evaluator.evaluate()
        await evaluator.evaluate()
        self.assertEqual(len(incidents.entries), 1)

    async def test_recovery_transitions_without_incident(self) -> None:
        evaluator, incidents, _ = self._evaluator()
        evaluator.bind(
            "account_manager",
            FakeAccounts([{"name": "beta", "status": "failed", "last_error": "boom"}]),
        )
        await evaluator.evaluate()
        evaluator.bind("account_manager", FakeAccounts())
        report = await evaluator.evaluate()
        recovery = [t for t in report["transitions"] if t["to"] == "healthy"]
        self.assertEqual(len(recovery), 1)
        self.assertEqual(report["incidents_opened"], 0)
        self.assertEqual(len(incidents.entries), 1)  # unchanged

    async def test_supervisor_death_classifies_high(self) -> None:
        evaluator, incidents, _ = self._evaluator()
        evaluator.bind(
            "account_manager",
            FakeAccounts(
                [{"name": "zeta", "status": "failed", "last_error": "supervisor died: X"}]
            ),
        )
        report = await evaluator.evaluate()
        self.assertEqual(report["components"]["account_manager"]["health"], "failed")
        self.assertEqual(incidents.entries[0]["severity"], IncidentSeverity.HIGH)

    async def test_failed_database_dependency_degrades_dependents_effectively(self) -> None:
        evaluator, _incidents, telemetry = self._evaluator()
        await evaluator.evaluate()  # baseline pass establishes the floor
        telemetry.fail_writes()  # db_failures jumps 0 -> 5
        report = await evaluator.evaluate()
        self.assertEqual(report["components"]["database"]["health"], "degraded")
        self.assertEqual(report["components"]["account_manager"]["effective"], "degraded")

    async def test_adapter_failure_is_isolated_not_a_verdict(self) -> None:
        evaluator, _incidents, _telemetry = self._evaluator()
        accounts = evaluator._sources["account_manager"]
        await evaluator.evaluate()  # healthy verdict established
        accounts.raise_on_call = True
        report = await evaluator.evaluate()
        self.assertIn("account_manager", report["errors"])
        # the component KEEPS its last verdict — no fake degradation
        self.assertEqual(report["components"]["account_manager"]["health"], "healthy")
        self.assertEqual(report["incidents_opened"], 0)

    async def test_unbound_sources_report_errors_not_guesses(self) -> None:
        registry = ComponentRegistry()
        evaluator = HealthEvaluator(
            registry, FakeIncidentRepo(), FakeTelemetry(), clock=lambda: 1000.0
        )
        report = await evaluator.evaluate()
        self.assertEqual(len(report["errors"]), len(MONITORED_COMPONENTS))
        # no verdicts were invented: every component still reads UNKNOWN
        # in the view, with its observation error attached
        self.assertEqual(len(report["components"]), len(MONITORED_COMPONENTS))
        self.assertTrue(all(c["health"] == "unknown" for c in report["components"].values()))
        self.assertEqual(report["components"]["bus"]["observation_error"], report["errors"]["bus"])

    async def test_incident_persistence_failure_does_not_fail_the_pass(self) -> None:
        evaluator, incidents, _ = self._evaluator()
        incidents.fail = True
        evaluator.bind(
            "account_manager",
            FakeAccounts([{"name": "beta", "status": "failed", "last_error": "boom"}]),
        )
        report = await evaluator.evaluate()  # must not raise
        self.assertEqual(report["incidents_opened"], 1)
        self.assertEqual(evaluator.evaluations, 1)

    async def test_the_pass_records_one_telemetry_line(self) -> None:
        evaluator, _incidents, telemetry = self._evaluator()
        await evaluator.evaluate()
        self.assertEqual(len(telemetry.ordinary), 1)
        self.assertEqual(telemetry.ordinary[0]["kind"], "evaluation")


class StalledOperationTests(EvaluatorCase):
    async def test_stalled_queue_opens_one_incident_and_dedupes(self) -> None:
        evaluator, incidents, _ = self._evaluator(task_stall_s=60.0)
        evaluator.bind("scheduler", FakeScheduler({"queued": 3, "oldest_queued_age_s": 120.0}))
        first = await evaluator.evaluate()
        self.assertIn("task_queue:", first["stalled"])
        await evaluator.evaluate()  # same stall: no second incident
        self.assertEqual(len(incidents.entries), 1)
        self.assertEqual(incidents.entries[0]["category"], "stalled")
        self.assertEqual(incidents.entries[0]["component_id"], "scheduler")

    async def test_cleared_stall_writes_recovery_telemetry(self) -> None:
        evaluator, _incidents, telemetry = self._evaluator(task_stall_s=60.0)
        evaluator.bind("scheduler", FakeScheduler({"queued": 3, "oldest_queued_age_s": 120.0}))
        await evaluator.evaluate()
        evaluator.bind("scheduler", FakeScheduler({"queued": 0, "oldest_queued_age_s": 0.0}))
        report = await evaluator.evaluate()
        self.assertEqual(report["stalled"], {})
        cleared = [e for e in telemetry.ordinary if e["kind"] == "stall_cleared"]
        self.assertEqual(len(cleared), 1)

    async def test_stalled_signals_and_runs_attach_to_workspace_service(self) -> None:
        evaluator, incidents, _ = self._evaluator(signal_stall_s=300.0, run_stall_s=3600.0)
        evaluator.bind(
            "workspace_service",
            FakeWorkspaceSource(
                pending_ages=[400.0],
                runs=[{"id": "run-1", "created_at": time.time() - 4000.0}],
            ),
        )
        report = await evaluator.evaluate()
        self.assertEqual(report["components"]["workspace_service"]["health"], "degraded")
        stalled = {e["title"] for e in incidents.entries if e["category"] == "stalled"}
        self.assertIn("stalled operation: signals", stalled)
        self.assertIn("stalled operation: run", stalled)


class WorkerTests(EvaluatorCase):
    async def test_start_stop_is_bounded_and_idempotent(self) -> None:
        evaluator, _incidents, _telemetry = self._evaluator()
        task = await evaluator.start()
        self.assertTrue(evaluator.running)
        self.assertEqual(task.get_name(), "overseer-evaluator")
        await evaluator.stop()
        self.assertFalse(evaluator.running)
        self.assertTrue(task.done())
        await evaluator.stop()  # idempotent
        again = await evaluator.start()  # restartable
        try:
            self.assertIsNotNone(again)
        finally:
            await evaluator.stop()

    async def test_the_loop_runs_passes_on_its_period(self) -> None:
        evaluator, _incidents, _telemetry = self._evaluator(period=0.05)
        await evaluator.start()
        try:
            for _ in range(100):  # bounded wait, no fixed-sleep assumption
                if evaluator.evaluations >= 2:
                    break
                await asyncio.sleep(0.02)
            self.assertGreaterEqual(evaluator.evaluations, 2)
        finally:
            await evaluator.stop()

    async def test_a_failing_pass_does_not_kill_the_loop(self) -> None:
        evaluator, _incidents, _telemetry = self._evaluator(period=0.05)
        accounts = evaluator._sources["account_manager"]
        await evaluator.start()
        try:
            accounts.raise_on_call = True
            for _ in range(100):
                if evaluator.evaluations >= 2:
                    break
                await asyncio.sleep(0.02)
            self.assertGreaterEqual(evaluator.evaluations, 2)
            self.assertTrue(evaluator.running)
        finally:
            await evaluator.stop()


class ReviewRoundTests(EvaluatorCase):
    """The CodeRabbit round on the overseer wave: a failed incident write
    retries on the next pass (a transition fires ONCE — the retry is the
    only chance it gets), and the periodic security review has a caller."""

    async def test_failed_incident_write_retries_on_the_next_pass(self) -> None:
        evaluator, incidents, _ = self._evaluator()
        evaluator.bind(
            "account_manager",
            FakeAccounts([{"name": "beta", "status": "failed", "last_error": "boom"}]),
        )
        incidents.fail = True
        first = await evaluator.evaluate()
        self.assertEqual(first["incidents_opened"], 1)
        self.assertEqual(first["incidents_deferred"], 1)
        self.assertEqual(incidents.entries, [])  # nothing persisted yet
        incidents.fail = False  # storage recovers
        second = await evaluator.evaluate()  # SAME unhealthy state: no new transition
        self.assertEqual(second["incidents_opened"], 0)
        self.assertEqual(second["incidents_deferred"], 0)
        self.assertEqual(len(incidents.entries), 1)  # the deferred write landed

    async def test_the_pass_runs_the_security_review(self) -> None:
        calls: list[int] = []

        async def review() -> int:
            calls.append(1)
            return 0

        evaluator, _, _ = self._evaluator(security_review=review)
        report = await evaluator.evaluate()
        self.assertEqual(len(calls), 1)
        self.assertEqual(report["security_findings"], 0)

    async def test_a_failing_security_review_is_isolated_not_a_verdict(self) -> None:
        async def boom() -> int:
            raise RuntimeError("identity review wedged")

        evaluator, _, _ = self._evaluator(security_review=boom)
        report = await evaluator.evaluate()  # must not raise
        self.assertIn("security", report["errors"])
        self.assertEqual(evaluator.evaluations, 1)


class ReviewRoundTwoTests(EvaluatorCase):
    """The second CodeRabbit round: a pass COMMITS OR LEAVES NOTHING.
    Unpersisted incidents have one owner (the retry queue) and counter
    baselines advance only with the recording, so a cancelled pass (the
    shutdown's cancel mid-review, a caller cancelling the boot pass)
    costs neither an opened incident nor a window of counters."""

    async def test_a_pass_cancelled_during_the_security_review_keeps_its_incidents(
        self,
    ) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def review() -> int:
            entered.set()
            await release.wait()
            return 0

        evaluator, incidents, _ = self._evaluator(security_review=review)
        evaluator.bind("account_manager", FakeAccounts([{"name": "beta", "status": "failed"}]))
        task = asyncio.create_task(evaluator.evaluate())
        await entered.wait()  # the transition is recorded; its incident is not written yet
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(incidents.entries, [])  # the cancelled pass wrote nothing
        release.set()
        second = await evaluator.evaluate()  # the SAME unhealthy state
        self.assertEqual(second["incidents_opened"], 0)  # no second transition...
        self.assertEqual(
            [e["title"] for e in incidents.entries], ["account_manager is degraded"]
        )  # ...and the first pass's incident still landed

    async def test_a_cancelled_write_keeps_what_the_pass_already_deferred(self) -> None:
        evaluator, incidents, _ = self._evaluator(task_stall_s=60.0)
        evaluator.bind("account_manager", FakeAccounts([{"name": "beta", "status": "failed"}]))
        evaluator.bind("scheduler", FakeScheduler({"queued": 3, "oldest_queued_age_s": 120.0}))
        incidents.script = ["fail", "block"]  # the health write fails; the stall write hangs
        task = asyncio.create_task(evaluator.evaluate())
        await incidents.blocked.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(incidents.entries, [])
        await evaluator.evaluate()  # storage answers again: the deferred writes land first
        self.assertEqual(
            [e["title"] for e in incidents.entries],
            ["account_manager is degraded", "stalled operation: task_queue"],
        )

    async def test_a_cancelled_pass_does_not_advance_the_counter_baselines(self) -> None:
        evaluator, incidents, _ = self._evaluator()
        await evaluator.evaluate()  # the baseline pass
        bus = FakeBus()
        gate = GatedWorkspaceSource()
        evaluator.bind("bus", bus)
        evaluator.bind("workspace_service", gate)
        bus.counters["dropped"] = 1  # a loss in the window only the next pass observes
        second = asyncio.create_task(evaluator.evaluate())
        await gate.signals.entered.wait()  # bus + database assessed; nothing recorded
        second.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await second
        gate.signals.gate.set()
        third = await evaluator.evaluate()
        self.assertEqual(third["components"]["bus"]["health"], "degraded")
        self.assertIn("bus is degraded", [e["title"] for e in incidents.entries])

    async def test_a_full_queue_still_attempts_the_pass_own_incidents(self) -> None:
        """The follow-up round: storage recovers with the retry queue
        full — the pass's OWN incidents still get their write attempt;
        the cap binds the re-queue, never the entry side."""
        evaluator, incidents, _ = self._evaluator()
        evaluator._retry[:] = [
            Incident(severity=IncidentSeverity.LOW, category="health", title=f"deferred {n}")
            for n in range(_RETRY_CAP)
        ]
        evaluator.bind("account_manager", FakeAccounts([{"name": "beta", "status": "failed"}]))
        report = await evaluator.evaluate()
        self.assertEqual(len(incidents.entries), _RETRY_CAP + 1)  # the backlog AND the newcomer
        self.assertIn("account_manager is degraded", [e["title"] for e in incidents.entries])
        self.assertEqual(report["incidents_deferred_dropped"], 0)  # nothing dropped unattempted

    async def test_the_cap_binds_the_requeued_writes(self) -> None:
        evaluator, incidents, _ = self._evaluator()
        evaluator._retry[:] = [
            Incident(severity=IncidentSeverity.LOW, category="health", title=f"deferred {n}")
            for n in range(_RETRY_CAP)
        ]
        evaluator.bind("account_manager", FakeAccounts([{"name": "beta", "status": "failed"}]))
        incidents.fail = True  # the outage continues: every write fails
        report = await evaluator.evaluate()
        # every pending write was ATTEMPTED, the newcomer included...
        self.assertEqual(report["incidents_deferred"], _RETRY_CAP + 1)
        # ...then the bound trims the re-queue: the oldest keep their
        # place, the NEWEST (this pass's) is dropped and counted
        self.assertEqual(report["incidents_deferred_dropped"], 1)
        self.assertEqual(len(evaluator._retry), _RETRY_CAP)
        self.assertEqual(incidents.entries, [])


class FailedObservationTests(EvaluatorCase):
    """The second CodeRabbit round: a FAILED observation is not a verdict
    — neither an empty roster reporting a fake recovery, nor an absent
    queue entry clearing a stall."""

    async def test_an_unavailable_roster_never_reports_a_plugin_recovery(self) -> None:
        evaluator, _incidents, _ = self._evaluator()
        accounts = FakeAccounts([{"name": "alpha", "status": "running"}])
        evaluator.bind("account_manager", accounts)
        evaluator.bind(
            "plugin_manager", FakePlugins({"alpha": [{"name": "greeter", "last_error": "boom"}]})
        )
        first = await evaluator.evaluate()
        self.assertEqual(first["components"]["plugin_manager"]["health"], "degraded")
        accounts.raise_on_call = True  # the roster cannot be observed this pass
        second = await evaluator.evaluate()
        self.assertIn("plugin_manager", second["errors"])
        plugin = second["components"]["plugin_manager"]
        self.assertEqual(plugin["observation_error"], second["errors"]["plugin_manager"])
        self.assertEqual(plugin["health"], "degraded")  # KEEPS its verdict: no fake recovery
        self.assertEqual(second["incidents_opened"], 0)

    async def test_an_empty_roster_on_a_successful_observation_is_healthy(self) -> None:
        evaluator, _incidents, _ = self._evaluator()
        evaluator.bind("account_manager", FakeAccounts())  # observed: no accounts at all
        report = await evaluator.evaluate()
        self.assertNotIn("plugin_manager", report["errors"])
        self.assertEqual(report["components"]["plugin_manager"]["health"], "healthy")

    async def test_a_failed_observation_retains_the_stall_condition(self) -> None:
        evaluator, incidents, telemetry = self._evaluator(task_stall_s=60.0)
        evaluator.bind("scheduler", FakeScheduler({"queued": 3, "oldest_queued_age_s": 120.0}))
        await evaluator.evaluate()  # the stall opens ONE incident
        scheduler = evaluator._sources["scheduler"]
        scheduler.raise_on_call = True  # the adapter fails this pass
        failed = await evaluator.evaluate()
        self.assertIn("scheduler", failed["errors"])
        self.assertIn("task_queue:", failed["stalled"])  # retained: not observed, not recovered
        self.assertEqual([e for e in telemetry.ordinary if e["kind"] == "stall_cleared"], [])
        scheduler.raise_on_call = False
        await evaluator.evaluate()  # observed again, still stalled
        self.assertEqual(len(incidents.entries), 1)  # no clear/re-open flap, no second incident


class ShutdownDrainTests(EvaluatorCase):
    """The reviewer's shutdown case: the retry queue only helps if
    another evaluation runs — at shutdown none does, and the database
    closes after the worker stops. stop() makes one final bounded
    attempt to persist the deferred incidents, and reports whatever it
    cannot write."""

    async def test_stop_drains_incidents_deferred_by_a_cancelled_pass(self) -> None:
        evaluator, incidents, _ = self._evaluator()
        evaluator.bind("account_manager", FakeAccounts([{"name": "beta", "status": "failed"}]))
        incidents.script = ["block"]  # the write hangs; the pass is cancelled under it
        task = asyncio.create_task(evaluator.evaluate())
        await incidents.blocked.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(incidents.entries, [])  # queued, not written
        await evaluator.stop()  # no worker was started; stop() is the drain's only chance
        self.assertEqual([e["title"] for e in incidents.entries], ["account_manager is degraded"])

    async def test_cap_overflow_is_recorded_when_it_happens(self) -> None:
        """The reviewer's durability gap: a pass cancelled under its
        write with a full queue increments _retry_dropped, but the
        cancellation jumps the pass report and the shutdown loss report
        counts only what the queue still holds — the dropped incident
        could vanish without any durable record. The overflow is now
        recorded AT DEFER TIME."""
        evaluator, incidents, telemetry = self._evaluator()
        evaluator._retry[:] = [
            Incident(severity=IncidentSeverity.LOW, category="health", title=f"deferred {n}")
            for n in range(_RETRY_CAP)
        ]  # a full backlog: everything re-queued from earlier failures
        evaluator.bind("account_manager", FakeAccounts([{"name": "beta", "status": "failed"}]))
        incidents.script = ["block"]  # the new incident's write hangs
        task = asyncio.create_task(evaluator.evaluate())
        await incidents.blocked.wait()
        task.cancel()  # the pass is cancelled under its write
        with self.assertRaises(asyncio.CancelledError):
            await task
        dropped = [e for e in telemetry.ordinary if e["kind"] == "incident_retry_dropped"]
        self.assertEqual(len(dropped), 1)  # recorded at the moment of the drop
        self.assertEqual(dropped[0]["payload"]["dropped"], 1)
        self.assertIn("account_manager is degraded", dropped[0]["payload"]["titles"])
        self.assertIn("overflow", dropped[0]["payload"]["why"])

    async def test_stop_reports_deferred_incidents_the_store_will_not_take(self) -> None:
        evaluator, incidents, telemetry = self._evaluator()
        evaluator.bind("account_manager", FakeAccounts([{"name": "beta", "status": "failed"}]))
        incidents.fail = True  # the outage outlives the framework
        report = await evaluator.evaluate()
        self.assertEqual(report["incidents_deferred"], 1)
        await evaluator.stop()
        self.assertEqual(incidents.entries, [])  # nothing persisted
        dropped = [e for e in telemetry.ordinary if e["kind"] == "incident_retry_dropped"]
        self.assertEqual(len(dropped), 1)  # counted and reported, never silent
        self.assertEqual(dropped[0]["payload"]["dropped"], 1)
        self.assertIn("account_manager is degraded", dropped[0]["payload"]["titles"])

    async def test_a_cancelled_drain_requeues_instead_of_losing(self) -> None:
        evaluator, incidents, _ = self._evaluator()
        evaluator.bind("account_manager", FakeAccounts([{"name": "beta", "status": "failed"}]))
        incidents.script = ["block", "block"]  # the pass's write and the drain's both hang
        task = asyncio.create_task(evaluator.evaluate())
        await incidents.blocked.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        incidents.blocked.clear()  # wait for the DRAIN's write, not the pass's
        stop_task = asyncio.create_task(evaluator.stop())
        try:
            await asyncio.wait_for(incidents.blocked.wait(), timeout=2.0)
        except TimeoutError:
            self.fail("the shutdown drain never reached its write")
        stop_task.cancel()  # the CALLER's own shutdown is cancelled
        with self.assertRaises(asyncio.CancelledError):
            await stop_task
        self.assertEqual(incidents.entries, [])
        self.assertEqual(len(evaluator._retry), 1)  # requeued: the framework lives on
        await evaluator.evaluate()  # the next pass retries the write
        self.assertEqual([e["title"] for e in incidents.entries], ["account_manager is degraded"])

    async def test_abandon_reports_and_clears_the_queue(self) -> None:
        """The drain's cancellation path re-queues on the assumption the
        framework lives on; abandon_deferred is what the caller invokes
        when it knows teardown continues anyway — every queued incident
        reported as lost in ONE record, the queue cleared."""
        evaluator, incidents, telemetry = self._evaluator()
        evaluator._retry[:] = [
            Incident(severity=IncidentSeverity.LOW, category="health", title=f"deferred {n}")
            for n in range(3)
        ]
        evaluator.abandon_deferred("teardown continued after a cancelled drain")
        dropped = [e for e in telemetry.ordinary if e["kind"] == "incident_retry_dropped"]
        self.assertEqual(len(dropped), 1)
        self.assertEqual(dropped[0]["payload"]["dropped"], 3)  # all three, one report
        self.assertEqual(len(dropped[0]["payload"]["titles"]), 3)
        self.assertEqual(evaluator._retry, [])  # cleared: never silently re-dropped
        self.assertEqual(evaluator._retry_dropped, 3)
        self.assertEqual(incidents.entries, [])  # nothing was written


class TaskRuntimeBindingTests(EvaluatorCase):
    """The eighth component: binding, the pass, failure injection."""

    async def test_the_boot_pass_assesses_task_runtime_healthy(self) -> None:
        evaluator, incidents, _ = self._evaluator()
        report = await evaluator.evaluate()
        self.assertEqual(report["errors"], {})
        self.assertEqual(report["components"]["task_runtime"]["health"], "healthy")
        self.assertEqual(report["incidents_opened"], 0)
        self.assertEqual(incidents.entries, [])

    async def test_failure_injection_a_stalled_writer_fails_and_incidents(self) -> None:
        evaluator, incidents, _ = self._evaluator()
        evaluator.bind(
            "task_runtime",
            FakeTaskRuntimeSource(_runtime_snapshot(persistence_healthy=False)),
        )
        report = await evaluator.evaluate()
        self.assertEqual(report["components"]["task_runtime"]["health"], "failed")
        self.assertEqual(report["incidents_opened"], 1)
        entry = incidents.entries[0]
        self.assertEqual(entry["severity"], IncidentSeverity.HIGH)
        self.assertEqual(entry["component_id"], "task_runtime")
        self.assertIn("fail-closed", entry["detail"])

    async def test_failure_injection_blocked_schedules_degrade_and_incident(self) -> None:
        evaluator, incidents, _ = self._evaluator()
        evaluator.bind(
            "task_runtime",
            FakeTaskRuntimeSource(_runtime_snapshot(blocked_schedule_count=2)),
        )
        report = await evaluator.evaluate()
        self.assertEqual(report["components"]["task_runtime"]["health"], "degraded")
        self.assertEqual(report["incidents_opened"], 1)
        self.assertEqual(incidents.entries[0]["severity"], IncidentSeverity.MEDIUM)
        self.assertIn("blocked", incidents.entries[0]["detail"])

    async def test_the_intentional_stop_reports_unavailable_without_a_fault_verdict(self) -> None:
        evaluator, incidents, _ = self._evaluator()
        evaluator.bind("task_runtime", FakeTaskRuntimeSource(_runtime_snapshot(state="stopped")))
        report = await evaluator.evaluate()
        self.assertEqual(report["components"]["task_runtime"]["health"], "unavailable")
        self.assertIn("intentional", report["components"]["task_runtime"]["reason"])
        # UNAVAILABLE is medium-severity in the classification map, so
        # the transition opens the incident the map prescribes
        self.assertEqual(report["incidents_opened"], 1)
        self.assertEqual(incidents.entries[0]["severity"], IncidentSeverity.MEDIUM)


if __name__ == "__main__":
    unittest.main()
