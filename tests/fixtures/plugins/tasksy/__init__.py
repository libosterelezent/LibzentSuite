"""Tasksy fixture plugin: declares one task through the TASKS seam.

The committed seam test for plugin-contributed definitions (16.2):
the manager registers TASKS into the Task Runtime's registry at
enable and deactivates them when the last instance unloads.
"""

from __future__ import annotations

from typing import Any, Mapping

from libzentsuite.core.event_bus import Event
from libzentsuite.core.plugin_base import PluginBase, PluginContext
from libzentsuite.core.task_runtime.context import TaskContext
from libzentsuite.core.task_runtime.definitions import (
    TaskDefinition,
    TaskExecutionPolicy,
)


async def probe(ctx: TaskContext, payload: Mapping[str, Any]) -> Any:
    """The fixture's callable: identity echo, no I/O."""
    return f"probed:{ctx.plugin_id}:{ctx.task_id}:{ctx.account_id}"


PROBE = TaskDefinition(
    id="probe",
    name="Probe",
    callable=probe,
    plugin_id="tasksy",
    version=1,
    execution_policy=TaskExecutionPolicy(requires_account=False),
    recurrence_allowed=False,
)


class TasksyPlugin(PluginBase):
    name = "tasksy"
    version = "1.0.0"
    description = "fixture: declares one task (the TASKS seam)"

    TASKS = (PROBE,)

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def on_load(self, ctx: PluginContext) -> None:
        self.calls.append("on_load")

    async def on_enable(self, ctx: PluginContext) -> None:
        self.calls.append("on_enable")

    async def on_disable(self, ctx: PluginContext) -> None:
        self.calls.append("on_disable")

    async def on_unload(self, ctx: PluginContext) -> None:
        self.calls.append("on_unload")

    async def handle_event(self, ctx: PluginContext, event: Event) -> None:
        return