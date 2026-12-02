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
from types import SimpleNamespace
from typing import Any

from libzentsuite.core.overseer.evaluator import MONITORED_COMPONENTS, HealthEvaluator
from libzentsuite.core.overseer.incidents import IncidentSeverity
from libzentsuite.core.overseer.registry import ComponentRegistry
from libzentsuite.core.overseer.states import HealthState


class FakeIncidentRepo:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []
        self.fail = False

    async def add(self, entry: dict[str, Any]) -> int:
        if self.fail:
            raise RuntimeError("incident store down")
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

    def stats(self) -> dict[str, Any]:
        return dict(self._stats)


class FakePlugins:
    def states(self, account: str) -> list[dict[str, Any]]:
        return []

    def dispatch_stats(self, account: str) -> dict[str, int]:
        return {"dropped": 0, "in_flight": 0, "running": 0}


class FakeLimiter:
    def warnings(self) -> list[dict[str, Any]]:
        return []


class FakeBus:
    def stats(self) -> dict[str, int]:
        return {"queued": 0, "dropped": 0, "control_dropped": 0, "unattributed_cancels": 0}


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


class EvaluatorCase(unittest.IsolatedAsyncioTestCase):
    def _evaluator(
        self, **kwargs: Any
    ) -> tuple[HealthEvaluator, FakeIncidentRepo, FakeTelemetry]:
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
        self.assertEqual(len(report["transitions"]), 7)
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
        self.assertEqual(len(report["errors"]), 7)
        # no verdicts were invented: every component still reads UNKNOWN
        # in the view, with its observation error attached
        self.assertEqual(len(report["components"]), 7)
        self.assertTrue(
            all(c["health"] == "unknown" for c in report["components"].values())
        )
        self.assertEqual(
            report["components"]["bus"]["observation_error"], report["errors"]["bus"]
        )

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
        evaluator.bind(
            "scheduler", FakeScheduler({"queued": 3, "oldest_queued_age_s": 120.0})
        )
        first = await evaluator.evaluate()
        self.assertIn("task_queue:", first["stalled"])
        await evaluator.evaluate()  # same stall: no second incident
        self.assertEqual(len(incidents.entries), 1)
        self.assertEqual(incidents.entries[0]["category"], "stalled")
        self.assertEqual(incidents.entries[0]["component_id"], "scheduler")

    async def test_cleared_stall_writes_recovery_telemetry(self) -> None:
        evaluator, _incidents, telemetry = self._evaluator(task_stall_s=60.0)
        evaluator.bind(
            "scheduler", FakeScheduler({"queued": 3, "oldest_queued_age_s": 120.0})
        )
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


if __name__ == "__main__":
    unittest.main()
