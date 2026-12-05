"""Ping plugin: sends a provided message to a chosen channel.

The first REAL production plugin (the framework ships none by design —
this is the operator's first drop-in) and the first plugin COG (roadmap
#4): the cog host binds the per-(account, plugin) paced facade to the
toolbox at attach time, and the client's before_invoke lifts it onto
``ctx.services`` — so the command face rides the SAME paced pipeline
as all plugin traffic:

  * ``<prefix>ping <channel_id> <text...>`` — self-command that sends
    ``text`` to ``channel_id`` through ``ctx.services.send_message``
    (never a raw client) and replies via ``ctx.send`` — command
    responses are the ONE documented use of the library-native send,
  * ``FlowBlocked`` safety: a gone/forbidden channel aborts ONE clean
    reply line — the plugin contract (core/plugin_base.py docstring).

Named ``ping`` (not ``say``) because the framework cog reserves
``say`` — a plugin re-declaring it is a collision, not an override.

The Task Runtime's CANARY lives here too (the addendum's section 16):
the ``heartbeat`` task — one log line, one plugin-owned heartbeat
event, one small typed result, zero Discord outbound operations — on
a per-account recurring schedule the plugin reconciles from its
``heartbeat_enabled`` setting (default OFF). It is the complete
integration's proof: the definition registers through TASKS, the
schedule runs through the central runner, and nothing here owns a
loop, scheduler, or worker.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

from discord.ext import commands

from libzentsuite.core.errors import FlowBlocked
from libzentsuite.core.event_bus import Event, SettingChanged
from libzentsuite.core.plugin_base import PluginBase
from libzentsuite.core.settings_manager import Setting
from libzentsuite.core.task_runtime.definitions import TaskDefinition, TaskExecutionPolicy
from libzentsuite.core.task_runtime.schedules import (
    Recurrence,
    RecurrenceMode,
    ScheduleFailurePolicy,
    ScheduleRejectionPolicy,
    TaskScheduleState,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from libzentsuite.core.plugin_base import PluginContext
    from libzentsuite.core.plugin_manager.cog_host import CogServices
    from libzentsuite.core.task_runtime.context import TaskContext

LOG = logging.getLogger("libzent.ping")

#: the heartbeat's stable schedule id (16.3: one per account, never a
#: duplicate on re-init)
_HEARTBEAT_SCHEDULE_ID = "ping:{account}:heartbeat"

#: the keys whose changes re-reconcile the heartbeat (the manager
#: routes SettingChanged to the scoped plugin; ours are these two)
_HEARTBEAT_KEYS = ("heartbeat_enabled", "heartbeat_interval_s")


@dataclass
class PingHeartbeat(Event):
    """The canary's plugin-owned heartbeat event (16.2): identity only,
    never a payload."""

    execution_id: str = ""
    plugin_id: str = ""
    account_id: str = ""


async def heartbeat(ctx: TaskContext, payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """The canary callable (16.2): one log line, one plugin-owned
    heartbeat event, one small typed result — zero Discord outbound
    operations BY CONSTRUCTION (the callable never touches the send
    seam)."""
    ctx.cancellation.raise_if_requested()
    LOG.info("ping heartbeat execution=%s account=%s", ctx.execution_id, ctx.account_id)
    if ctx.services is not None:
        await ctx.services.events.publish(
            PingHeartbeat(
                execution_id=ctx.execution_id,
                plugin_id=ctx.plugin_id,
                account_id=ctx.account_id or "",
            )
        )
    ctx.cancellation.raise_if_requested()
    return {"ok": True}


#: the canary's task definition (16.2's exact policy: one at a time,
#: five-second budget, no account requirement — local-only work)
HEARTBEAT = TaskDefinition(
    id="heartbeat",
    name="Heartbeat",
    callable=heartbeat,
    plugin_id="ping",
    version=1,
    execution_policy=TaskExecutionPolicy(
        concurrency_scope="definition",
        max_concurrency=1,
        timeout=5.0,
        requires_account=False,
    ),
    recurrence_allowed=True,
    resumable=False,
)


class PingCog(commands.Cog):
    """Ping's command face — the first plugin COG on the host."""

    def __init__(self, *, services: CogServices | None = None) -> None:
        # the CogServices toolbox the host injects; the paced facade
        # arrives on ctx (the client's before_invoke lifts it there)
        self.services = services

    @commands.command(name="ping")
    async def ping(self, ctx: commands.Context[Any], channel_id: int, *, text: str) -> None:
        """Send ``text`` to ``channel_id`` through the paced pipeline."""
        services = getattr(ctx, "services", None)
        if services is None:
            # fail-closed: no bound facade on this stack — say so,
            # never fall back to a raw client send
            await ctx.send("ping: the paced pipeline is not wired on this stack")
            return
        try:
            services.validate_channel(channel_id)
        except FlowBlocked as exc:
            LOG.info("ping: channel %s unusable — %s", channel_id, exc)
            await ctx.send(f"channel unusable: {exc}")
            return
        try:
            await services.send_message(channel_id, text)
        except FlowBlocked as exc:
            LOG.info("ping: send to %s blocked — %s", channel_id, exc)
            await ctx.send(f"send blocked: {exc}")
            return
        where = services.describe_channel(channel_id)
        LOG.info("ping: delivered to %s (%s)", where, channel_id)
        await ctx.send(f"sent to {where}")


class PingPlugin(PluginBase):
    """Send a provided message to a chosen channel (paced, audited),
    plus the Task Runtime's canary heartbeat (16)."""

    name = "ping"
    version = "3.0.0"
    description = "sends a provided message to a chosen channel; the task heartbeat canary"

    #: the command face and the canary: the heartbeat is OFF until the
    #: account's ``heartbeat_enabled`` says otherwise (16.1: a
    #: default-on heartbeat would inject background activity into
    #: deterministic tests). The interval is acceptance-test
    #: configuration — 16.3's 30-second default, tighter in tests.
    settings: ClassVar[tuple[Setting, ...]] = (
        Setting("heartbeat_enabled", "bool", False, "the canary heartbeat (section 16)"),
        Setting(
            "heartbeat_interval_s",
            "float",
            30.0,
            "seconds between heartbeat occurrences",
            min_value=0.05,
        ),
    )

    #: the command face — the cog host builds one PingCog per
    #: (account, plugin) with the toolbox injected
    COG = PingCog

    #: the canary's definition — the manager registers it before
    #: on_enable fires (16.3's order)
    TASKS: ClassVar[tuple[TaskDefinition, ...]] = (HEARTBEAT,)

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None

    # ------------------------------------------------------------ lifecycle

    async def on_load(self, ctx: PluginContext) -> None:
        self._ctx = ctx

    async def on_enable(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        await self._reconcile_heartbeat(ctx)

    async def on_disable(self, ctx: PluginContext) -> None:
        await self._stop_heartbeat(ctx)

    async def on_unload(self, ctx: PluginContext) -> None:
        await self._stop_heartbeat(ctx)
        self._ctx = None

    # ---------------------------------------------------------------- events

    async def handle_event(self, ctx: PluginContext, event: Event) -> None:
        """Setting changes re-reconcile the heartbeat (16.3: the
        manager routes the scoped SettingChanged here — enabled
        creates-or-resumes exactly one, disabled cancels); everything
        else is not ping's business (the command face is
        command-driven)."""
        if isinstance(event, SettingChanged) and event.key in _HEARTBEAT_KEYS:
            await self._reconcile_heartbeat(ctx)
            return

    # ------------------------------------------------------------ heartbeat

    async def _reconcile_heartbeat(self, ctx: PluginContext) -> None:
        """16.3's activation: exactly one heartbeat schedule for this
        account. Enabled: a live-and-current one stays, a paused one
        resumes, a cadence change re-creates, a terminal one
        re-incarnates (the scheduler refuses live duplicates). Disabled
        (or unwired): cancelled, never invented."""
        tasks = ctx.tasks
        if tasks is None:
            ctx.logger.info("ping: the Task Runtime is not wired; the heartbeat stays off")
            return
        schedule_id = _HEARTBEAT_SCHEDULE_ID.format(account=ctx.account)
        enabled = bool(ctx.settings.get("heartbeat_enabled", False))
        interval = float(ctx.settings.get("heartbeat_interval_s", 30.0) or 30.0)
        if not enabled:
            await tasks.cancel_schedule(schedule_id, cancel_running=False)
            return
        existing = await tasks.get_schedule(schedule_id)
        if existing is not None and not existing.state.is_terminal:
            if existing.state is TaskScheduleState.PAUSED:
                await tasks.resume_schedule(schedule_id)
                return
            if existing.recurrence.every_s == interval:
                return  # live at the current cadence: exactly one
            # the cadence changed: re-create at the new interval
            await tasks.cancel_schedule(schedule_id, cancel_running=False)
        await tasks.schedule(
            "heartbeat",
            payload={"source": "ping"},
            recurrence=Recurrence(
                every_s=interval,
                mode=RecurrenceMode.FIXED_DELAY,
                failure_policy=ScheduleFailurePolicy.CONTINUE,
                rejection_policy=ScheduleRejectionPolicy.RETRY,
            ),
            schedule_id=schedule_id,
        )

    async def _stop_heartbeat(self, ctx: PluginContext) -> None:
        """16.3's deactivation: no future occurrence; a running local
        one finishes (cancel_running=False). Idempotent — a schedule
        that is already terminal (or absent) is a no-op."""
        tasks = ctx.tasks
        if tasks is None:
            return
        await tasks.cancel_schedule(
            _HEARTBEAT_SCHEDULE_ID.format(account=ctx.account), cancel_running=False
        )


__all__ = ["HEARTBEAT", "PingCog", "PingHeartbeat", "PingPlugin", "heartbeat"]
