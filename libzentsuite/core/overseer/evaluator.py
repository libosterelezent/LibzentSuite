"""HealthEvaluator — the Overseer's periodic evaluation worker.

Runs the read-only adapters on a period, records health transitions in
the ComponentRegistry, opens incidents on failures, and detects
stalled operations. Deliberately simple, deliberately isolated:

* ONE PASS = fixed component order (accounts first: the plugin
  assessment consumes the account roster). A per-component adapter
  failure is a MONITORING failure — logged, reported, and skipped:
  the component keeps its last verdict, never inherits a fake one
  (monitoring failures must not cascade into monitored components).
* TRANSITIONS, not levels, open incidents: a component that stays
  degraded opens ONE incident (the registry's set_health no-ops
  same-state observations). Recovery is first-class: HEALTHY
  transitions are recorded, never billed as incidents.
* THE REPORT VIEW is built AFTER every recording of the pass, from
  the registry — so a component's ``effective`` (dependency-aware)
  health reflects the whole pass, not the moment it happened to be
  assessed.
* STALLED OPERATIONS are CONDITIONS, keyed and deduplicated: a stall
  that persists across passes stays ONE incident; a stall that clears
  writes a recovery telemetry line. Conditions live in memory (a
  restart re-derives them on the next pass; incidents are the durable
  record).
* THE LOOP follows the cooldown-resync shape exactly (bootstrap):
  stop-event + bounded wait + one pass, exceptions logged never fatal,
  shutdown bounded — the worker can never hang the framework.

The severity classification is documented in one place:
``incidents.HEALTH_INCIDENT_SEVERITY`` (FAILED -> high,
DEGRADED/UNAVAILABLE -> medium); stalled operations are medium
(category ``stalled``). Task execution and chain execution are EXPLICIT
EXCLUSIONS — this worker observes, it never remediates.

Source bindings (the sender-box precedent — the bootstrap binds each
manager as its local appears): ``database`` binds the OverseerTelemetry
(``.stats()`` — the persistence lanes' failure counters ARE database
health), ``workspace_service`` binds anything exposing ``.signals`` and
``.workspaces`` (the Database does), everything else binds its manager.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from libzentsuite.database.telemetry import TELEMETRY

from .adapters import (
    Assessment,
    assess_accounts,
    assess_bus,
    assess_database,
    assess_limiter,
    assess_plugins,
    assess_scheduler,
    assess_workspace_signals,
    stalled_runs,
)
from .incidents import HEALTH_INCIDENT_SEVERITY, Incident, IncidentSeverity
from .states import HealthState

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .registry import ComponentRegistry
    from .telemetry import OverseerTelemetry

__all__ = ["MONITORED_COMPONENTS", "HealthEvaluator"]

LOG = logging.getLogger("libzent.overseer")

#: bound on deferred incidents awaiting a persistence retry — a long
#: storage outage must not grow the queue without limit; overflow is
#: counted (``incidents_deferred_dropped``), never silent
_RETRY_CAP = 200

#: the monitored roster: (component_id, kind, dependencies). Boot order
#: is not dependency order (the registry allows forward references);
#: the graph is deliberately sparse — only hard runtime dependencies
#: degrade their dependents (worst-wins assessment in the registry).
MONITORED_COMPONENTS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("database", "service", ()),
    ("bus", "service", ()),
    ("limiter", "manager", ()),
    ("scheduler", "service", ("limiter", "account_manager")),
    ("plugin_manager", "manager", ("database",)),
    ("account_manager", "manager", ("database", "plugin_manager", "scheduler")),
    ("workspace_service", "service", ("database", "scheduler", "plugin_manager")),
)

#: evaluation order (accounts first: the plugin pass consumes the
#: roster the accounts assessment produces)
_EVAL_ORDER = (
    "account_manager",
    "plugin_manager",
    "scheduler",
    "limiter",
    "bus",
    "database",
    "workspace_service",
)


class HealthEvaluator:
    """Adapters -> registry transitions + incidents + stall conditions."""

    def __init__(
        self,
        registry: ComponentRegistry,
        incidents: Any,
        telemetry: OverseerTelemetry,
        *,
        clock: Callable[[], float] = time.time,
        period: float = 30.0,
        task_stall_s: float = 60.0,
        signal_pending_threshold: int = 100,
        signal_stall_s: float = 300.0,
        run_stall_s: float = 3600.0,
        security_review: Callable[[], Awaitable[int]] | None = None,
    ) -> None:
        if float(period) <= 0:
            raise ValueError(f"period must be > 0 seconds, got {period!r}")
        self._registry = registry
        self._incidents = incidents
        self._telemetry = telemetry
        self._clock = clock
        self._period = float(period)
        self._task_stall_s = float(task_stall_s)
        self._signal_pending_threshold = max(0, int(signal_pending_threshold))
        self._signal_stall_s = float(signal_stall_s)
        self._run_stall_s = float(run_stall_s)
        self._sources: dict[str, Any] = {}
        self._baselines: dict[str, dict[str, int]] = {}
        #: active stall conditions (dedup keys) -> human detail
        self._stalled: dict[tuple[str, str], str] = {}
        self._task: asyncio.Task[None] | None = None
        self._stop_evt: asyncio.Event | None = None
        self._running = False
        self._evaluations = 0
        self._last_report: dict[str, Any] = {}
        #: the periodic identity review (the security monitor's
        #: ``review_accounts``) — None disables it on stacks without one
        self._security_review = security_review
        #: incidents whose write failed, retried on the next pass: a
        #: transition fires ONCE, so the retry is the only chance a
        #: failed write ever gets
        self._retry: list[Incident] = []
        self._retry_dropped = 0
        for component_id, kind, deps in MONITORED_COMPONENTS:
            registry.register(component_id, kind=kind, dependencies=deps)

    # ------------------------------------------------------------- binding
    def bind(self, component_id: str, source: Any) -> None:
        """Late-bind one component's observed source. Unbound components
        are skipped by the pass (with a report error), never guessed at."""
        if component_id not in {cid for cid, _, _ in MONITORED_COMPONENTS}:
            raise ValueError(f"unknown monitored component {component_id!r}")
        self._sources[component_id] = source

    @property
    def running(self) -> bool:
        """True while the periodic worker is alive."""
        return self._running and self._task is not None and not self._task.done()

    @property
    def evaluations(self) -> int:
        """Completed passes since construction (the worker's odometer)."""
        return self._evaluations

    @property
    def last_report(self) -> dict[str, Any]:
        """The most recent pass's report (JSON-safe)."""
        return dict(self._last_report)

    # ------------------------------------------------------------ the pass
    async def evaluate(self) -> dict[str, Any]:
        """One evaluation pass (the worker's body, callable directly).

        Returns a JSON-safe report: per-component health + effective
        health, the transitions this pass produced, incidents opened,
        stall conditions, and per-component observation errors. Never
        raises for a single component's failure — isolation is the
        contract; only a broken core (registry) propagates.
        """
        report: dict[str, Any] = {
            "at": round(self._clock(), 3),
            "components": {},
            "transitions": [],
            "incidents_opened": 0,
            "incidents_deferred": 0,
            "stalled": {},
            "errors": {},
        }
        opened: list[Incident] = []
        accounts_details: dict[str, Any] = {}
        assessments: dict[str, Assessment] = {}
        for component_id in _EVAL_ORDER:
            try:
                assessment = await self._assess_one(component_id, accounts_details)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # a monitoring failure, not a verdict
                LOG.warning(
                    "overseer adapter for %s failed: %s: %s",
                    component_id,
                    type(exc).__name__,
                    exc,
                )
                report["errors"][component_id] = f"{type(exc).__name__}: {exc}"
                continue
            assessments[component_id] = assessment
            if component_id == "account_manager":
                accounts_details = assessment.details
        for component_id, assessment in assessments.items():
            self._record(component_id, assessment, report, opened)
        self._detect_stalls(assessments, report, opened)
        if self._security_review is not None:
            try:
                report["security_findings"] = await self._security_review()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # a monitoring failure, not a verdict
                LOG.warning("overseer security review failed: %s: %s", type(exc).__name__, exc)
                report["errors"]["security"] = f"{type(exc).__name__}: {exc}"
        # The status view is built AFTER every recording: a component's
        # effective (dependency-aware) health reflects the whole pass.
        for component_id, _kind, _deps in MONITORED_COMPONENTS:
            status = self._registry.status(component_id)
            entry: dict[str, Any] = {
                "health": status.health.value,
                "reason": status.reason,
                "effective": status.effective.value,
            }
            if component_id in report["errors"]:
                entry["observation_error"] = report["errors"][component_id]
            report["components"][component_id] = entry
        report["incidents_opened"] = len(opened)
        # deferred incidents from a previous pass's write failure retry
        # FIRST — see ``_retry``: a transition fires once, so this is the
        # only chance a failed write ever gets
        pending = self._retry + opened
        self._retry = []
        deferred = 0
        for index, incident in enumerate(pending):
            try:
                entry_dict = incident.as_dict()
                entry_dict["ts"] = self._clock()
                await self._incidents.add(entry_dict)
            except asyncio.CancelledError:
                # a cancelled pass must not lose what it was about to write:
                # the rest defer to the next pass (bounded, overflow counted)
                rest = pending[index:]
                self._retry = rest[:_RETRY_CAP]
                self._retry_dropped += max(0, len(rest) - _RETRY_CAP)
                raise
            except Exception:
                # an incident write failure must never fail the pass —
                # the transition is already recorded in the registry; the
                # incident defers to the next pass (bounded)
                LOG.exception("could not persist overseer incident %r", incident.title)
                deferred += 1
                if len(self._retry) < _RETRY_CAP:
                    self._retry.append(incident)
                else:
                    self._retry_dropped += 1
        report["incidents_deferred"] = deferred
        self._evaluations += 1
        self._last_report = report
        self._telemetry.record(
            {
                "source": "overseer:evaluator",
                "kind": "evaluation",
                "payload": {
                    "health": {cid: a.health.value for cid, a in assessments.items()},
                    "incidents_opened": len(opened),
                },
            }
        )
        return report

    async def _assess_one(self, component_id: str, accounts_details: dict[str, Any]) -> Assessment:
        """Run one component's adapter over its bound source."""
        source = self._sources.get(component_id)
        if source is None:
            raise LookupError("source not bound yet")
        if component_id == "account_manager":
            return await assess_accounts(source)
        if component_id == "plugin_manager":
            return await assess_plugins(source, sorted(accounts_details.get("statuses", {})))
        if component_id == "scheduler":
            return assess_scheduler(source)
        if component_id == "limiter":
            return assess_limiter(source)
        if component_id == "bus":
            assessment = assess_bus(source, self._baselines.get("bus"))
            self._baselines["bus"] = assessment.details["snapshot"]
            return assessment
        if component_id == "database":
            stats = dict(source.stats())
            # DB-boundary telemetry errors (the opt-in boundary probe)
            # merge into the pipeline counters: one health view of the
            # store from both instrumentation layers
            requests = TELEMETRY.snapshot().get("requests", {})
            stats["db_errors"] = int(requests.get("errors", 0) or 0)
            assessment = assess_database(stats, self._baselines.get("database"))
            self._baselines["database"] = assessment.details["snapshot"]
            return assessment
        if component_id == "workspace_service":
            signals = await assess_workspace_signals(
                source.signals,
                pending_threshold=self._signal_pending_threshold,
                oldest_after_s=self._signal_stall_s,
            )
            runs = await stalled_runs(source.workspaces, stall_after_s=self._run_stall_s)
            details = dict(signals.details)
            details["stalled_runs"] = [str(run.get("id")) for run in runs]
            if signals.health is HealthState.DEGRADED:
                return Assessment(signals.health, signals.reason, details)
            if runs:
                return Assessment(
                    HealthState.DEGRADED,
                    f"{len(runs)} chain run(s) stalled past {self._run_stall_s:.0f}s",
                    details,
                )
            return Assessment(signals.health, signals.reason, details)
        raise LookupError(f"no adapter for {component_id!r}")

    def _record(
        self,
        component_id: str,
        assessment: Assessment,
        report: dict[str, Any],
        opened: list[Incident],
    ) -> None:
        """Record one assessment: registry transition + incident policy."""
        transition = self._registry.set_health(
            component_id, assessment.health, reason=assessment.reason
        )
        if transition is None:
            return
        report["transitions"].append(
            {
                "component_id": component_id,
                "from": transition.from_state.value,
                "to": transition.to_state.value,
                "reason": transition.reason,
            }
        )
        if transition.to_state in HEALTH_INCIDENT_SEVERITY:
            opened.append(
                Incident(
                    severity=HEALTH_INCIDENT_SEVERITY[transition.to_state],
                    category="health",
                    title=f"{component_id} is {transition.to_state.value}",
                    component_id=component_id,
                    detail=transition.reason,
                    source="overseer:evaluator",
                )
            )

    def _detect_stalls(
        self, assessments: dict[str, Assessment], report: dict[str, Any], opened: list[Incident]
    ) -> None:
        """Stalled-operation conditions: open on appearance, clear with a
        telemetry line, persist nothing for the in-between passes."""
        conditions: dict[tuple[str, str], str] = {}
        scheduler = assessments.get("scheduler")
        if scheduler is not None and (
            scheduler.details.get("oldest_queued_age_s", 0.0) > self._task_stall_s
        ):
            conditions[("task_queue", "")] = (
                f"oldest queued task {scheduler.details['oldest_queued_age_s']:.1f}s old "
                f"(threshold {self._task_stall_s:.0f}s), depth "
                f"{scheduler.details.get('queued', 0)}"
            )
        workspace = assessments.get("workspace_service")
        if workspace is not None:
            pending = workspace.details.get("pending", 0)
            oldest = workspace.details.get("oldest_pending_age_s", 0.0)
            if pending > self._signal_pending_threshold or oldest > self._signal_stall_s:
                conditions[("signals", "")] = (
                    f"{pending} signals pending, oldest {oldest:.1f}s old "
                    f"(thresholds {self._signal_pending_threshold}/"
                    f"{self._signal_stall_s:.0f}s)"
                )
            for run_id in workspace.details.get("stalled_runs", []):
                conditions[("run", str(run_id))] = (
                    f"chain run {run_id} still running past {self._run_stall_s:.0f}s"
                )
        for key, detail in conditions.items():
            if key not in self._stalled:  # new stall -> one incident
                opened.append(
                    Incident(
                        severity=IncidentSeverity.MEDIUM,
                        category="stalled",
                        title=f"stalled operation: {key[0]}",
                        component_id=(
                            "scheduler" if key[0] == "task_queue" else "workspace_service"
                        ),
                        detail=detail,
                        source="overseer:evaluator",
                    )
                )
        for key in self._stalled:
            if key not in conditions:  # cleared -> recovery line
                self._telemetry.record(
                    {
                        "source": "overseer:evaluator",
                        "kind": "stall_cleared",
                        "payload": {"condition": f"{key[0]}:{key[1]}"},
                    }
                )
        report["stalled"] = {f"{key[0]}:{key[1]}": detail for key, detail in conditions.items()}
        self._stalled = conditions

    # ------------------------------------------------------------- worker
    async def start(self) -> asyncio.Task[None]:
        """Start the periodic worker (idempotent; the bootstrap calls it
        after ``scheduler.start()`` — the same slot the cooldown-resync
        loop occupies).

        The BOOT PASS is awaited inline: every source is bound by the
        time the bootstrap reaches here, so the suite's health is fresh
        the moment the worker starts, not one period later. Per-component
        adapter failures are isolated inside the pass; only a broken
        core (the registry) propagates — and that SHOULD fail the boot.
        """
        if self._task is not None and not self._task.done():
            return self._task
        await self.evaluate()
        self._stop_evt = asyncio.Event()
        self._running = True
        self._task = asyncio.get_running_loop().create_task(self._run(), name="overseer-evaluator")
        return self._task

    async def stop(self, timeout: float = 5.0) -> None:
        """Bounded teardown: signal, cancel, join. Idempotent; never
        raises for the worker's own outcome (``asyncio.wait`` reports it
        without re-raising a cancellation into this caller — the
        framework's remaining shutdown steps must still run; only the
        CALLER's own cancellation propagates, naturally, at the join)."""
        self._running = False
        task, self._task = self._task, None
        if task is None:
            return
        if self._stop_evt is not None:
            self._stop_evt.set()
        task.cancel()
        _done, pending = await asyncio.wait({task}, timeout=max(0.0, float(timeout)))
        if pending:
            LOG.warning("overseer evaluator stop join timed out after %.1fs", timeout)
            return
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                LOG.warning("overseer evaluator worker failed: %s: %s", type(exc).__name__, exc)

    async def _run(self) -> None:
        """The periodic loop (cooldown-resync shape: bounded wait on the
        stop event, one pass, never a hot spin, exceptions never fatal).
        The boot pass already ran in :meth:`start` (awaited, so the
        suite's health is fresh the moment the worker starts)."""
        assert self._stop_evt is not None
        while not self._stop_evt.is_set():
            try:
                await asyncio.wait_for(self._stop_evt.wait(), timeout=self._period)
                return
            except TimeoutError:
                pass
            try:
                await self.evaluate()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOG.exception("overseer evaluation pass failed")
