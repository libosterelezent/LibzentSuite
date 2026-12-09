"""Composition root: builds the ENTIRE framework from config + credentials.

Construction order (the only place that knows how the managers interconnect)::

  Credentials -> Config -> Database(await connect) -> LogService(+db sink)
    -> EventBus -> RateLimitManager(+config policies, await load_persisted)
    -> SyncGroupManager(await load) -> SettingsManager(await load)
    -> AuditRecorder
    -> TaskScheduler(late-bound sender) -> PluginManager(discover + await
    persist_metadata) -> managers
    -> AccountManager(await load; restores persisted accounts + delegates
       group membership restore to SyncGroupManager)
    -> CredentialService(+refresh)/CooldownService(await restore)/
       PluginStateService wired into the managers
    -> sender bound (accounts.send_hook) -> scheduler.start()
    -> SimulationRunner -> ControlAPI

``build`` is ASYNC (``framework = await build(...)``): the database layer
is aiosqlite, so the connection+migrations and every boot-time repository
read (settings, policies, accounts, cooldown restore, plugin
metadata) are awaited here before any manager serves traffic.

The sender cycle (scheduler needs accounts.send_hook; accounts needs the
scheduler for submits/cancels) is broken with a late-bound holder — the same
seam the simulation runner uses.

``build_simulation`` produces a fully in-memory stack over the simulator for
tests and `python -m libzentsuite --sim`.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import stat
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .account_manager import AccountManager
from .account_manager.lifecycle import LifecycleGovernor
from .api import ControlAPI
from .audit import AuditRecorder
from .config import ProjectConfig, load_config
from .cooldowns import CooldownService
from .credential_service import CredentialService
from .credentials import Credentials
from .errors import RatePolicyError, UnsafePolicyError
from .event_bus import EventBus
from .logging_service import (
    LogService,
    ServiceLogger,
    attach_stdlib_bridge,
    claim_stderr_pipeline,
    detach_stdlib_bridge,
    release_stderr_pipeline,
)
from .plugin_manager import PluginManager
from .plugin_state import PluginStateService
from .rate_limit_manager import RateLimitManager
from .settings_manager import SettingsManager
from .task_runtime.persistence import TaskExecutionWriter
from .task_runtime.registry import TaskRegistry
from .task_runtime.runner import TaskRunner
from .task_scheduler import TaskScheduler
from .workspace.service import WorkspaceService
from .workspace.signals import SignalOutbox


class _LatePluginsInvoker:
    """Resolves the plugin manager at CALL time: the W4 assembly runs
    before the manager is constructed, and handlers only ever invoke
    long after boot completed."""

    def __init__(self, resolve: Any) -> None:
        self._resolve = resolve

    async def __call__(
        self, account: str, plugin: str, handler: str, payload: dict[str, Any]
    ) -> Any:
        return await self._resolve().invoke_handler(account, plugin, handler, payload)


class _WorkspaceGateReader:
    """Check-7 facts: plugin assigned/enabled on the account, the
    step's gate condition against the LIVE settings view, channel
    binding usability from the registry (only available resolves)."""

    def __init__(self, database: Any) -> None:
        self._db = database
        self._plugins: Any = None

    def bind_plugins(self, plugins: Any) -> None:
        self._plugins = plugins

    async def plugin_gate_facts(
        self, account: str, plugin: str, gate: dict[str, Any]
    ) -> dict[str, Any]:
        assigned = plugin in set(await self._db.account_plugins.plugins_of(account))
        enabled = True
        if assigned:
            row = await self._db.connection.fetch_one(
                "SELECT enabled FROM plugin_states WHERE account=? AND plugin=?",
                (account, plugin),
            )
            enabled = bool(row["enabled"]) if row is not None else True
        gate_passed = True
        setting = str(gate.get("setting") or "")
        if setting and self._plugins is not None:
            live = getattr(self._plugins, "live_settings", None)
            if callable(live):
                values = live(account, plugin) or {}
                expected = gate.get("equals")
                gate_passed = setting in values and values[setting] == expected  # pyright: ignore[reportArgumentType,reportGeneralTypeIssues,reportAttributeAccessIssue,reportAssignmentType,reportCallIssue,reportIndexIssue,reportOperatorIssue,reportOptionalMemberAccess,reportOptionalOperand,reportReturnType]  # dynamic boundary
        binding_usable = True
        binding_reason = ""
        if assigned:
            bindings = await self._db.account_channels.plugin_bindings(account, plugin)
            if bindings:
                usable = []
                for binding in bindings:
                    row = await self._db.connection.fetch_one(
                        "SELECT validity FROM account_channels WHERE account=? AND channel_id=?",
                        (account, binding.channel_id),
                    )
                    validity = row["validity"] if row is not None else "unknown"
                    usable.append(validity == "available")
                binding_usable = any(usable)
                if not binding_usable:
                    binding_reason = "no binding resolves to an available channel"
        return {
            "plugin_assigned": assigned,
            "plugin_enabled": enabled,
            "gate_passed": gate_passed,
            "channel_binding_usable": binding_usable,
            "channel_binding_reason": binding_reason,
        }


if TYPE_CHECKING:
    from collections.abc import Callable

    from .workspace.models import SignalIdentity

ROOT_LOGGER = logging.getLogger("libzent")


#: bus events worth a structured log line (MessageReceived is far too chatty)
_LOGGED_EVENTS = frozenset(
    (
        "AccountConnected",
        "AccountDisconnected",
        "AccountFailed",
        "PluginLoaded",
        "PluginUnloaded",
        "PluginEnabledChanged",
        "TaskCompleted",
        "TaskFailed",
        "TaskCancelled",
        "RateLimitTriggered",
        "ScenarioStarted",
        "ScenarioFinished",
    )
)


def _wire_event_logging(bus: EventBus, logs: LogService) -> None:
    """Record lifecycle events as structured INFO lines (dashboard Logs page)."""
    from .event_bus import Event

    def _on_event(event: Event) -> None:
        if type(event).__name__ not in _LOGGED_EVENTS:
            return
        detail = " ".join(
            f"{key}={value!r}" for key, value in vars(event).items() if key not in ("ts", "account")
        )
        logs.record(
            "INFO",
            "events",
            f"{type(event).__name__} {detail}".strip(),
            account=getattr(event, "account", None) or None,
            event=type(event).__name__,
        )

    bus.subscribe(Event, _on_event)


async def _seed_config_defaults(
    limiter: RateLimitManager, config: ProjectConfig, database: Any
) -> None:
    """Apply config-file policies ONLY where the DB has none (first boot).

    For each (level, owner, action): if the DB already has a policy, the
    config file's default is skipped — the database is the sole source of
    truth after first boot. This prevents 'ghost' re-added defaults when
    the user has explicitly removed them.
    """
    stored = set()
    try:
        stored = {(p.level, p.owner, p.action) for p in await database.policies.list()}
    except Exception as exc:
        # DB read failure: apply config defaults as a safe fallback — but
        # say so (silent swallow hid 'why do removed defaults reappear?')
        ROOT_LOGGER.warning(
            "could not read stored policies (%s: %s); applying config defaults as a fallback",
            type(exc).__name__,
            exc,
        )
    removed = getattr(limiter, "removed_default", None)
    if not callable(removed):  # vintage manager shape (attr/property):
        removed = None  # no tombstone knowledge -> seed normally

    def _seed(action: str, spec: dict[str, Any], level: str, owner: str | None, where: str) -> None:
        if (level, owner, action) in stored:
            return  # DB owns this key already
        if removed is not None and removed(level, owner, action):
            return  # user explicitly CLEARED it: never resurrect (tombstone)
        try:
            interval, jmin, jmax = _policy_triple(action, spec, where)
            limiter.set_policy_values(action, interval, jmin, jmax, level, owner)
        except UnsafePolicyError as exc:
            # a below-floor config value must not brick the boot — clamp to
            # the floor like load_persisted does for hand-edited DB rows
            ROOT_LOGGER.warning(
                "config default for %s %s clamped to the safety floor (%s)", where, action, exc
            )
            floor = getattr(limiter, "floor_value", 1.5)
            if callable(floor):  # property vs method across manager vintages
                floor = floor()
            try:
                limiter.set_policy_values(
                    action,
                    max(interval, float(floor)),  # pyright: ignore[reportArgumentType]  # dynamic boundary
                    jmin,
                    jmax,
                    level,
                    owner,  # pyright: ignore[reportArgumentType,reportGeneralTypeIssues,reportAttributeAccessIssue,reportAssignmentType,reportCallIssue,reportIndexIssue,reportOperatorIssue,reportOptionalMemberAccess,reportOptionalOperand,reportReturnType]  # dynamic boundary
                )
            except RatePolicyError as exc:
                ROOT_LOGGER.warning(
                    "skipping invalid config default for %s %s (%s)", where, action, exc
                )
        except ValueError as exc:
            # a malformed spec (e.g. interval "fast") must not brick the
            # boot either — skip THIS policy with a warning, matching the
            # floor clamp above (RatePolicyError is a ValueError too)
            ROOT_LOGGER.warning(
                "skipping invalid config default for %s %s (%s)", where, action, exc
            )

    for action, spec in (config.policies.get("global") or {}).items():
        _seed(action, spec, "global", None, "global")
    for account, actions in (config.policies.get("accounts") or {}).items():
        for action, spec in (actions or {}).items():
            _seed(action, spec, "account", account, f"account {account}")


def _policy_triple(action: str, spec: dict[str, Any], where: str) -> tuple[float, float, float]:
    """{'interval': 2.0, 'jitter': [0.1, 0.5]} -> (2.0, 0.1, 0.5)."""
    try:
        interval = float(spec["interval"])
        jitter = spec.get("jitter") or [0.0, 0.0]
        jmin, jmax = float(jitter[0]), float(jitter[1])
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise ValueError(
            f"policy for {action!r} ({where}) is malformed: {spec!r} "
            "(expected {'interval': seconds, 'jitter': [min, max]})"
        ) from exc
    return interval, jmin, jmax


class _TerminalTriggerNursery:
    """Owns the independent terminal-trigger tasks (the re-entrancy fix
    that took chain dispatch off the publisher's stack). PR review
    2026-11-18: retention without an owner let a suspended trigger
    resume AFTER its dependencies closed — spawn now refuses new work
    once teardown begins, and aclose() cancels + awaits everything
    retained BEFORE the shutdown steps below it run."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[list[str]]] = set()
        self._closing = False

    def spawn(self, coro: Any, name: str) -> asyncio.Task[list[str]] | None:
        """Start one trigger task; None (no work) once closing."""
        if self._closing:
            coro.close()  # never-awaited coroutines warn (PR review r5)
            return None  # teardown: chain triggers stop being accepted
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._reap)
        return task

    def _reap(self, task: asyncio.Task[list[str]]) -> None:
        # remove from the retained set AND log the failure at the task
        # boundary (invisible failures are exactly the "exception was
        # never retrieved" class this nursery exists to prevent)
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            ROOT_LOGGER.warning("terminal trigger task failed: %s", exc, exc_info=exc)

    async def aclose(self) -> None:
        """Close the gate, then cancel + await every retained task.

        The child awaits suppress CancelledError because every child was
        cancelled BY THIS METHOD — their cancellation is expected, not
        the caller's. The CALLER's own cancellation surfaces naturally
        at the next await point or function exit (Python's guarantee);
        it cannot be swallowed here because the suppress only catches
        the child's exception, never the parent task's pending state.
        """
        self._closing = True
        tasks, self._tasks = list(self._tasks), set()
        for task in tasks:
            task.cancel()
        if tasks:
            # asyncio.wait absorbs each child's outcome. The shield
            # alone is NOT enough (PR #27 round 7 review): a caller
            # cancellation surfaces at the shield IMMEDIATELY while
            # the reap keeps running detached — shutdown would then
            # march on and close the very dependencies the retained
            # triggers are still unwinding against. Retain the join
            # and FINISH it before the cancellation propagates.
            reap = asyncio.ensure_future(asyncio.wait(tasks))
            try:
                # the NORMAL join is bounded too (final pre-push
                # review): this is shutdown's FIRST step — a cancelled
                # trigger whose cleanup ignores its cancellation must
                # not pin it before accounts and database.close() ever
                # run. The budget cancels the shield, not the reap.
                await asyncio.wait_for(asyncio.shield(reap), timeout=5.0)
            except TimeoutError:
                if not reap.done():
                    ROOT_LOGGER.warning(
                        "terminal trigger reap exceeded the 5s join budget; "
                        "shutdown continues around it"
                    )
            except asyncio.CancelledError:
                # a SECOND cancellation must not cancel the join itself
                # (a bare await propagates into it); the children were
                # already cancelled above, so the join is bounded by
                # their unwind — finish it bounded, then propagate.
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait({reap}, timeout=5.0)
                if not reap.done():
                    # pathological: a cancelled trigger ignored its
                    # cancellation for the whole budget. Shutdown MUST
                    # still terminate — but not silently: the witness
                    # may outlive the dependencies closing below.
                    ROOT_LOGGER.warning(
                        "terminal trigger reap still running after the 5s join "
                        "budget; shutdown continues around it"
                    )
                raise


class Framework:
    """The fully wired stack (managers + api), built by :func:`build`."""

    def __init__(
        self,
        api: ControlAPI,
        bus: EventBus,
        logs: LogService,
        limiter: RateLimitManager,
        scheduler: TaskScheduler,
        accounts: AccountManager,
        plugins: PluginManager,
        settings: SettingsManager,
        audit: AuditRecorder,
        database: Any,
        credentials: Credentials,
        config: ProjectConfig,
        credential_service: Any = None,
        cooldowns: Any = None,
        plugin_state: Any = None,
        workspaces: Any = None,
        plugin_data: Any = None,
        cooldown_resync_stop: Callable[[], Any] | None = None,
        claims_stderr: bool = False,
        chain_triggers: _TerminalTriggerNursery | None = None,
        overseer: Any = None,
        workspace_reconciler: Any = None,
        otel_bridge: Any = None,
        task_runner: Any = None,
    ) -> None:
        self.api = api
        self.bus = bus
        self.logs = logs
        self.limiter = limiter
        self.scheduler = scheduler
        self.accounts = accounts
        self.plugins = plugins
        self.settings = settings
        self.audit = audit
        self.database = database
        self.credentials = credentials
        self.config = config
        #: shared services (also wired into the managers/plugin facades)
        self.credential_service = credential_service
        self.cooldowns = cooldowns
        self.plugin_state = plugin_state
        #: W3 workspace orchestration (the one writer)
        self.workspaces = workspaces
        #: PHASE 10 AccountPluginData store (B3)
        self.plugin_data = plugin_data
        #: stops the periodic cooldown-resync task (set by _assemble)
        self._cooldown_resync_stop = cooldown_resync_stop
        #: the Overseer monitoring service (None on stacks built
        #: without one — direct-construction tests); shutdown stops its
        #: worker after the bus tail drain and its telemetry
        #: persistence before the database closes
        self.overseer = overseer
        #: the workspace reconciler's periodic loop (None on stacks built
        #: without one); shutdown stops it BEFORE the bus drains so its
        #: final outbox sweep cannot race them
        self.workspace_reconciler = workspace_reconciler
        #: owns the terminal-trigger tasks; shutdown closes it FIRST
        self.chain_triggers = chain_triggers or _TerminalTriggerNursery()
        #: the OTel bridge (None when export is off): closed during
        #: shutdown AFTER health-event production stops - on the SUCCESS
        #: path only this owner exists (build()'s cleanups list is the
        # failed-boot rollback, review round)
        self._otel_bridge = otel_bridge
        #: the Task Runtime runner: stopped AFTER the plugin drain (its
        #: sends and task submissions ride a live runner until the very
        #: end; submissions fail closed once it stops, 13.2) and BEFORE
        #: the database closes (the runner's writer drains inside its
        #: own teardown). The AUDIT found this step MISSING entirely:
        #: the runner's stop lived only in build()'s cleanups - the
        #: FAILURE rollback - so a graceful shutdown left the dispatch
        #: worker, the recurrence timers, and the persistence writer
        #: dangling over a closed database
        self._task_runner = task_runner

        # this framework holds one CLAIM on the process-global stderr
        # pipeline — shutdown releases it (the last release stops)
        self._claims_stderr = claims_stderr
        self._shut_down = False
        #: cleanup failures from the last :meth:`shutdown` — one
        #: ``"step 'database' failed: ..."`` line per failing step.
        #: shutdown() is fault-tolerant by design (every step runs, the
        #: caller is never failed), and the root-logger warnings it
        #: emits stop reaching the structured capture once the log
        #: bridge detaches mid-teardown; this list is the durable
        #: witness callers (the live-debug shutdown probe, operators)
        #: can still read afterwards (PR review 2026-11-18).
        self.shutdown_failures: list[str] = []

    async def shutdown(self) -> None:
        """Graceful: drain the scheduler, stop accounts, detach logging
        sinks, close the database. Idempotent and FAULT-TOLERANT: every step
        runs even if an earlier one raised, and the database is ALWAYS
        closed (a failing ``accounts.stop_all`` used to skip the log drain
        and leak the connection thread, which can hang interpreter exit).

        A CancelledError inside one step is recorded like any failure —
        the remaining steps (crucially database.close) still run; the
        cancellation re-raises at the END so the caller still sees it.

        ORDER MATTERS (logging shutdown): the db sink detaches and the
        stdlib bridge is removed BEFORE database.close() — otherwise the
        bridge keeps ingesting stdlib lines into a service whose sink is a
        closed database (every write silently failing forever).

        Cleanup failures are recorded on ``self.shutdown_failures``
        (one line per failing step) in addition to the root-logger
        warning — a caller cannot otherwise distinguish a clean
        teardown from a warned one once the bridge is gone.
        """
        if self._shut_down:
            return
        self._shut_down = True
        self.shutdown_failures = []
        steps = [
            # FIRST: stop accepting + reap chain triggers — their steps
            # send through the scheduler and publish on the bus, so they
            # must be down before either drains (PR review 2026-11-18)
            ("chain triggers", self.chain_triggers.aclose),
            ("cooldown resync", self._stop_cooldown_resync),
            # stop the reconciler's periodic pass BEFORE the scheduler
            # drains: its final outbox sweep (signal deliveries -> chain
            # runs -> tasks) must submit into a LIVE scheduler — a
            # rejected submit marks the chain step FAILED and acks its
            # signal: lost, not retried (V3 review round, 2026-12-03)
            ("workspace reconciler", self._stop_workspace_reconciler),
            ("scheduler", lambda: self.scheduler.stop(drain=True)),
            ("bus drain", self.bus.drain),
            ("accounts", self.accounts.stop_all),
            # SECOND drain: stop_all emits AccountDisconnected (and plugin
            # teardown emits PluginUnloaded) tail events — dropping them
            # left the dashboard's Logs page without its own shutdown
            # narrative and straggling subscribers mid-teardown
            ("bus drain (tail)", self.bus.drain),
            # the overseer stops HERE: after the tail drain (its worker
            # observed the shutdown's own events) and before log
            # persistence (its final telemetry lines ride these sinks)
            ("overseer worker", self._stop_overseer_worker),
        ]
        if self._otel_bridge is not None:
            # the OTel bridge closes AFTER health-event production stops
            # (the overseer worker above) and BEFORE the persistence sinks
            # drain: aclose detaches the bus subscription and flushes the
            # providers off-thread (review round: the bridge previously
            # had no owner on the success path)
            steps.append(("otel bridge", self._otel_bridge.aclose))
        steps.extend(
            [
                # QUEUED PERSISTENCE shutdown (agent C contract): drain the log
                # + audit queues BEFORE closing the DB — bounded, never hangs
                ("log persistence", self.logs.stop_persistence),
                ("audit persistence", self.audit.stop_persistence),
                # the overseer's telemetry drains join the persistence block,
                # strictly BEFORE the database closes
                ("overseer telemetry", self._stop_overseer_telemetry),
                ("stdlib bridge", self._detach_bridge),
                ("plugin manager", self._close_plugins),
                # the Task Runtime retires LAST of the live services:
                # the plugin drain's sends rode the wire above, and its
                # writer drains (inside the runner's own stop) while
                # the database below is still open
                ("task runner", self._stop_task_runner),
                # the store is a SECOND aiosqlite connection: leaving it open
                # leaks a non-daemon worker thread that hangs interpreter exit
                ("plugin-data store", self._close_plugin_data),
                ("database", self.database.close),
            ]
        )
        if self._claims_stderr:
            # LAST: release this framework's claim on the process-global
            # pipeline (the LAST release stops it) — placing it after the
            # steps above keeps their final warnings on the console
            steps.append(("stderr pipeline", release_stderr_pipeline))
        ordered = tuple(steps)
        interrupted: BaseException | None = None
        for label, step in ordered:
            try:
                outcome = step()
                if inspect.iscoroutine(outcome):
                    await outcome
            except asyncio.CancelledError as exc:
                if interrupted is None:
                    interrupted = exc
                # the message rides the record (review round 9): a
                # cancellation that CARRIES a payload - the otel bridge's
                # aclose raises CancelledError with the provider-failure
                # text aboard - must not be reduced to "was cancelled":
                # operators would see the bridge step cancelled with no
                # indication the logger flush failed
                detail = f": {exc}" if str(exc) else ""
                self.shutdown_failures.append(f"step {label!r} was cancelled{detail}")
                ROOT_LOGGER.warning(
                    "shutdown step %r was cancelled%s (continuing teardown)", label, detail
                )
            except KeyboardInterrupt as exc:  # a second Ctrl-C / the
                if interrupted is None:  # dashboard's exit signal landing
                    interrupted = exc  # mid-teardown must NOT skip the
                    self.shutdown_failures.append(f"step {label!r} was interrupted")
                    ROOT_LOGGER.warning(  # remaining steps (db.close!)
                        "shutdown step %r interrupted (continuing teardown)", label
                    )
            except Exception as exc:
                self.shutdown_failures.append(f"step {label!r} failed: {type(exc).__name__}: {exc}")
                ROOT_LOGGER.warning(
                    "shutdown step %r failed: %s: %s", label, type(exc).__name__, exc
                )
        if interrupted is not None:
            raise interrupted

    def _close_plugins(self) -> None:
        close = getattr(self.plugins, "close", None)
        if close is not None:
            close()

    async def _stop_cooldown_resync(self) -> None:
        stop = self._cooldown_resync_stop
        if stop is None:
            return
        self._cooldown_resync_stop = None  # idempotent
        try:
            outcome = stop()
            if inspect.iscoroutine(outcome):
                await outcome
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            ROOT_LOGGER.warning("cooldown resync shutdown failed: %s: %s", type(exc).__name__, exc)

    async def _close_plugin_data(self) -> None:
        if self.plugin_data is not None:
            await self.plugin_data.close()

    async def _stop_overseer_worker(self) -> None:
        if self.overseer is not None:
            try:
                await self.overseer.stop_worker()
            except (asyncio.CancelledError, KeyboardInterrupt):
                # the generic step loop ABSORBS the interruption and
                # continues the teardown — the database still closes.
                # The drain re-queued its incidents on the assumption
                # the framework lives on; it does not: abandon them
                # with the explicit loss report (synchronous, so this
                # handler itself cannot be interrupted) while the
                # telemetry lanes are still armed — the report persists.
                self.overseer.abandon_deferred_incidents(
                    "teardown continued after a cancelled overseer-worker step"
                )
                raise

    async def _stop_overseer_telemetry(self) -> None:
        if self.overseer is not None:
            await self.overseer.stop_telemetry()

    async def _stop_task_runner(self) -> None:
        if self._task_runner is not None:
            # bounded + single-flight + shielded internally: a slow
            # teardown joins, and a CALLER cancellation mid-join must
            # not let the step loop race ahead to the database close
            # while the runner's writer still drains (review round: the
            # shield keeps the teardown running - the join must FINISH).
            # A second stop() call JOINS the same in-flight teardown
            # (single-flight), bounded by its own budget; the original
            # cancellation re-raises for the step loop to record.
            try:
                await self._task_runner.stop(5.0)
            except asyncio.CancelledError:
                # the caller was cancelled mid-join: the shield keeps
                # the teardown running. Finish the join - surviving
                # REPEATED cancellations (each cancels only this await;
                # the teardown task itself stays shielded inside stop();
                # suppressing one cancel used to let a SECOND close the
                # database under the still-draining writer, review
                # round) - then re-raise for the step loop to record.
                # The join waits for the TEARDOWN'S OWN terminal
                # outcome (review rounds): completion (stop() returns),
                # death (the shielded task completed as cancelled - its
                # result propagates to us with OUR cancelling() count
                # unmoved, the discriminator below), or the safety-net
                # deadline. The net is GENEROUS - the runner's total
                # stop() budget (5.0) plus its tail phases that may
                # outlive the budget (the 0.5s hard-cancel reap, the
                # writer's zero-remainder final attempt) plus margin -
                # so in the live case completion always lands first; the
                # net exists only so a wedged teardown cannot hang the
                # shutdown (never as the normal exit).
                current = asyncio.current_task()
                deadline = time.monotonic() + 6.5
                while time.monotonic() < deadline:
                    try:
                        await self._task_runner.stop(5.0)
                        break  # the join COMPLETED
                    except asyncio.CancelledError:
                        if current is not None and current.cancelling() > 0:
                            # OUR cancellation (the count moved): the
                            # teardown lives - uncancel and re-join, the
                            # yield protected so a cancellation delivered
                            # DURING it cannot escape the retry loop
                            current.uncancel()
                            try:
                                await asyncio.sleep(0.01)
                            except asyncio.CancelledError:
                                if current is not None:
                                    current.uncancel()
                            continue
                        # the shielded TEARDOWN TASK completed as
                        # cancelled: its result propagated to us without
                        # touching our count - a dead teardown cannot be
                        # joined. Exit NOW (never pace to the deadline);
                        # the original cancellation re-raises below and
                        # the loop proceeds to the database close
                        break
                raise

    async def _stop_workspace_reconciler(self) -> None:
        if self.workspace_reconciler is not None:
            await self.workspace_reconciler.stop()

    @staticmethod
    async def _detach_bridge() -> None:
        detach_stdlib_bridge()  # then stop ingesting stdlib
        detach_stdlib_bridge("discord")  # the fork's tree mirrors with it


async def _security_audit(
    database: Any, credential_service: Any, env_file: str
) -> list[dict[str, Any]]:
    """FINAL-PHASE (F7): boot-time setup security pass.

    1. Permission audit: the DB, its WAL sidecar, the credential key and
       the .env must not be group/world-readable (POSIX only — different
       platforms genuinely have different permission semantics; we warn,
       never fail boot, and never claim parity).
    2. Key/DB mismatch canary: decrypt ONE stored ciphertext — a
       wrong/restored-from-backup master key surfaces HERE as one clear
       warning AND the ``security.keys`` finding (queryable, not just
       scrolled past) instead of per-account decrypt errors at first use.

    Returns the FINDINGS (the overseer persists them as incidents — the
    warn-only era ends; boot misconfiguration becomes queryable). The
    shape is security.py's contract: severity/category/title/detail
    plus optional component_id/account.
    """
    findings: list[dict[str, Any]] = []
    if os.name == "posix":
        for label, path in (
            ("database", getattr(database, "_path", None)),
            ("credential key", str(getattr(credential_service, "_key_path", "") or "")),
            ("env file", env_file),
        ):
            if not path or path == ":memory:":
                continue
            try:
                mode = stat.S_IMODE(os.stat(path).st_mode)
                if mode & 0o077:
                    ROOT_LOGGER.warning(
                        "insecure permissions %04o on %s (%s) — chmod 600 recommended",
                        mode,
                        path,
                        label,
                    )
                    findings.append(
                        {
                            "severity": "low",
                            "category": "security.permissions",
                            "title": f"insecure permissions {mode:04o} on {path}",
                            "detail": f"{label} file is group/world-readable — "
                            "chmod 600 recommended",
                        }
                    )
            except OSError:
                continue
    # mismatch canary: one decrypt probe over the stored accounts. The
    # probe logs its own warnings and REPORTS its failure (it never
    # raises); the finding below is what makes the misconfiguration
    # queryable — the docstring's "the warn-only era ends" promise, kept
    probe: Any = getattr(credential_service, "_probe_decrypt", None)
    if callable(probe):
        failure: str | None
        try:
            failure = await probe()  # pyright: ignore[reportGeneralTypeIssues]  # duck-typed async
        except Exception as exc:
            # the probe handles every failure it can raise; anything that
            # still escapes must be VISIBLE, not double-swallowed
            ROOT_LOGGER.warning(
                "boot decrypt canary raised %s: %s (key misconfiguration must not be silent)",
                type(exc).__name__,
                exc,
            )
            failure = f"{type(exc).__name__}: {exc} — the boot decrypt canary did not complete"
        if failure:
            findings.append(
                {
                    "severity": "high",
                    "category": "security.keys",
                    "title": "boot decrypt canary failed",
                    "detail": failure,
                    "component_id": "database",
                }
            )
    return findings


async def build(
    *,
    env_file: str = ".env",
    config_dir: str = "config",
    db_path: str = "state/libzent.db",
    plugin_dir: str = "plugins",
    client_factory: Callable[[str, str], Any] | None = None,
    simulation_runner: Any = None,
    credentials: Credentials | None = None,
    database: Any = None,
    quiet: bool = False,
    credential_key_path: Path | None = None,
) -> Framework:
    """Compose the live framework (the boot flow of ``libzentsuite/__main__.py``).

    ASYNC: opens the database connection (with migrations) and awaits every
    boot-time repository read before the stack serves anything.
    """
    import time as _time

    # CLAIM (review pass-3 #1, wiring fixed pass-4 #1/#2): every
    # non-quiet build registers as a USER of the process-global pipeline
    # — creating it when idle, borrowing it when live; the listener
    # stops only when the LAST live claim releases. The claim is HELD
    # regardless of whether this build created the pipeline (the call's
    # return value only reports creation — gating the release on it let
    # a borrower increment the count and never release it), and the
    # release is registered BEFORE any fallible step so an early boot
    # failure cannot leak the claim.
    cleanups: list[tuple[str, Any]] = []
    if not quiet:
        claim_stderr_pipeline()
        cleanups.append(("stderr pipeline", release_stderr_pipeline))
    stderr_claimed = not quiet
    try:
        credentials = credentials or Credentials.from_file(env_file)
        config = load_config(config_dir)

        from libzentsuite.database.db import Database

        database = database if database is not None else Database(db_path)
        await database.connect()  # open + pragmas + migrations, FIRST
        return await _assemble(
            cleanups,
            _time,
            credentials,
            config,
            database,
            plugin_dir=plugin_dir,
            client_factory=client_factory,
            simulation_runner=simulation_runner,
            credential_key_path=credential_key_path,
            env_file=env_file,
            db_path=db_path,
            stderr_claimed=stderr_claimed,
        )
    except BaseException:
        for label, undo in reversed(cleanups):
            try:
                outcome = undo()
                if inspect.iscoroutine(outcome):
                    await outcome
            except asyncio.CancelledError:
                ROOT_LOGGER.warning("build cleanup step %r was cancelled (continuing)", label)
            except KeyboardInterrupt:
                ROOT_LOGGER.warning("build cleanup step %r interrupted (continuing)", label)
            except Exception as exc:
                ROOT_LOGGER.warning(
                    "build cleanup step %r failed: %s: %s", label, type(exc).__name__, exc
                )
        await _safe_close(database)
        raise


async def _safe_close(database: Any) -> None:
    with contextlib.suppress(Exception):
        await database.close()


async def _assemble(
    cleanups: list[tuple[str, Any]],
    _time: Any,
    credentials: Credentials,
    config: ProjectConfig,
    database: Any,
    *,
    plugin_dir: str,
    client_factory: Callable[[str, str], Any] | None,
    simulation_runner: Any,
    credential_key_path: Path | None = None,
    env_file: str = ".env",
    stderr_claimed: bool = False,
    db_path: str = "state/libzent.db",
) -> Framework:
    """Wire every manager over an already-connected database."""

    # shared services over the database (credentials encrypted at rest,
    # persistent cooldowns, scoped plugin state)
    # The master key lives NEXT TO THE DATABASE FILE, not the CWD: a
    # different --db path (or another working directory) used to mint a
    # FRESH key at ./state/credentials.key and every stored token became
    # undecryptable. The default db path resolves to the same file as the
    # old CWD-relative default — zero migration.
    credential_service = CredentialService(
        database.credentials,
        # The master key lives NEXT TO THE DATABASE FILE, not the CWD: a
        # different --db path (or another working directory) used to mint a
        # FRESH key at ./state/credentials.key and every stored token became
        # undecryptable. The default db path resolves to the same file as the
        # old CWD-relative default — zero migration. An EXPLICIT key path
        # (benchmark isolation) wins over the derived one.
        key_path=(
            credential_key_path
            if credential_key_path is not None
            else Path(db_path).expanduser().absolute().parent / "credentials.key"
        ),
    )
    cooldowns = CooldownService(database.cooldowns)
    plugin_state = PluginStateService(database.kv)
    # PHASE 10 (B3, LOCKED): AccountPluginData — its OWN WAL SQLite file
    # beside the main database, self-initializing schema (separate
    # database flow by design); exposed to plugins ONLY through the
    # per-(account, plugin) services facade, never directly
    from libzentsuite.database.plugin_data import PluginDataStore

    plugin_data_store = PluginDataStore(
        Path(db_path).expanduser().absolute().parent / "plugin-data.db"
    )
    await plugin_data_store.connect()
    cleanups.append(("plugin-data store", plugin_data_store.close))

    logs = LogService()
    logs.attach_db(database.logs)
    # QUEUED PERSISTENCE startup (agent C contract): start the drain BEFORE
    # the boot logging begins — records made earlier never persist. record()
    # only enqueues, so it never blocks on SQLite
    await logs.start_persistence(database.logs)
    cleanups.append(("log persistence", logs.stop_persistence))
    attach_stdlib_bridge(logs)  # plugin/stdlib logger records -> structured page
    # The fork's own logger tree (discord.*) is captured the same way:
    # gateway/cache chatter becomes queryable via `global-log` instead of
    # riding lastResort raw onto the console — the contract that logs
    # never interrupt the command interface (owner rule 2026-11-17).
    attach_stdlib_bridge(logs, "discord")
    cleanups.append(("stdlib bridge", detach_stdlib_bridge))
    bus = EventBus()
    _wire_event_logging(bus, logs)
    # OVERSEER: constructed here — before ANY manager exists — so its
    # security subscription observes the full boot narrative (the map's
    # construct-early seam). The constructor does no I/O; the telemetry
    # drains arm immediately (records accepted now persist on start);
    # every manager adapter late-binds as its local appears below.
    from .overseer.service import Overseer

    overseer = Overseer(database, bus)
    await overseer.start_persistence()
    cleanups.append(("overseer", overseer.aclose))
    # the OTel bridge (opt-in: the [otel] extra + LZ_OTEL_EXPORT) —
    # the off default imports nothing; a missing extra degrades to a
    # reported no-op (the bridge's own gates)
    from .overseer.otel import build_bridge

    otel_bridge = build_bridge(overseer, bus)
    if otel_bridge is not None:
        await otel_bridge.start()
        cleanups.append(("otel bridge", otel_bridge.aclose))
    overseer.bind("bus", bus)
    overseer.bind("database", overseer.telemetry)

    # DEPRECATED: the engine no longer reads the lane constructor kwargs —
    # runtime lane state comes from load_persisted()'s kv read. Warn once
    # when a config file still carries a truthy lane section so operators
    # can clean it up, and stop feeding the dead values forward.
    lane_cfg = config.policies.get("lane") or {}
    if lane_cfg.get("enabled") or lane_cfg.get("prefixrate"):
        ROOT_LOGGER.warning(
            "config rate_limits.json: the 'lane' section is deprecated "
            "and ignored by the rate engine (enabled=%r prefixrate=%r) — "
            "manage the send lane from the dashboard/commands instead; "
            "remove the section to silence this warning",
            lane_cfg.get("enabled"),
            lane_cfg.get("prefixrate"),
        )
    limiter = RateLimitManager(
        bus,
        ServiceLogger(logs, "ratelimit"),
        database.policies,
        kv_repo=database.kv,
    )
    await limiter.load_persisted()  # stored policies + lane config -> memory
    overseer.bind("limiter", limiter)
    # Config-file policies are FIRST-BOOT DEFAULTS only: they apply solely
    # when no policy exists for that (level, owner, action) in the database.
    # Once the user removes or changes a policy from either surface, the DB
    # is the sole source of truth — the config file never re-adds it.
    await _seed_config_defaults(limiter, config, database)

    # W3: the workspace service replaces SyncGroupManager + FleetService
    # (one writer, no seam closures — WORKSPACE_DESIGN). The v9 modules
    # stay importable and tested until W5 deletes them.
    # W4: the durable signal outbox — acceptance persists BEFORE the
    # emission acknowledges; delivery sweeps ride the reconciler loop
    # (the chain runtime consumes matched signals idempotently by id)
    signals_outbox = SignalOutbox(
        database.signals,
        deliver=None,  # the chain runtime's intake wires in below
    )

    # C2: the cog host — the converged plugin command face. The
    # toolbox seams: to_rich is the adapter's converter (imported at
    # composition — plugins never import adapters), audit publishes the
    # typed MessageReceived on the bus (the identical row the intake
    # records), the inbound factory is the event itself.
    from libzentsuite.adapters.model import convert_message
    from libzentsuite.core.event_bus import MessageReceived
    from libzentsuite.core.plugin_manager.cog_host import PluginCogHost

    def _publish_inbound(event: Any) -> None:
        bus.publish_nowait(event)

    def _to_rich(message: Any) -> Any:
        """The C1 to_rich seam, wired the way the client's own intake
        derives the flag: convert_message REQUIRES ``dm`` — passing the
        bare function would TypeError on every call (found by the
        mypy-strict pass, 2026-11-15)."""
        import discord

        channel = getattr(message, "channel", None)
        return convert_message(message, dm=isinstance(channel, discord.DMChannel))

    cog_host = PluginCogHost(
        to_rich=_to_rich,
        audit_publisher=_publish_inbound,
        inbound_factory=lambda **kw: MessageReceived(**kw),
    )

    workspaces = WorkspaceService(
        database.workspaces,
        preset_defs=database.workspace_presets,  # P8: definitions + executions
        profiles=database.account_plugin_profiles,  # P8: profile references
        accounts=database.accounts,
        channels_repo=database.account_channels,
        presets_repo=database.presets,
        provenance=database.account_plugins,
        plugin_data=plugin_data_store,
        settings_writer=database.plugins,
        limiter=limiter,
        publisher=lambda ev: ROOT_LOGGER.debug("workspace event: %s %s", ev.kind, ev.workspace),
    )
    await workspaces.load()
    await workspaces.sync_runtime()
    # the workspace_service component's observation source: the signal
    # outbox + chain-run reads live on the database (read-only adapters)
    overseer.bind("workspace_service", database)

    # W4: the chain runtime (trigger intake + run engine) and the
    # dispatch guard. Terminal events flow from the bus; handler
    # invocation rides the plugin manager's per-account contexts; the
    # check-7 reader answers plugin-assigned/gate/binding facts.
    from libzentsuite.core.event_bus import TaskCompleted, TaskFailed
    from libzentsuite.core.workspace.guard import WorkspaceDispatchGuard, WorkspaceReconciler
    from libzentsuite.core.workspace.runtime import ChainRuntime, TerminalTrigger

    # (the plugin manager binds below, once constructed — gate
    # resolution needs its live settings view)
    _workspace_gate_reader = _WorkspaceGateReader(database)

    chain_runtime = ChainRuntime(
        database.workspaces,
        service=workspaces,
        outbox=signals_outbox,
        signal_reader=database.signals,
        invoker=_LatePluginsInvoker(lambda: plugins),  # resolved at call time
        gate_reader=_workspace_gate_reader,
    )

    # the outbox's delivery callback binds NOW — the runtime that
    # consumes signals exists. Constructed with deliver=None (the
    # runtime cannot be passed to its own dependency), this bind is
    # the wiring the constructor comment promised; found missing in
    # production by the live-debugging toolkit (2026-11-17): signals
    # pended forever and signal-triggered chains never fired.
    async def _deliver_pending_signal(signal: SignalIdentity) -> None:
        await chain_runtime.on_signal(signal.signal_id)

    signals_outbox.bind_delivery(_deliver_pending_signal)

    # terminal triggers run as INDEPENDENT tasks, never inline in the
    # publisher's stack: the chain step's paced send awaits the scheduler
    # loop, which is the very stack publish_nowait dispatches on — inline
    # await deadlocks the run in 'running' (found live by the toolkit's
    # strengthened predicates, 2026-11-17; direct invoke_handler completed
    # fine, isolating the re-entrancy). The NURSERY owns them: shutdown
    # stops acceptance and reaps before dependencies close.
    chain_triggers = _TerminalTriggerNursery()

    def _spawn_chain_trigger(event: TaskCompleted | TaskFailed, kind: str) -> None:
        chain_triggers.spawn(
            chain_runtime.on_terminal(
                TerminalTrigger(
                    account=event.account,
                    plugin=event.plugin,
                    action=str(getattr(event, "action", "") or ""),
                    kind=kind,
                )
            ),
            name=f"chain-trigger-{kind}-{event.task_id}",
        )

    async def _on_task_completed(event: TaskCompleted) -> None:
        _spawn_chain_trigger(event, "task_completed")

    async def _on_task_failed(event: TaskFailed) -> None:
        _spawn_chain_trigger(event, "task_failed")

    bus.subscribe(TaskCompleted, _on_task_completed)
    bus.subscribe(TaskFailed, _on_task_failed)

    workspace_reconciler = WorkspaceReconciler(
        workspaces,
        runtime=chain_runtime,
        outbox=signals_outbox,
        plugin_data=plugin_data_store,
        channels_repo=database.account_channels,
    )
    # the first sweep and start are delayed to after scheduler.start()
    # below (see the comment there): the sweep must meet a fully-wired
    # boot — chain invoker bound, send hook live, scheduler serving

    settings = SettingsManager(
        bus,
        ServiceLogger(logs, "settings"),
        plugin_repo=database.plugins,
        account_settings_repo=database.account_settings,
        global_layer=config.global_settings,
    )
    await settings.load()
    audit = AuditRecorder(database.audit)
    await audit.start_persistence(database.audit)
    cleanups.append(("audit persistence", audit.stop_persistence))

    sender_box: dict[str, Any] = {"send": None}

    async def _sender(task: Any) -> Any:
        hook = sender_box["send"]
        if hook is None:  # no accounts wired yet: structured, non-retryable
            raise RuntimeError("send hook not wired (framework still booting)")
        return await hook(task)

    scheduler = TaskScheduler(
        bus,
        ServiceLogger(logs, "scheduler"),
        limiter,
        _sender,
        audit=audit,
        history_repo=database.tasks,
    )
    #: forward declaration — the late-plugins invoker below closes over
    # ``plugins`` before the manager is constructed (resolved at call time)
    plugins: PluginManager
    # AccessManager: the admin panel's store (admins, per-account command
    # perms, prefixes, primary bot id) over the kv repo; one-time env migration
    # seeds admins from OWNER_USER_IDS when the stored list is empty.
    from .access_manager import AccessManager

    access = AccessManager(database.kv, credentials=credentials)
    await access.migrate_from_credentials()
    await access.warm_prefix_cache()
    # task ids continue after the archived ones (they used to restart at 1
    # every boot, colliding with old rows; the swallowed insert error meant
    # a restarted process archived none of its tasks)
    await scheduler.restore_sequence()
    overseer.bind("scheduler", scheduler)

    # the Task Runtime (13.1's startup order): persistence, the bus,
    # and the schedule store all exist by now; the registry starts
    # EMPTY — plugins register definitions through the Stage-2 seam as
    # they load, and nothing dispatches until a submission arrives
    # (lazy workers, zero boot cost). The canary stack (section 16)
    # is the first live user.
    task_runner = TaskRunner(
        TaskRegistry(),
        bus,
        persistence=TaskExecutionWriter(database.task_executions),
        schedule_repository=database.task_schedules,
    )
    # stage 6 (the handover): the runner is the wire dispatch authority -
    # bind it the moment it exists, before any submit can arrive. The
    # teardown entries order the REVERSED shutdown as
    # accounts -> plugins -> SCHEDULER -> RUNNER: the plugin drain's own
    # sends ride a live wire (both up), the scheduler's estop then drives
    # every shim terminal and settles its bridges, and only when the
    # admission facade is fully down does the runner retire the dispatch
    # itself - nothing on the wire ever outlives its dispatcher, and the
    # dispatcher never stops under a facade that still wants it.
    scheduler.set_task_runner(task_runner)
    cleanups.append(("task runner", task_runner.stop))
    cleanups.append(("scheduler", lambda: scheduler.stop(drain=False)))

    plugins = PluginManager(
        bus,
        ServiceLogger(logs, "plugins"),
        settings,
        plugin_repo=database.plugins,
        plugin_dir=plugin_dir,
        credential_service=credential_service,
        cooldowns=cooldowns,
        plugin_state=plugin_state,
        task_runner=task_runner,
    )
    # C2: the cog host rides the plugin manager (host_cog/unhost_cog
    # drive add_cog/remove_cog per (account, plugin))
    plugins.cog_host = cog_host
    # 9: the runner's callable contexts resolve the SAME paced
    # per-(account, plugin) pipeline the cog face rides
    task_runner.bind_services(plugins.task_services)
    # plugin task submissions fail closed once the teardown reaches the
    # runner (13.2); until then the plugin drain's own SENDS ride a
    # fully live wire. The runner's success-path teardown is the
    # Framework's "task runner" step (after the plugin drain, before
    # the database); this cleanups entry is the FAILED-BUILD rollback
    # only (the audit found the success path had no runner step at
    # all - the stage-6 comment here claimed it did)
    cleanups.append(("plugins", plugins.close))
    plugins.discover()
    # Plugin dashboard UIs register at BOOT (discovery time) so plugin
    # pages are visible in the dashboard immediately — not only after an
    # account connects. Class-level instantiation, no account needed.
    await plugins.persist_metadata()
    # W4: the gate reader resolves chain-step gates through the live
    # settings view — bound now that the manager exists
    _workspace_gate_reader.bind_plugins(plugins)
    overseer.bind("plugin_manager", plugins)
    # the Task Runtime's health source (14): the eighth component,
    # bound before the evaluator's worker starts below
    overseer.bind("task_runtime", task_runner.health_source)
    # 9.3/13.1: recover the persisted schedules — ones whose
    # definitions are not registered yet BLOCK and resume through the
    # registry observer when the owning plugin activates
    await task_runner.start()

    if client_factory is None:
        from libzentsuite.adapters.discord import RealClientFactory

        client_factory = RealClientFactory(
            credentials,
            command_prefix=getattr(credentials, "self_command_prefix", ""),
            access_manager=access,
            audit_recorder=audit,
        )

    accounts = AccountManager(
        bus,
        ServiceLogger(logs, "accounts"),
        database.accounts,
        plugins,
        scheduler,
        settings,
        audit,
        client_factory,
        credentials,
        limiter=limiter,
        api_cache_repo=database.cache,
        credential_service=credential_service,
        cooldowns=cooldowns,
        plugin_state=plugin_state,
        plugin_data=plugin_data_store,  # PHASE 10: data_* plugin API
        lifecycle=LifecycleGovernor(),  # PHASE-4 (S4): anti-thrash defaults
        signals=signals_outbox,
        profile_store=database.account_plugin_profiles,  # P3: profile lifecycle
        account_plugins=database.account_plugins,  # capability source
        access=access,  # connect-time user-id recording for the admin gate
    )
    cleanups.append(("accounts", accounts.stop_all))
    await accounts.load()  # restore persisted accounts (attach their plugins)
    sender_box["send"] = accounts.send_hook
    # the dispatch guard rides LIVE facts now (audit M3, 2026-12-09):
    # framework safety reads the scheduler's dispatch barrier (estop
    # sweep, faulted stop, stopped), connectivity reads the account
    # manager's probe — both facts were hardcoded True before, so
    # policy checks 1 and 3 were reachable only from tests. Wired
    # after the account manager exists (set_dispatch_guard's own
    # late-binding contract); a stopped member's sends now park at
    # the gate with the honest reason instead of burning send-hook
    # ConnectionError retries against a policy that believed it.
    scheduler.set_dispatch_guard(
        WorkspaceDispatchGuard(
            workspaces,
            scheduler_halted=lambda: scheduler.halted,
            account_connected=accounts.is_connected,
        )
    )
    # the accounts manager feeds BOTH the evaluator's adapter and the
    # security monitor's classification source (late-bind: the locals
    # exist from here on)
    overseer.bind_accounts(accounts)

    # boot recovery for the shared services (before any traffic)
    try:
        await credential_service.refresh()  # status pages know 'db' sources
    except Exception as exc:
        ROOT_LOGGER.warning(
            "could not read stored-credential accounts (%s: %s); status "
            "pages may show credentials as missing until the next refresh",
            type(exc).__name__,
            exc,
        )
    boot_findings = await _security_audit(database, credential_service, env_file)
    # the audit's findings persist as incidents (the warn-only era ends:
    # a boot-time misconfiguration is now queryable, not just scrolled past)
    await overseer.record_security_findings(boot_findings)
    # lifecycle-safe restore: the account registry is the ownership
    # metadata — a write that raced an account's deletion cascade left
    # an orphan row, and it is swept here rather than resurrected
    _known = {a.name for a in await database.accounts.list()}
    await cooldowns.restore(known_accounts=_known)

    # lightweight periodic cooldown resync (30s): external edits (a second
    # process or a manual DB change) heal within one period even in
    # headless processes where nothing polls ControlAPI.status().
    # Defensive by design — failures are logged, never fatal, and shutdown
    # is signalled via the event so the loop never outlives the framework.
    cooldown_resync_stop_evt = asyncio.Event()

    async def _cooldown_resync_loop() -> None:
        while not cooldown_resync_stop_evt.is_set():
            try:
                await asyncio.wait_for(cooldown_resync_stop_evt.wait(), timeout=30.0)
                return
            except TimeoutError:
                pass
            try:
                await cooldowns.resync()
            except asyncio.CancelledError:
                raise
            except Exception:
                ROOT_LOGGER.debug("periodic cooldown resync failed", exc_info=True)

    cooldown_resync_task = asyncio.create_task(_cooldown_resync_loop())

    async def _stop_cooldown_resync_task() -> None:
        cooldown_resync_stop_evt.set()
        if not cooldown_resync_task.done():
            cooldown_resync_task.cancel()
            try:
                await cooldown_resync_task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                ROOT_LOGGER.warning(
                    "cooldown resync task teardown failed: %s: %s", type(exc).__name__, exc
                )

    cleanups.append(("cooldown resync", _stop_cooldown_resync_task))

    # config-dir account files (DB rows were restored by accounts.load())
    # ``plugins`` is the capability key; a legacy ``profiles`` key in a
    # config file is deliberately IGNORED (profiles no longer decide
    # capabilities — nothing is assigned, nothing breaks)
    discovered_plugins = set(plugins.names())
    for payload in config.accounts:
        try:
            raw_enabled = payload.get("enabled", True)
            if isinstance(raw_enabled, str):
                raw_enabled = raw_enabled.strip().lower() in ("true", "1", "yes", "on")
            config_plugins = payload.get("plugins") or []
            unknown = [p for p in config_plugins if p not in discovered_plugins]
            if unknown:
                # typo trap (same convention as the api layer): refuse the
                # whole file, loudly — a silently-unmatched plugin name
                # would read as "created" while attaching nothing
                raise ValueError(
                    f"unknown plugin(s) {unknown} (known plugins: {sorted(discovered_plugins)})"
                )
            await accounts.add_account(
                payload["name"],
                token_ref=payload.get("token_ref"),
                enabled=bool(raw_enabled),
                workspace=payload.get("workspace"),
                plugins=config_plugins,
            )
        except Exception:
            logs.error(
                "config", "could not register account from config dir", account=payload.get("name")
            )

    scheduler.start()
    # the reconciler's first sweep runs HERE, on a fully-wired boot:
    # the chain invoker's late binding resolves (the plugin manager
    # exists), the send hook is wired, and the scheduler serves — the
    # mirror of the shutdown order, which stops the reconciler BEFORE
    # the scheduler drains. The old position (the sweep ran before the
    # ``plugins`` variable was even assigned) consumed crash-recovered
    # signals through a chain execution whose invoker failed on an
    # unbound free variable: the step recorded FAILED, the signal was
    # acked delivered — the durable trigger lost (audit M1, 2026-12-09).
    await workspace_reconciler.reconcile()
    workspace_reconciler.start()
    # the rollback list reverses: appended here, a failed build stops
    # the reconciler FIRST — its passes drive chains through the
    # scheduler, so the scheduler must never be torn down under a
    # live reconciler
    cleanups.append(("workspace reconciler", workspace_reconciler.stop))

    # the overseer's evaluation worker starts AFTER the scheduler (the
    # same slot the cooldown-resync loop occupies): every source is
    # bound by now, and the first pass observes the booted suite.
    await overseer.start_worker()

    if simulation_runner is None:
        try:
            from libzentsuite.adapters.simulator import SimulationRunner

            simulation_runner = SimulationRunner(plugin_dir, credentials)
        except Exception:
            simulation_runner = None

    api = ControlAPI(
        accounts=accounts,
        plugins=plugins,
        settings=settings,
        access=access,
        limiter=limiter,
        scheduler=scheduler,
        logs=logs,
        audit=audit,
        simulation=simulation_runner,
        credentials=credentials,
        database=database,
        credentials_svc=credential_service,
        cooldowns=cooldowns,
        workspaces=workspaces,
        plugin_data=plugin_data_store,
        overseer=overseer,
        started_at=_time.time(),
    )

    return Framework(
        api=api,
        bus=bus,
        logs=logs,
        limiter=limiter,
        scheduler=scheduler,
        accounts=accounts,
        plugins=plugins,
        settings=settings,
        audit=audit,
        database=database,
        credentials=credentials,
        config=config,
        workspaces=workspaces,
        plugin_data=plugin_data_store,
        credential_service=credential_service,
        cooldowns=cooldowns,
        plugin_state=plugin_state,
        cooldown_resync_stop=_stop_cooldown_resync_task,
        claims_stderr=stderr_claimed,
        chain_triggers=chain_triggers,
        overseer=overseer,
        workspace_reconciler=workspace_reconciler,
        otel_bridge=otel_bridge,
        task_runner=task_runner,
    )
