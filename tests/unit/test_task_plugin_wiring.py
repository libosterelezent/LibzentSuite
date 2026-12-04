"""Stage 2's confirmation: the plugin-facing task surface, wired end to
end.

A plugin's context carries the RunnerTaskFacade (the manager threads
the runner, the context's (account, plugin) pins the identity), and a
one-shot task submitted through it runs through the central runner —
no plugin loop anywhere (the addendum's Stage-2 acceptance).
"""

from __future__ import annotations

import asyncio
import logging
import unittest
from pathlib import Path
from typing import Any

from libzentsuite.core.event_bus import EventBus
from libzentsuite.core.plugin_manager.manager import PluginManager
from libzentsuite.core.settings_manager import SettingsManager
from libzentsuite.core.task_runtime.context import TaskContext
from libzentsuite.core.task_runtime.definitions import (
    TaskDefinition,
    TaskExecutionPolicy,
)
from libzentsuite.core.task_runtime.execution import TaskExecutionState
from libzentsuite.core.task_runtime.registry import TaskRegistry, TaskRegistryError
from libzentsuite.core.task_runtime.runner import TaskRunner

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "plugins"


class RecordingBus:
    """The runner's bus seam, recorded."""

    def __init__(self) -> None:
        self.events: list[Any] = []

    def publish_nowait(self, event: Any) -> asyncio.Task[None] | None:
        self.events.append(event)
        return None


class FakeRepo:
    """Dict-backed stand-in for database PluginRepository."""

    def __init__(self) -> None:
        self.states: dict[tuple[str, str], bool] = {}
        self.settings_rows: dict[tuple[str, str, str], Any] = {}
        self.metadata: dict[str, dict[str, Any]] = {}

    async def state(self, account: str, plugin: str) -> bool | None:
        return self.states.get((account, plugin))

    async def set_state(self, account: str, plugin: str, enabled: bool) -> None:
        self.states[(account, plugin)] = bool(enabled)

    async def set_setting(self, account: str, plugin: str, key: str, value: Any) -> None:
        self.settings_rows[(account, plugin, key)] = value

    async def all_account_settings(self) -> dict[str, Any]:
        return {}

    async def upsert_metadata(
        self, name: str, version: str, description: str, settings_manifest: Any
    ) -> None:
        self.metadata[name] = {"name": name, "version": version}


class FakeServices:
    """Minimal PluginServices stand-in (the spy plugin never sends)."""

    def __init__(self, account: str = "alpha", plugin: str = "spy") -> None:
        self.account = account
        self.plugin = plugin


class TaskRuntimeWiringTests(unittest.IsolatedAsyncioTestCase):
    """The Stage-2 seam: manager -> context -> facade -> runner."""

    def setUp(self) -> None:
        self.bus = RecordingBus()
        self.registry = TaskRegistry()
        self.runner = TaskRunner(self.registry, self.bus)
        self.runner_started = False

    async def _manager(self) -> PluginManager:
        bus = EventBus()
        settings = SettingsManager(bus, logging.getLogger("t"))
        return PluginManager(
            bus,
            logging.getLogger("t"),
            settings,
            plugin_repo=FakeRepo(),
            plugin_dir=str(FIXTURES),
            task_runner=self.runner,
        )

    async def _spy_context(self, manager: PluginManager) -> Any:
        await manager.attach_account("alpha")
        await manager.activate_account("alpha", FakeServices())  # type: ignore[arg-type]
        return manager._context("alpha", manager._runtime("alpha", "spy"), FakeServices())

    def _addCleanup_stop(self) -> None:
        async def stop_runner() -> None:
            await self.runner.stop(timeout=2.0)

        self.addAsyncCleanup(stop_runner)

    async def test_a_plugin_submits_through_its_context_and_the_runner_executes(self) -> None:
        ran: list[str] = []

        async def collect(ctx: TaskContext, payload: Any) -> Any:
            ran.append(f"{ctx.plugin_id}:{ctx.task_id}:{ctx.account_id}")
            return "collected"

        self.registry.register(
            TaskDefinition(
                id="collect_data",
                name="Collect Data",
                callable=collect,
                plugin_id="spy",
                execution_policy=TaskExecutionPolicy(),
            )
        )
        self._addCleanup_stop()
        manager = await self._manager()
        ctx = await self._spy_context(manager)

        # the context carries the facade, pinned to (alpha, spy)
        self.assertIsNotNone(ctx.tasks)
        submission = await ctx.tasks.submit("collect_data", payload={"n": 1})
        self.assertIs(submission.status, TaskExecutionState.QUEUED)
        outcome = await asyncio.wait_for(ctx.tasks.wait(submission.execution_id), timeout=5.0)
        self.assertIs(outcome.state, TaskExecutionState.SUCCEEDED)
        self.assertEqual(outcome.result, "collected")
        self.assertEqual(ran, ["spy:collect_data:alpha"])

    async def test_no_runner_means_no_facade_fail_closed(self) -> None:
        self._addCleanup_stop()
        bus = EventBus()
        settings = SettingsManager(bus, logging.getLogger("t"))
        manager = PluginManager(
            bus,
            logging.getLogger("t"),
            settings,
            plugin_repo=FakeRepo(),
            plugin_dir=str(FIXTURES),
        )
        ctx = await self._spy_context(manager)
        self.assertIsNone(ctx.tasks)  # unwired: fail closed, never invented


class TaskRegistrationWiringTests(unittest.IsolatedAsyncioTestCase):
    """The TASKS seam (16.2/16.3): manager -> registry -> callable."""

    def setUp(self) -> None:
        self.bus = RecordingBus()
        self.registry = TaskRegistry()
        self.runner = TaskRunner(self.registry, self.bus)

    async def _stop(self) -> None:
        await self.runner.stop(timeout=2.0)

    async def _manager(self) -> PluginManager:
        bus = EventBus()
        settings = SettingsManager(bus, logging.getLogger("t"))
        return PluginManager(
            bus,
            logging.getLogger("t"),
            settings,
            plugin_repo=FakeRepo(),
            plugin_dir=str(FIXTURES),
            task_runner=self.runner,
        )

    async def _tasksy(self, manager: PluginManager, account: str = "alpha") -> None:
        await manager.attach_account(account)
        await manager.activate_account(account, FakeServices())

    async def test_the_manager_registers_the_declared_tasks_at_enable(self) -> None:
        self.addAsyncCleanup(self._stop)
        manager = await self._manager()
        await self._tasksy(manager)
        # registered through the runner's OWN registry, resolvable, and
        # runnable through the central runner via the facade
        definition = self.registry.resolve("tasksy", "probe")
        self.assertEqual(definition.id, "probe")
        ctx = manager._context("alpha", manager._runtime("alpha", "tasksy"), FakeServices())
        submission = await ctx.tasks.submit("probe", payload={})
        outcome = await asyncio.wait_for(ctx.tasks.wait(submission.execution_id), timeout=5.0)
        self.assertIs(outcome.state, TaskExecutionState.SUCCEEDED)
        self.assertEqual(outcome.result, "probed:tasksy:probe:alpha")

    async def test_the_last_instance_deactivates_the_tasks_at_unload(self) -> None:
        self.addAsyncCleanup(self._stop)
        manager = await self._manager()
        await self._tasksy(manager)
        await manager.deactivate_account("alpha")
        with self.assertRaises(TaskRegistryError):
            self.registry.resolve("tasksy", "probe")  # resolves closed (8.3)
        # re-activation brings the definition back (register re-activates)
        await self._tasksy(manager)
        self.assertEqual(self.registry.resolve("tasksy", "probe").id, "probe")

    async def test_deactivation_waits_for_the_last_active_instance(self) -> None:
        self.addAsyncCleanup(self._stop)
        manager = await self._manager()
        await self._tasksy(manager, "alpha")
        await self._tasksy(manager, "beta")
        await manager.deactivate_account("alpha")
        # beta's instance still rolls on the shared class-level definitions
        self.assertEqual(self.registry.resolve("tasksy", "probe").id, "probe")
        await manager.deactivate_account("beta")
        with self.assertRaises(TaskRegistryError):
            self.registry.resolve("tasksy", "probe")


if __name__ == "__main__":
    unittest.main()
