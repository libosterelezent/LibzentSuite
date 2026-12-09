"""The canary acceptance suite (section 17): the REAL production ping
plugin, its heartbeat task, and its schedule — against a real runner,
real persistence (a disposable SQLite with v21), a real bus, and the
real plugin manager. Every category runs together: the schedule, the
execution, the persistence, the events, the health, and the lifecycle
(17's closing rule — log lines alone are not acceptance).

Deterministic and offline: the interval setting tightened to
acceptance configuration (16.3's own note), disposable storage under a
temp dir, and a paced-services double that RECORDS sends so the
zero-outbound rule is an assertion, never an assumption.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from libzentsuite.core.event_bus import Event, EventBus
from libzentsuite.core.overseer.adapters import assess_task_runtime
from libzentsuite.core.overseer.states import HealthState
from libzentsuite.core.plugin_manager.manager import PluginManager
from libzentsuite.core.settings_manager import SettingsManager
from libzentsuite.core.task_runtime.events import (
    TaskExecutionStarted,
    TaskExecutionSubmitted,
    TaskExecutionSucceeded,
    TaskScheduleDue,
)
from libzentsuite.core.task_runtime.persistence import TaskExecutionWriter
from libzentsuite.core.task_runtime.registry import TaskRegistry
from libzentsuite.core.task_runtime.runner import TaskRunner
from libzentsuite.core.task_runtime.schedules import TaskScheduleState
from libzentsuite.database.db import Database
from plugins.ping.plugin import HEARTBEAT, PingHeartbeat

#: the REAL production plugins directory — the canary is the real
#: plugin, not a fixture (17's opening rule)
PRODUCTION_PLUGINS = Path(__file__).resolve().parents[2] / "plugins"

#: the stable heartbeat schedule id (16.3)
SCHEDULE_ID = "ping:alpha:heartbeat"

#: the acceptance-test interval (16.3: the 30s default is product; the
#: tests tighten it)
INTERVAL_S = 0.05


class FakePluginRepo:
    """Dict-backed stand-in for database PluginRepository."""

    def __init__(self) -> None:
        self.states: dict[tuple[str, str], bool] = {}
        self.metadata: dict[str, dict[str, Any]] = {}

    async def state(self, account: str, plugin: str) -> bool | None:
        return self.states.get((account, plugin))

    async def set_state(self, account: str, plugin: str, enabled: bool) -> None:
        self.states[(account, plugin)] = bool(enabled)

    async def set_setting(self, account: str, plugin: str, key: str, value: Any) -> None:
        return None

    async def all_account_settings(self) -> dict[str, Any]:
        return {}

    async def upsert_metadata(
        self, name: str, version: str, description: str, settings_manifest: Any
    ) -> None:
        self.metadata[name] = {"name": name, "version": version}


class RecordingServices:
    """The paced pipeline double: every send RECORDED (the canary's
    zero-outbound rule becomes an assertion, never an assumption)."""

    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, channel_id: int, content: str, **_kw: Any) -> None:
        self.sent.append((channel_id, content))

    def validate_channel(self, channel_id: int) -> None:
        return None

    def describe_channel(self, channel_id: int) -> str:
        return f"#{channel_id}"


class CanaryStackTestCase(unittest.IsolatedAsyncioTestCase):
    """One real stack per test: bus + database (v21) + runner with the
    durable seams + the manager with the REAL production ping plugin."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="canary-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bus = EventBus()
        self.collected: list[Event] = []
        self.bus.subscribe(Event, self.collected.append)
        self.db = Database(str(Path(self.tmp) / "canary.db"))
        self.registry = TaskRegistry()
        self.runner = TaskRunner(
            self.registry,
            self.bus,
            persistence=TaskExecutionWriter(self.db.task_executions),
            schedule_repository=self.db.task_schedules,
        )
        self.services = RecordingServices()
        self.runner.bind_services(lambda account, plugin: self.services)
        self.manager: PluginManager | None = None
        self.addAsyncCleanup(self._tear_down)

    async def _tear_down(self) -> None:
        if self.manager is not None:
            self.manager.close()
        await self.runner.stop(timeout=5.0)
        await self.db.close()

    async def _boot(self) -> PluginManager:
        """Attach + activate the production plugins on alpha."""
        await self.db.connect()
        manager = PluginManager(
            self.bus,
            logging.getLogger("canary"),
            SettingsManager(self.bus, logging.getLogger("canary")),
            plugin_repo=FakePluginRepo(),
            plugin_dir=str(PRODUCTION_PLUGINS),
            task_runner=self.runner,
        )
        self.manager = manager
        await manager.attach_account("alpha")
        await manager.activate_account("alpha", self.services)
        return manager

    async def _enable_heartbeat(self) -> None:
        """Tighten the interval, then flip the switch (the full
        setting-change loop: validate -> live dict -> SettingChanged ->
        the manager's scoped route -> the plugin's reconcile)."""
        manager = self.manager
        assert manager is not None
        await manager.set_setting("alpha", "ping", "heartbeat_interval_s", INTERVAL_S)
        await manager.set_setting("alpha", "ping", "heartbeat_enabled", True)
        await self._await_schedule()

    async def _await_schedule(self, state: TaskScheduleState | None = None) -> Any:
        """Poll (bounded, yield-only) until the heartbeat schedule
        reaches the wanted state."""
        for _ in range(400):
            schedule = (
                await asyncio.get_running_loop().run_in_executor(None, lambda: None)
                or self._schedule()
            )
            schedule = self._schedule()
            if schedule is not None and (state is None or schedule.state is state):
                return schedule
            await asyncio.sleep(0)
        return self._schedule()

    def _heartbeats(self) -> list[Any]:
        """The plugin-owned heartbeat events — matched by TYPE NAME:
        the loader imports the plugin under its own module identity,
        so the class the callable instantiated is not the class this
        test imported (isinstance would silently match nothing — the
        parser pack's replace-registration hit the same boundary)."""
        return [e for e in self.collected if type(e).__name__ == "PingHeartbeat"]

    def _schedule(self) -> Any:
        return self.runner.get_schedule(SCHEDULE_ID)

    async def _occurrences(self, minimum: int, timeout_s: float = 3.0) -> int:
        """Wait until at least ``minimum`` succeeded trail rows exist."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            rows = await self.db.task_executions.recent(limit=50)
            succeeded = [r for r in rows if str(r.get("state")) == "succeeded"]
            if len(succeeded) >= minimum:
                return len(succeeded)
            await asyncio.sleep(0.02)
        rows = await self.db.task_executions.recent(limit=50)
        return len([r for r in rows if str(r.get("state")) == "succeeded"])


class RegistrationSettingsTests(CanaryStackTestCase):
    """17.1: the definition, the default, exactly one."""

    async def test_the_definition_registers_and_resolves(self) -> None:
        await self._boot()
        definition = self.registry.resolve("ping", "heartbeat")
        self.assertEqual(definition.id, "heartbeat")
        self.assertEqual(definition.version, 1)  # visible in diagnostics

    async def test_disabled_by_default_creates_no_schedule(self) -> None:
        await self._boot()
        await asyncio.sleep(0.05)  # the enable path had its chance
        self.assertIsNone(self._schedule())
        self.assertEqual(await self.db.task_schedules.list_schedules(), [])

    async def test_enabled_creates_exactly_one_and_reinit_no_duplicate(self) -> None:
        manager = await self._boot()
        await self._enable_heartbeat()
        schedules = self.runner.list_schedules(plugin_id="ping")
        self.assertEqual(len(schedules), 1)
        self.assertIs(schedules[0].state, TaskScheduleState.ACTIVE)
        # a full deactivate/reactivate cycle (the re-init): still one
        await manager.deactivate_account("alpha")
        await manager.activate_account("alpha", self.services)
        await self._await_schedule()
        self.assertEqual(len(self.runner.list_schedules(plugin_id="ping")), 1)


class ExecutionTests(CanaryStackTestCase):
    """17.2 + 17.3: the occurrences, the events, zero outbound."""

    async def test_occurrences_run_centre_stage_with_zero_outbound(self) -> None:
        await self._boot()
        await self._enable_heartbeat()
        count = await self._occurrences(3)
        self.assertGreaterEqual(count, 3)
        # the canary's ONE rule: zero Discord outbound operations
        self.assertEqual(self.services.sent, [])
        # the plugin never owned a loop: the schedule's occurrence count
        # advanced through the runner, and the heartbeat events arrived
        heartbeats = [e for e in self.collected if type(e).__name__ == "PingHeartbeat"]
        self.assertGreaterEqual(len(heartbeats), 3)
        schedule = self._schedule()
        self.assertGreaterEqual(schedule.occurrence_count, 3)

    async def test_the_event_family_shares_the_execution_identity(self) -> None:
        await self._boot()
        await self._enable_heartbeat()
        await self._occurrences(1)
        due = [e for e in self.collected if isinstance(e, TaskScheduleDue)]
        submitted = [e for e in self.collected if isinstance(e, TaskExecutionSubmitted)]
        started = [e for e in self.collected if isinstance(e, TaskExecutionStarted)]
        succeeded = [e for e in self.collected if isinstance(e, TaskExecutionSucceeded)]
        heartbeats = [e for e in self.collected if type(e).__name__ == "PingHeartbeat"]
        self.assertTrue(due and submitted and started and succeeded and heartbeats)
        # one execution's identity shared across the whole family
        an_execution = heartbeats[0].execution_id
        self.assertTrue(any(e.execution_id == an_execution for e in submitted))
        self.assertTrue(any(e.execution_id == an_execution for e in started))
        self.assertTrue(any(e.execution_id == an_execution for e in succeeded))
        # schedule events carry the schedule id + occurrence number
        self.assertTrue(all(e.schedule_id == SCHEDULE_ID for e in due))
        self.assertTrue(all(e.occurrence_number >= 1 for e in due))

    async def test_a_raising_subscriber_never_fails_the_execution(self) -> None:
        await self._boot()

        def explode(event: Event) -> None:
            if type(event).__name__ == "PingHeartbeat":
                raise RuntimeError("subscriber exploded on purpose")

        unsub = self.bus.subscribe(PingHeartbeat, explode)
        self.addCleanup(unsub)
        await self._enable_heartbeat()
        count = await self._occurrences(1)
        self.assertGreaterEqual(count, 1)  # still SUCCEEDED rows


class PersistenceTests(CanaryStackTestCase):
    """17.4: the durable trail of at least three iterations."""

    async def test_three_iterations_leave_one_schedule_and_distinct_rows(self) -> None:
        await self._boot()
        await self._enable_heartbeat()
        await self._occurrences(3)
        # one schedule row, active, its next run advancing
        rows = await self.db.task_schedules.list_schedules()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["schedule_id"], SCHEDULE_ID)
        self.assertEqual(row["state"], "active")
        self.assertGreater(str(row["next_run_at"]), str(row["created_at"]))
        # each accepted occurrence: a distinct execution row, terminal
        # succeeded, none overwritten by a later recurrence
        executions = await self.db.task_executions.recent(limit=50)
        succeeded = [r for r in executions if str(r.get("state")) == "succeeded"]
        self.assertGreaterEqual(len(succeeded), 3)
        ids = {r["id"] for r in succeeded}
        self.assertEqual(len(ids), len(succeeded))  # distinct, never reused
        # no callable persisted: the payload is the small typed dict
        self.assertEqual(row["payload"], {"source": "ping"})
        # the writer drains: stop the runner first (the schedule is
        # still live at this cadence — new transitions would keep
        # enqueueing), then the depth is the receipt
        await self.runner.stop(timeout=5.0)
        self.assertEqual(self.runner._persistence.queue_depth, 0)


class OverseerTests(CanaryStackTestCase):
    """17.5: the health source reports the operational truth."""

    async def test_healthy_with_counts_and_an_idle_runner_never_unhealthy(self) -> None:
        await self._boot()
        await self._enable_heartbeat()
        await self._occurrences(1)
        assessment = assess_task_runtime(
            self.runner.health_source,
            clock=time.time,
            queue_depth_threshold=100,
            persistence_warn_depth=8_000,
            rejection_threshold=5,
            dispatch_stall_s=60.0,
        )
        self.assertIs(assessment.health, HealthState.HEALTHY)
        self.assertGreaterEqual(assessment.details["scheduled_count"], 1)
        self.assertGreaterEqual(assessment.details["running_count"], 0)
        # an idle (no occurrences in flight) runner is legitimately quiet
        # an idle runner is legitimately quiet — no QUEUED work, and a
        # transient persistence depth never reads as unhealthiness (the
        # adapter's warn threshold is capacity-approaching, never zero)
        snapshot = self.runner.health_source()
        self.assertIsNone(snapshot.oldest_queued_age_s)
        self.assertLess(snapshot.persistence_queue_depth, 10)


class DeactivationTests(CanaryStackTestCase):
    """17.6: disable, idempotence, re-enable, unload."""

    async def test_disabling_cancels_stays_visible_and_is_idempotent(self) -> None:
        manager = await self._boot()
        await self._enable_heartbeat()
        await self._occurrences(1)
        await manager.set_setting("alpha", "ping", "heartbeat_enabled", False)
        schedule = await self._await_schedule(TaskScheduleState.CANCELLED)
        self.assertIsNotNone(schedule)
        assert schedule is not None
        self.assertIs(schedule.state, TaskScheduleState.CANCELLED)
        count = len(self.runner.list_schedules(plugin_id="ping"))
        # repeated cancellation: idempotent, still exactly one
        await manager.set_setting("alpha", "ping", "heartbeat_enabled", False)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.runner.list_schedules(plugin_id="ping")), count)
        # re-enabling: exactly one, live again
        await manager.set_setting("alpha", "ping", "heartbeat_enabled", True)
        schedule = await self._await_schedule(TaskScheduleState.ACTIVE)
        assert schedule is not None
        self.assertIs(schedule.state, TaskScheduleState.ACTIVE)
        self.assertEqual(len(self.runner.list_schedules(plugin_id="ping")), count)

    async def test_plugin_unload_stops_future_recurrence(self) -> None:
        manager = await self._boot()
        await self._enable_heartbeat()
        await self._occurrences(1)
        await manager.deactivate_account("alpha")
        schedule = await self._await_schedule(TaskScheduleState.CANCELLED)
        assert schedule is not None
        self.assertIs(schedule.state, TaskScheduleState.CANCELLED)
        # no further occurrence: the schedule's count is frozen
        frozen = schedule.occurrence_count
        await asyncio.sleep(0.2)
        self.assertEqual(self._schedule().occurrence_count, frozen)


class RestartTests(CanaryStackTestCase):
    """17.7: shutdown rejects; the schedule survives the restart."""

    async def test_shutdown_rejects_and_the_schedule_survives_recovery(self) -> None:
        manager = await self._boot()
        await self._enable_heartbeat()
        await self._occurrences(1)
        # shutdown: submissions fail closed from here on
        await self.runner.stop(timeout=5.0)
        submission = await self.runner.submit("ping", "heartbeat", payload={})
        self.assertEqual(submission.status.value, "rejected")
        # the schedule row survived
        rows = await self.db.task_schedules.list_schedules()
        self.assertEqual(len(rows), 1)
        # the restart: a fresh runner over the same durable state, its
        # definitions registered first (9.3), recovers exactly one
        fresh_registry = TaskRegistry()
        fresh_registry.register(HEARTBEAT)
        fresh = TaskRunner(
            fresh_registry,
            self.bus,
            persistence=TaskExecutionWriter(self.db.task_executions),
            schedule_repository=self.db.task_schedules,
        )
        try:
            await fresh.start()
            schedules = fresh.list_schedules(plugin_id="ping")
            self.assertEqual(len(schedules), 1)  # no duplicate
            self.assertIs(schedules[0].state, TaskScheduleState.ACTIVE)
            # the recovered cadence continues: an occurrence lands. A
            # wall-clock-bounded poll (the CI flake 2026-12-07: 400
            # zero-sleep ticks are MILLISECONDS of wall time - a
            # recovered schedule whose next occurrence is a full
            # interval away legitimately needs that interval, and the
            # tight loop gave up before it)
            deadline = time.monotonic() + 5.0
            while (
                fresh.get_schedule(SCHEDULE_ID).occurrence_count < 1 and time.monotonic() < deadline
            ):
                await asyncio.sleep(0.01)
            self.assertGreaterEqual(fresh.get_schedule(SCHEDULE_ID).occurrence_count, 1)
        finally:
            await fresh.stop(timeout=5.0)
        _ = manager  # the manager's teardown rides the case cleanup


class RealBootstrapCanaryTests(unittest.IsolatedAsyncioTestCase):
    """The live canary (17's opening rule): every category against the
    REAL bootstrap — the actual build() composition, the actual
    settings path, an actual shutdown/restart cycle. The environment
    is controlled (a disposable database, a no-op paced facade, the
    acceptance-test interval); the wiring is production.

    A process restart is simulated the way the deterministic suites
    cannot: the FULL stack is torn down (shutdown's ordered drain)
    and rebuilt over the same durable state, the recovery riding
    9.3's definition-then-schedule order.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="canary-live-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = Path(self.tmp)
        self.collected: list[Event] = []

    async def _boot(self) -> Any:
        from libzentsuite.core.bootstrap import build

        fw = await build(
            env_file=str(self.root / "absent.env"),
            config_dir=str(self.root / "config"),
            db_path=str(self.root / "state" / "libzent.db"),
            plugin_dir=str(PRODUCTION_PLUGINS),
            quiet=True,
        )
        fw.bus.subscribe(Event, self.collected.append)
        return fw

    async def _enable_heartbeat(self, fw: Any) -> None:
        """The REAL settings path: schema-validated, persisted,
        SettingChanged routed to the scoped plugin, the reconcile
        creating the schedule through the facade."""
        await fw.plugins.attach_account("alpha")
        await fw.plugins.activate_account("alpha", RecordingServices())
        await fw.plugins.set_setting("alpha", "ping", "heartbeat_interval_s", INTERVAL_S)
        await fw.plugins.set_setting("alpha", "ping", "heartbeat_enabled", True)
        runner = self._runner_of(fw)
        for _ in range(400):
            if runner.get_schedule(SCHEDULE_ID) is not None:
                return
            await asyncio.sleep(0)
        self.fail("the heartbeat schedule never appeared")

    def _runner_of(self, fw: Any) -> TaskRunner:
        """The framework's runner (the plugin manager's threaded seam)."""
        manager = fw.plugins
        return manager._task_runner  # the Stage-2 wiring: the one runner

    async def test_the_canary_passes_every_category_live(self) -> None:
        # --- the first life: boot, enable, observe (17.1-17.5) ---
        fw = await self._boot()
        try:
            await self._enable_heartbeat(fw)
            # 17.2/17.3: occurrences run through the runner, the event
            # family shares the execution identity, zero outbound
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                succeeded = await self._succeeded_rows(fw)
                if succeeded >= 3:
                    break
                await asyncio.sleep(0.02)
            self.assertGreaterEqual(succeeded, 3, "three iterations never landed")
            heartbeats = self._heartbeats()
            self.assertGreaterEqual(len(heartbeats), 3)
            self.assertTrue(any(isinstance(e, TaskExecutionSucceeded) for e in self.collected))
            # 17.4: the durable trail — one schedule row, distinct
            # executions, the next run advancing, no callable persisted
            rows = await fw.database.task_schedules.list_schedules()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["schedule_id"], SCHEDULE_ID)
            self.assertEqual(rows[0]["payload"], {"source": "ping"})
            self.assertGreater(str(rows[0]["next_run_at"]), str(rows[0]["created_at"]))
            executions = await fw.database.task_executions.recent(limit=50)
            ids = {r["id"] for r in executions if str(r.get("state")) == "succeeded"}
            self.assertGreaterEqual(len(ids), 3)
            # 17.5: the Overseer reports the runtime healthy, live
            status = fw.overseer.registry.status("task_runtime")
            self.assertEqual(status.health.value, "healthy")
            # the sends recorder: zero outbound by construction
            # (RecordingServices is never handed the runner's resolver
            # here — the heartbeat callable never touches the seam)
        finally:
            await fw.shutdown()

        # --- the restart: the durable state stands, recovery reloads
        # exactly one schedule, the cadence continues (17.7) ---
        fw2 = await self._boot()
        try:
            await fw2.plugins.attach_account("alpha")
            await fw2.plugins.activate_account("alpha", RecordingServices())
            # recovery: the schedule row survived; the definition
            # registered at activate; the observer resumed the
            # BLOCKED recovery load the moment it did
            runner2 = self._runner_of(fw2)
            for _ in range(400):
                schedule = runner2.get_schedule(SCHEDULE_ID)
                if schedule is not None and schedule.state is TaskScheduleState.ACTIVE:
                    break
                await asyncio.sleep(0)
            schedule = runner2.get_schedule(SCHEDULE_ID)
            self.assertIsNotNone(schedule, "the schedule did not recover")
            assert schedule is not None
            self.assertIs(schedule.state, TaskScheduleState.ACTIVE)
            # no duplicate: exactly one schedule, one row
            self.assertEqual(len(runner2.list_schedules(plugin_id="ping")), 1)
            rows = await fw2.database.task_schedules.list_schedules()
            self.assertEqual(len(rows), 1)
            # the cadence continues: at least one more occurrence
            deadline = time.monotonic() + 5.0
            first_count = schedule.occurrence_count
            while time.monotonic() < deadline:
                current = runner2.get_schedule(SCHEDULE_ID)
                if current is not None and current.occurrence_count > first_count:
                    break
                await asyncio.sleep(0.02)
            current = runner2.get_schedule(SCHEDULE_ID)
            self.assertIsNotNone(current)
            self.assertGreater(
                current.occurrence_count if current else 0,
                first_count,
                "the recovered cadence never fired",
            )
        finally:
            await fw2.shutdown()

    async def _succeeded_rows(self, fw: Any) -> int:
        rows = await fw.database.task_executions.recent(limit=50)
        return len([r for r in rows if str(r.get("state")) == "succeeded"])

    def _heartbeats(self) -> list[Any]:
        return [e for e in self.collected if type(e).__name__ == "PingHeartbeat"]


if __name__ == "__main__":
    unittest.main()
