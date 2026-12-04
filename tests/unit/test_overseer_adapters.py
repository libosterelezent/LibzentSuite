"""Overseer adapter tests (phase 3): fake managers with known stats
must yield the documented Assessments — the observation layer's whole
contract. Read-only behavior is pinned by construction: the fakes
record every call, and nothing in the tested path mutates them.
"""

from __future__ import annotations

import time
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from libzentsuite.core.overseer.adapters import (
    SUPERVISOR_DEATH_MARKER,
    assess_accounts,
    assess_bus,
    assess_database,
    assess_limiter,
    assess_plugins,
    assess_scheduler,
    assess_task_runtime,
    assess_workspace_signals,
    stalled_runs,
)
from libzentsuite.core.overseer.states import HealthState
from libzentsuite.core.task_runtime.health import TaskRunnerHealth


class FakeAccounts:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.calls = 0

    async def accounts(self) -> list[dict[str, Any]]:
        self.calls += 1
        return [dict(r) for r in self._rows]


class FakeScheduler:
    def __init__(self, **stats: Any) -> None:
        self._stats = dict(stats)

    def stats(self) -> dict[str, Any]:
        return dict(self._stats)


class FakePlugins:
    def __init__(self, states: dict[str, list[dict[str, Any]]], dropped: dict[str, int]) -> None:
        self._states = states
        self._dropped = dropped

    def states(self, account: str) -> list[dict[str, Any]]:
        return [dict(s) for s in self._states.get(account, [])]

    def dispatch_stats(self, account: str) -> dict[str, int]:
        return {"in_flight": 0, "running": 0, "dropped": self._dropped.get(account, 0)}


class FakeLimiter:
    def __init__(self, warnings: list[dict[str, Any]]) -> None:
        self._warnings = warnings

    def warnings(self) -> list[dict[str, Any]]:
        return list(self._warnings)


class FakeBus:
    def __init__(self, **stats: int) -> None:
        self._stats = dict(stats)

    def stats(self) -> dict[str, int]:
        return dict(self._stats)


class FakeSignals:
    def __init__(self, ages: list[float]) -> None:
        self._rows = [SimpleNamespace(created_at=time.time() - age) for age in ages]

    async def pending(self, limit: int) -> list[Any]:
        return self._rows[:limit]


class FakeWorkspaceRepo:
    def __init__(self, runs: list[dict[str, Any]]) -> None:
        self._runs = runs

    async def chain_runs(
        self, workspace: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        assert status == "running"
        return [dict(r) for r in self._runs]


def _account(name: str, status: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "status": status, "user_id": None, "last_error": "", **extra}


class AssessAccountsTests(unittest.IsolatedAsyncioTestCase):
    async def test_healthy_fleet_is_healthy_with_counts(self) -> None:
        manager = FakeAccounts([_account("alpha", "running"), _account("beta", "stopped")])
        assessment = await assess_accounts(manager)
        self.assertEqual(assessment.health, HealthState.HEALTHY)
        self.assertEqual(assessment.details["accounts_total"], 2)
        self.assertEqual(assessment.details["failed"], [])
        self.assertEqual(manager.calls, 1)
        # the reason counts RUNNING accounts over the roster (the real-time
        # audit: a never-started fleet read "2 accounts up", which is false)
        self.assertEqual(assessment.reason, "1 of 2 accounts running")

    async def test_a_never_started_fleet_reads_running_over_total(self) -> None:
        manager = FakeAccounts([_account("alpha", "created"), _account("beta", "created")])
        assessment = await assess_accounts(manager)
        self.assertEqual(assessment.health, HealthState.HEALTHY)
        self.assertEqual(assessment.reason, "0 of 2 accounts running")

    async def test_failed_account_degrades_and_names_it(self) -> None:
        manager = FakeAccounts(
            [_account("alpha", "running"), _account("beta", "failed", last_error="boom")]
        )
        assessment = await assess_accounts(manager)
        self.assertEqual(assessment.health, HealthState.DEGRADED)
        self.assertEqual(assessment.details["failed"], ["beta"])
        self.assertIn("beta", assessment.reason)

    async def test_invalid_credential_is_degraded_for_health(self) -> None:
        """Auth classification is the security monitor's domain; the
        health adapter only sees 'not working'."""
        manager = FakeAccounts([_account("alpha", "invalid_credential")])
        assessment = await assess_accounts(manager)
        self.assertEqual(assessment.health, HealthState.DEGRADED)

    async def test_supervisor_death_fails_the_manager(self) -> None:
        manager = FakeAccounts(
            [_account("alpha", "failed", last_error=f"{SUPERVISOR_DEATH_MARKER}: boom")]
        )
        assessment = await assess_accounts(manager)
        self.assertEqual(assessment.health, HealthState.FAILED)
        self.assertEqual(assessment.details["supervisor_dead"], ["alpha"])


class AssessSchedulerTests(unittest.TestCase):
    def test_normal_pressure_is_healthy(self) -> None:
        assessment = assess_scheduler(
            FakeScheduler(pressure="NORMAL", queued=2, oldest_queued_age_s=1.0)
        )
        self.assertEqual(assessment.health, HealthState.HEALTHY)
        self.assertEqual(assessment.details["pressure"], "NORMAL")

    def test_critical_pressure_degrades(self) -> None:
        assessment = assess_scheduler(
            FakeScheduler(pressure="CRITICAL", queued=64, oldest_queued_age_s=21.0)
        )
        self.assertEqual(assessment.health, HealthState.DEGRADED)
        self.assertIn("CRITICAL", assessment.reason)


class AssessPluginsTests(unittest.IsolatedAsyncioTestCase):
    async def test_clean_plugins_are_healthy(self) -> None:
        manager = FakePlugins(
            {"alpha": [{"name": "probe", "last_error": None}]}, dropped={"alpha": 0}
        )
        assessment = await assess_plugins(manager, ["alpha"])
        self.assertEqual(assessment.health, HealthState.HEALTHY)
        self.assertEqual(assessment.details["dispatch_dropped"], {})

    async def test_errored_plugin_degrades(self) -> None:
        manager = FakePlugins(
            {"alpha": [{"name": "probe", "last_error": "handler blew up"}]}, dropped={}
        )
        assessment = await assess_plugins(manager, ["alpha"])
        self.assertEqual(assessment.health, HealthState.DEGRADED)
        self.assertEqual(assessment.details["error_plugins"], ["alpha/probe"])

    async def test_dispatch_drops_ride_in_details_not_the_verdict(self) -> None:
        """Drop counters are cumulative: the verdict is level-based
        (current errors), the counts are the evaluator's delta input."""
        manager = FakePlugins(
            {"alpha": [{"name": "probe", "last_error": None}]}, dropped={"alpha": 7}
        )
        assessment = await assess_plugins(manager, ["alpha"])
        self.assertEqual(assessment.health, HealthState.HEALTHY)
        self.assertEqual(assessment.details["dispatch_dropped"], {"alpha": 7})


class AssessLimiterTests(unittest.TestCase):
    def test_clean_configuration_is_healthy(self) -> None:
        assessment = assess_limiter(
            FakeLimiter([{"level": "warn", "code": "zero_jitter", "message": "m"}])
        )
        self.assertEqual(assessment.health, HealthState.HEALTHY)

    def test_dangerous_configuration_degrades(self) -> None:
        assessment = assess_limiter(
            FakeLimiter([{"level": "danger", "code": "below_floor", "message": "m"}])
        )
        self.assertEqual(assessment.health, HealthState.DEGRADED)
        self.assertEqual(assessment.details["danger_count"], 1)


class AssessBusTests(unittest.TestCase):
    def test_first_pass_establishes_the_baseline(self) -> None:
        assessment = assess_bus(FakeBus(dropped=50, control_dropped=1), None)
        self.assertEqual(assessment.health, HealthState.HEALTHY)
        self.assertEqual(assessment.reason, "baseline pass")

    def test_ordinary_drops_degrade(self) -> None:
        bus = FakeBus(dropped=60, control_dropped=1)
        assessment = assess_bus(bus, {"dropped": 50, "control_dropped": 1})
        self.assertEqual(assessment.health, HealthState.DEGRADED)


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


def _assess_runtime(snapshot: TaskRunnerHealth, **overrides: Any) -> Any:
    """assess_task_runtime over a fixed clock and tight thresholds."""
    params: dict[str, Any] = {
        "clock": lambda: 10_000.0,
        "queue_depth_threshold": 5,
        "persistence_warn_depth": 8,
        "rejection_threshold": 3,
        "dispatch_stall_s": 60.0,
    }
    params.update(overrides)
    return assess_task_runtime(lambda: snapshot, **params)


class AssessTaskRuntimeTests(unittest.TestCase):
    """The section-14 ladder over constructed snapshots — the runtime
    reports facts; this is the verdict derivation."""

    def test_clean_running_is_healthy(self) -> None:
        assessment = _assess_runtime(_runtime_snapshot(running_count=2, scheduled_count=1))
        self.assertEqual(assessment.health, HealthState.HEALTHY)
        self.assertIn("2 running", assessment.reason)

    def test_the_intentional_states_are_unavailable_never_faults(self) -> None:
        for state in ("stopping", "stopped"):
            with self.subTest(state=state):
                assessment = _assess_runtime(_runtime_snapshot(state=state))
                self.assertEqual(assessment.health, HealthState.UNAVAILABLE)
                self.assertIn("intentional", assessment.reason)

    def test_starting_is_unavailable(self) -> None:
        assessment = _assess_runtime(_runtime_snapshot(state="starting"))
        self.assertEqual(assessment.health, HealthState.UNAVAILABLE)
        self.assertIn("starting", assessment.reason)

    def test_a_stalled_persistence_writer_fails(self) -> None:
        assessment = _assess_runtime(_runtime_snapshot(persistence_healthy=False))
        self.assertEqual(assessment.health, HealthState.FAILED)
        self.assertIn("fail-closed", assessment.reason)

    def test_accepting_work_without_dispatching_fails(self) -> None:
        # queued work sits past the stall bound and dispatch never ran
        assessment = _assess_runtime(_runtime_snapshot(queue_depth=3, oldest_queued_age_s=120.0))
        self.assertEqual(assessment.health, HealthState.FAILED)
        self.assertIn("without dispatching", assessment.reason)

    def test_a_stale_dispatch_with_old_queued_work_fails(self) -> None:
        assessment = _assess_runtime(
            _runtime_snapshot(
                queue_depth=3,
                oldest_queued_age_s=120.0,
                last_dispatch_at=datetime.fromtimestamp(9_000.0, tz=UTC),
            )
        )
        self.assertEqual(assessment.health, HealthState.FAILED)

    def test_backpressure_is_not_a_dead_worker(self) -> None:
        # a deep old queue with dispatch RECENT: pressure, not a stall
        assessment = _assess_runtime(
            _runtime_snapshot(
                queue_depth=9,
                oldest_queued_age_s=120.0,
                last_dispatch_at=datetime.fromtimestamp(9_990.0, tz=UTC),
            )
        )
        self.assertEqual(assessment.health, HealthState.DEGRADED)
        self.assertIn("queue depth", assessment.reason)

    def test_a_fresh_queue_is_not_a_dead_worker(self) -> None:
        # dispatch never ran, but nothing has waited long either
        assessment = _assess_runtime(_runtime_snapshot(queue_depth=2, oldest_queued_age_s=1.0))
        self.assertEqual(assessment.health, HealthState.HEALTHY)

    def test_queue_pressure_degrades(self) -> None:
        assessment = _assess_runtime(_runtime_snapshot(queue_depth=6))
        self.assertEqual(assessment.health, HealthState.DEGRADED)
        self.assertIn("queue depth 6", assessment.reason)

    def test_persistence_approaching_its_bound_degrades(self) -> None:
        assessment = _assess_runtime(_runtime_snapshot(persistence_queue_depth=8))
        self.assertEqual(assessment.health, HealthState.DEGRADED)
        self.assertIn("approaching", assessment.reason)

    def test_repeated_admission_refusals_degrade(self) -> None:
        assessment = _assess_runtime(_runtime_snapshot(consecutive_dispatch_rejections=3))
        self.assertEqual(assessment.health, HealthState.DEGRADED)
        self.assertIn("refusals", assessment.reason)

    def test_blocked_schedules_degrade(self) -> None:
        assessment = _assess_runtime(_runtime_snapshot(blocked_schedule_count=2))
        self.assertEqual(assessment.health, HealthState.DEGRADED)
        self.assertIn("blocked", assessment.reason)

    def test_critical_beats_degraded(self) -> None:
        assessment = _assess_runtime(
            _runtime_snapshot(persistence_healthy=False, blocked_schedule_count=4)
        )
        self.assertEqual(assessment.health, HealthState.FAILED)

    def test_the_details_carry_the_snapshot(self) -> None:
        assessment = _assess_runtime(_runtime_snapshot(queue_depth=2))
        self.assertEqual(assessment.details["queue_depth"], 2)
        self.assertEqual(assessment.details["state"], "running")
        self.assertIsNotNone(assessment.details["observed_at"])

    def test_control_plane_drops_fail(self) -> None:
        bus = FakeBus(dropped=50, control_dropped=3)
        assessment = assess_bus(bus, {"dropped": 50, "control_dropped": 1})
        self.assertEqual(assessment.health, HealthState.FAILED)
        self.assertIn("control-plane", assessment.reason)

    def test_no_deltas_is_healthy(self) -> None:
        bus = FakeBus(dropped=50, control_dropped=1)
        assessment = assess_bus(bus, {"dropped": 50, "control_dropped": 1})
        self.assertEqual(assessment.health, HealthState.HEALTHY)


class AssessDatabaseTests(unittest.TestCase):
    def test_first_pass_establishes_the_baseline(self) -> None:
        assessment = assess_database({"ordinary_db_failures": 9, "critical_lost": 1}, None)
        self.assertEqual(assessment.health, HealthState.HEALTHY)

    def test_write_failures_degrade(self) -> None:
        stats = {"ordinary_db_failures": 3, "critical_lost": 0, "db_errors": 0}
        assessment = assess_database(stats, {"ordinary_db_failures": 1})
        self.assertEqual(assessment.health, HealthState.DEGRADED)

    def test_boundary_errors_degrade_when_instrumented(self) -> None:
        stats = {"ordinary_db_failures": 0, "critical_lost": 0, "db_errors": 4}
        assessment = assess_database(stats, {"db_errors": 0})
        self.assertEqual(assessment.health, HealthState.DEGRADED)


class AssessWorkspaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_healthy_outbox(self) -> None:
        assessment = await assess_workspace_signals(
            FakeSignals([1.0, 2.0]), pending_threshold=10, oldest_after_s=300.0
        )
        self.assertEqual(assessment.health, HealthState.HEALTHY)
        self.assertEqual(assessment.details["pending"], 2)

    async def test_old_pending_signal_degrades(self) -> None:
        assessment = await assess_workspace_signals(
            FakeSignals([400.0]), pending_threshold=10, oldest_after_s=300.0
        )
        self.assertEqual(assessment.health, HealthState.DEGRADED)
        self.assertGreater(assessment.details["oldest_pending_age_s"], 300.0)

    async def test_pending_count_beyond_threshold_degrades(self) -> None:
        assessment = await assess_workspace_signals(
            FakeSignals([1.0] * 11), pending_threshold=10, oldest_after_s=300.0
        )
        self.assertEqual(assessment.health, HealthState.DEGRADED)

    async def test_stalled_runs_are_returned_by_age(self) -> None:
        old_run = {"id": "run-old", "created_at": time.time() - 4000.0}
        fresh_run = {"id": "run-new", "created_at": time.time() - 5.0}
        runs = await stalled_runs(FakeWorkspaceRepo([old_run, fresh_run]), stall_after_s=3600.0)
        self.assertEqual([r["id"] for r in runs], ["run-old"])


if __name__ == "__main__":
    unittest.main()
