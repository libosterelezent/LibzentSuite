"""The Overseer composite — one object the bootstrap wires and owns.

Composition (registry + evaluator + telemetry + security monitor), the
lifecycle the composition root drives, and the two bus seams:

* the REGISTRY's transition listener publishes :class:`ComponentHealthChanged`
  on the bus AND records the transition in telemetry — so every health
  change is both a live event (interfaces, the future Task Runtime) and
  a persisted line in the health narrative;
* the SECURITY MONITOR subscribes to ``AccountFailed`` (its only
  classifiable event today — see security.py).

Wiring contract with the bootstrap (the map's seams, in order):

1. construct AFTER ``bus = EventBus()`` (subscribes before any manager
   exists — the Overseer observes the full boot narrative). The
   constructor performs NO I/O;
2. ``await start_persistence()`` once the database is connected (the
   telemetry drains arm; records queued earlier persist on start);
3. ``bind()`` each component's source as the bootstrap local appears
   (the sender-box precedent — late binding, sources resolved at
   evaluation time);
4. ``await start_worker()`` after ``scheduler.start()`` (the
   cooldown-resync slot); ``aclose()`` is the rollback/teardown entry
   the cleanups list and Framework.shutdown call.

Shutdown split (the Framework's ordered steps): ``stop_worker()`` runs
AFTER the bus tail drain (the worker keeps observing shutdown events)
and BEFORE log persistence; ``stop_telemetry()`` runs in the
log/audit persistence block, strictly BEFORE database close.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from libzentsuite.core.event_bus import ComponentHealthChanged, EventBus

from .evaluator import HealthEvaluator
from .registry import ComponentRegistry, HealthTransition
from .security import SecurityMonitor
from .states import HEALTH_SEVERITY, HealthState
from .telemetry import OverseerTelemetry

if TYPE_CHECKING:
    from collections.abc import Callable

    from libzentsuite.database.db import Database

__all__ = ["Overseer"]

LOG = logging.getLogger("libzent.overseer")


class Overseer:
    """The monitoring service the bootstrap constructs and owns."""

    def __init__(
        self,
        database: Database,
        bus: EventBus,
        *,
        clock: Callable[[], float] | None = None,
        period: float = 30.0,
    ) -> None:
        clock_fn = clock if clock is not None else time.time
        self._database = database
        self._bus = bus
        self._telemetry = OverseerTelemetry(clock=clock_fn)
        self._registry = ComponentRegistry()
        self.security = SecurityMonitor(database.incidents, self._telemetry, clock=clock_fn)
        self._evaluator = HealthEvaluator(
            self._registry,
            database.incidents,
            self._telemetry,
            clock=clock_fn,
            period=period,
            # the identity review rides the periodic pass — without a
            # caller it would never run (the review's own docstring says
            # "the evaluator's periodic call"; this is that call)
            security_review=self.security.review_accounts,
        )
        self._unsubscribe: Callable[[], None] | None = None
        self._telemetry_started = False
        # the transition listener: publish on the bus + persist the line
        self._registry.set_transition_listener(self._on_health_transition)
        # the monitor subscribes NOW — before any manager exists, so a
        # boot-time AccountFailed is observed
        self._unsubscribe = self.security.subscribe(bus)

    # ------------------------------------------------------------- parts
    @property
    def registry(self) -> ComponentRegistry:
        """The component roster (id-first, dependency-aware)."""
        return self._registry

    @property
    def telemetry(self) -> OverseerTelemetry:
        """The two-lane telemetry pipeline."""
        return self._telemetry

    @property
    def evaluator(self) -> HealthEvaluator:
        """The periodic evaluation worker."""
        return self._evaluator

    # ------------------------------------------------------------- wiring
    def bind(self, component_id: str, source: Any) -> None:
        """Late-bind one monitored component's source (see the
        evaluator's binding contract)."""
        self._evaluator.bind(component_id, source)

    def bind_accounts(self, manager: Any) -> None:
        """Bind the accounts manager to BOTH the evaluator's adapter and
        the security monitor's classification source."""
        self._evaluator.bind("account_manager", manager)
        self.security.bind_accounts(manager)

    # ----------------------------------------------------------- lifecycle
    async def start_persistence(self) -> None:
        """Arm the telemetry drains (idempotent). Call once the database
        is connected; records accepted earlier persist on start."""
        if self._telemetry_started:
            return
        await self._telemetry.start(self._database.overseer_telemetry)
        # the flag flips ONLY on success: a failed start must be
        # retryable, never remembered as armed
        self._telemetry_started = True

    async def start_worker(self) -> None:
        """Start the periodic evaluation worker (idempotent; the
        bootstrap calls it after ``scheduler.start()``)."""
        await self._evaluator.start()

    async def stop_worker(self) -> None:
        """Stop the evaluation worker + the monitor's bus consumption,
        then drain the deferred incidents (the Framework's post-tail-
        drain step — before log/audit persistence and database close:
        the drain is the last writer a queued incident ever sees)."""
        unsubscribe, self._unsubscribe = self._unsubscribe, None
        if unsubscribe is not None:
            unsubscribe()
        await self._evaluator.stop()

    def abandon_deferred_incidents(self, why: str) -> None:
        """Abandon the deferred incidents with the explicit loss report
        (synchronous — the Framework calls it inside a cancellation
        handler, when a cancelled worker step leaves teardown
        continuing toward database close)."""
        self._evaluator.abandon_deferred(why)

    async def stop_telemetry(self) -> None:
        """Stop the telemetry drains, bounded (the Framework's
        persistence-block step, strictly before database close)."""
        if not self._telemetry_started:
            # never armed (a boot rolled back before start_persistence):
            # any queued critical records have no writer — count them
            # visibly instead of dropping them silently
            self._telemetry.count_unwritten()
            return
        await self._telemetry.stop()
        # the flag flips ONLY on return. While the drain is pending the
        # pipeline still counts as armed, so a second call waits its
        # turn behind the drain (the flush lock) instead of taking the
        # never-armed branch and clearing the critical queue under the
        # drain that still holds a batch from it. A cancelled or failed
        # drain leaves the flag set: a later call retries the teardown.
        self._telemetry_started = False

    async def aclose(self) -> None:
        """Full teardown (the build-rollback cleanups entry): worker,
        bus consumption, then telemetry — bounded, idempotent. An
        interrupted worker step ABANDONS the deferred incidents first
        (the caller's cleanup loop continues to database close, and a
        re-queue there would be a silent loss — the same treatment the
        Framework's worker step gives them), and the telemetry teardown
        runs even then, so the loss record rides the still-armed
        lanes before the database closes."""
        try:
            await self.stop_worker()
        except (asyncio.CancelledError, KeyboardInterrupt):
            self.abandon_deferred_incidents("rollback continued after a cancelled worker step")
            raise
        finally:
            await self.stop_telemetry()

    # ----------------------------------------------------------- surfaces
    async def status(self) -> dict[str, Any]:
        """The suite health summary (the ControlAPI's overseer_status
        view): worst effective health, per-state counts, the worker's
        pulse, incident tallies, and telemetry loss counters."""
        statuses = self._registry.statuses()
        counts: dict[str, int] = {state.value: 0 for state in HealthState}
        for status in statuses:
            counts[status.effective.value] += 1
        worst = HealthState.UNKNOWN
        for status in statuses:
            if status.effective is HealthState.UNKNOWN:
                continue
            if worst is HealthState.UNKNOWN or (
                HEALTH_SEVERITY[status.effective] > HEALTH_SEVERITY[worst]
            ):
                worst = status.effective
        # degrade like health_line() does (audit m5, 2026-12-10): the
        # FULL status surface must not fail outright on a transient
        # incidents-repo hiccup its cheaper sibling survives — the
        # registry view stands, the incidents field reads None
        incidents: dict[str, Any] | None = None
        try:
            incidents = await self._database.incidents.counts()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning("status could not read incident counts: %s: %s", type(exc).__name__, exc)
        return {
            "health": worst.value,
            "components": len(statuses),
            "by_state": counts,
            "worker_running": self._evaluator.running,
            "evaluations": self._evaluator.evaluations,
            "last_report": self._evaluator.last_report,
            "incidents": incidents,
            "telemetry": self._telemetry.stats(),
        }

    async def health_line(self) -> dict[str, Any]:
        """The one-line suite health for ControlAPI.status(): worst
        effective state + component count + open-incident tally (the
        cheap version of :meth:`status` — registry-only plus one
        counts() query). The tally reads ``None`` when it could not be
        read: unknown is never reported as a measured zero."""
        statuses = self._registry.statuses()
        worst = HealthState.UNKNOWN
        for status in statuses:
            if status.effective is HealthState.UNKNOWN:
                continue
            if worst is HealthState.UNKNOWN or (
                HEALTH_SEVERITY[status.effective] > HEALTH_SEVERITY[worst]
            ):
                worst = status.effective
        tally: int | None = None
        try:
            counts = await self._database.incidents.counts()
            tally = counts.get("open", 0) + counts.get("acknowledged", 0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # the overview must never die because monitoring hiccuped:
            # the health line degrades to "incident tally unknown" —
            # None, never a measured-looking zero
            LOG.warning(
                "health line could not read incident counts: %s: %s",
                type(exc).__name__,
                exc,
            )
        return {
            "health": worst.value,
            "components": len(statuses),
            "incidents_open": tally,
        }

    async def incidents(
        self,
        limit: int = 100,
        *,
        status: str | None = None,
        severity: str | None = None,
        component_id: str | None = None,
        category: str | None = None,
        account: str | None = None,
    ) -> list[dict[str, Any]]:
        """Filtered incident list (the repository's tail ordering)."""
        return await self._database.incidents.recent(
            limit,
            status=status,
            severity=severity,
            component_id=component_id,
            category=category,
            account=account,
        )

    async def incident_ack(
        self, incident_id: int, *, actor: str = "", note: str = ""
    ) -> dict[str, Any]:
        """Acknowledge one incident (idempotent; see the repository)."""
        return await self._database.incidents.acknowledge(incident_id, actor=actor, note=note)

    async def incident_resolve(
        self, incident_id: int, *, actor: str = "", note: str = ""
    ) -> dict[str, Any]:
        """Resolve one incident (idempotent; the note records how)."""
        return await self._database.incidents.resolve(incident_id, actor=actor, note=note)

    def components(self) -> list[dict[str, Any]]:
        """The registry's component statuses (JSON-safe)."""
        return [
            {
                "component_id": status.component_id,
                "name": status.name,
                "kind": status.kind,
                "health": status.health.value,
                "effective": status.effective.value,
                "reason": status.reason,
                "dependencies": list(status.dependencies),
                "unresolved_dependencies": list(status.unresolved_dependencies),
            }
            for status in self._registry.statuses()
        ]

    async def record_security_findings(self, findings: list[dict[str, Any]]) -> int:
        """Persist boot security-audit findings (the bootstrap calls this
        where ``_security_audit`` runs today)."""
        return await self.security.persist_audit_findings(findings)

    # -------------------------------------------------------------- seams
    def _on_health_transition(self, transition: HealthTransition) -> None:
        """The registry's single listener slot: publish on the bus +
        record the persisted health line. Errors here are isolated by
        the registry; the telemetry lanes never raise."""
        try:
            self._bus.publish_nowait(
                ComponentHealthChanged(
                    component_id=transition.component_id,
                    from_state=transition.from_state.value,
                    to_state=transition.to_state.value,
                    reason=transition.reason,
                )
            )
        except Exception:
            # no running loop / bus failure: the transition is still
            # recorded in the registry — publishing is best-effort
            LOG.debug("health transition publish failed", exc_info=True)
        self._telemetry.record(
            {
                "source": "overseer:registry",
                "kind": "health_transition",
                "payload": {
                    "component_id": transition.component_id,
                    "from": transition.from_state.value,
                    "to": transition.to_state.value,
                    "reason": transition.reason,
                },
            }
        )
