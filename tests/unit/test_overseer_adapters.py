"""Overseer adapter tests (phase 3): fake managers with known stats
must yield the documented Assessments — the observation layer's whole
contract. Read-only behavior is pinned by construction: the fakes
record every call, and nothing in the tested path mutates them.
"""

from __future__ import annotations

import time
import unittest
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
    assess_workspace_signals,
    stalled_runs,
)
from libzentsuite.core.overseer.states import HealthState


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
        assessment = assess_scheduler(FakeScheduler(pressure="NORMAL", queued=2, oldest_queued_age_s=1.0))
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
        manager = FakePlugins({"alpha": [{"name": "probe", "last_error": None}]}, dropped={"alpha": 7})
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
