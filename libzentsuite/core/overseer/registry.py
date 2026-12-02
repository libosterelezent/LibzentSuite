"""ComponentRegistry — the Overseer's roster of monitored components.

Births inside the identifier principle (architecture contract §7):
components register by STABLE ID; ``name`` is display cosmetics.
The registry is the contract's "component registration and
availability" surface (domain A) and the future Task Runtime's
registration point.

Design rules (from the contract + the implementation map):

* SINGLE EVENT LOOP — no locks; like every core service, the registry
  is loop-confined (the tree's pinned constraint).
* REGISTRATION is a lifecycle operation: duplicate ids are rejected,
  deregistration is idempotent, dependencies may forward-reference
  (boot order is not dependency order) and unresolved dependencies
  are SURFACED in the status view, never guessed at.
* STATE TRANSITIONS are the overseer's alone to record (the lifecycle
  authority rule): ``set_health`` validates the transition, treats
  same-state observations as no-ops, and never allows a transition
  TARGET of UNKNOWN (unassessed is a birth state, not a verdict).
* DEPENDENCY-AWARE ASSESSMENT is worst-wins: a component's effective
  health is the most severe state among its own and its REGISTERED
  dependencies' effective states; UNKNOWN dependencies are skipped
  (an unassessed dependency never degrades its dependent).
* THE TRANSITION LISTENER is a single slot the bootstrap will wire to
  the event bus; listener errors are isolated (a broken publisher
  must never break the registry — the monitoring-failure-isolation
  rule).
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .states import HEALTH_SEVERITY, HealthState

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "ComponentRecord",
    "ComponentRegistry",
    "ComponentStatus",
    "HealthTransition",
]

LOG = logging.getLogger("libzent.overseer")

#: id shape: lowercase snake (component ids like "account_manager",
#: "task_scheduler" — stable machine identifiers, never display text)
_ID_ALLOWED = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


@dataclass(frozen=True)
class ComponentRecord:
    """What a component IS (immutable registration facts)."""

    component_id: str
    #: display cosmetics — surfaces show this, keys never use it
    name: str
    #: coarse category ("manager", "service", "adapter", "runtime"...)
    kind: str = ""
    #: ids of components this one depends on (forward references OK)
    dependencies: tuple[str, ...] = ()
    registered_at: float = field(default_factory=time.time)


@dataclass(frozen=True)
class HealthTransition:
    """One recorded health change (the observable outcome)."""

    component_id: str
    from_state: HealthState
    to_state: HealthState
    reason: str
    at: float


@dataclass(frozen=True)
class ComponentStatus:
    """The read-side view of one registered component."""

    component_id: str
    name: str
    kind: str
    health: HealthState
    reason: str
    #: the effective (dependency-aware) assessment
    effective: HealthState
    dependencies: tuple[str, ...]
    #: declared dependencies that are not (yet) registered
    unresolved_dependencies: tuple[str, ...]


class ComponentRegistry:
    """The component roster: registration, health, assessment.

    Loop-confined; no locks. The registry never starts tasks, never
    touches the bus (the transition listener is the wiring seam), and
    never mutates the components it observes.
    """

    def __init__(self) -> None:
        self._records: dict[str, ComponentRecord] = {}
        self._health: dict[str, HealthState] = {}
        self._reasons: dict[str, str] = {}
        self._since: dict[str, float] = {}
        #: single transition-listener slot (the bus publisher seam);
        #: errors are isolated per call
        self._listener: Callable[[HealthTransition], None] | None = None

    # ------------------------------------------------------- registration
    def register(
        self,
        component_id: str,
        *,
        name: str = "",
        kind: str = "",
        dependencies: tuple[str, ...] | list[str] = (),
    ) -> ComponentRecord:
        """Register one component; duplicate ids are rejected loudly.

        ``name`` defaults to the id (display cosmetics may be added by
        any surface). Dependencies may reference components registered
        later — boot order is not dependency order.
        """
        if not isinstance(component_id, str) or not _ID_ALLOWED.fullmatch(component_id):
            raise ValueError(
                f"component id must match {_ID_ALLOWED.pattern!r}, got {component_id!r}"
            )
        deps = tuple(dependencies)
        for dep in deps:
            if not isinstance(dep, str) or not _ID_ALLOWED.fullmatch(dep):
                raise ValueError(f"dependency id must be a component id, got {dep!r}")
        if component_id in self._records:
            raise ValueError(
                f"component {component_id!r} is already registered "
                "(deregister it first — silent replacement would mask a wiring bug)"
            )
        record = ComponentRecord(
            component_id=component_id,
            name=name or component_id,
            kind=str(kind),
            dependencies=deps,
        )
        self._records[component_id] = record
        self._health[component_id] = HealthState.UNKNOWN
        self._reasons[component_id] = "registered, never assessed"
        self._since[component_id] = record.registered_at
        return record

    def deregister(self, component_id: str) -> bool:
        """Drop a component (True when it existed); dependents keep
        their declarations — the dependency simply becomes unresolved."""
        existed = self._records.pop(component_id, None) is not None
        self._health.pop(component_id, None)
        self._reasons.pop(component_id, None)
        self._since.pop(component_id, None)
        return existed

    # ------------------------------------------------------------- health
    def set_health(
        self, component_id: str, health: HealthState, *, reason: str = ""
    ) -> HealthTransition | None:
        """Record one health observation.

        Returns the transition (and fires the listener), or ``None``
        when the observation is a same-state no-op. Raises for unknown
        components and illegal transitions (a target of ``UNKNOWN`` —
        unassessed is a birth state, not a verdict).
        """
        if component_id not in self._records:
            raise ValueError(f"unknown component {component_id!r}")
        if not isinstance(health, HealthState):
            raise ValueError(f"health must be a HealthState, got {health!r}")
        if health is HealthState.UNKNOWN:
            raise ValueError(
                f"illegal transition to UNKNOWN for {component_id!r} "
                "(unassessed is a birth state, not a verdict)"
            )
        current = self._health[component_id]
        if health is current:
            # same-state observation: no transition, no event — but the
            # verdict text REFRESHES, so a held state never keeps showing
            # the reason from the pass that first set it (the real-time
            # audit caught "0 accounts up" and "baseline pass" frozen
            # for the whole run while later passes computed real verdicts)
            if reason and str(reason) != self._reasons[component_id]:
                self._reasons[component_id] = str(reason)
            return None
        transition = HealthTransition(
            component_id=component_id,
            from_state=current,
            to_state=health,
            reason=str(reason),
            at=time.time(),
        )
        self._health[component_id] = health
        self._reasons[component_id] = str(reason)
        self._since[component_id] = transition.at
        self._fire_listener(transition)
        return transition

    def health(self, component_id: str) -> HealthState:
        """The component's OWN state (not dependency-aware)."""
        self._require(component_id)
        return self._health[component_id]

    # --------------------------------------------------------- assessment
    def assess(self, component_id: str) -> HealthState:
        """Dependency-aware effective health (worst wins).

        The component is at least as unhealthy as its most severe
        REGISTERED dependency; UNKNOWN dependencies are skipped — an
        unassessed dependency never degrades its dependent. Cycles
        resolve defensively: a component already being assessed
        contributes its OWN state (not its partial assessment).
        """
        self._require(component_id)
        return self._assess(component_id, _visiting=set())

    def _assess(self, component_id: str, _visiting: set[str]) -> HealthState:
        own = self._health[component_id]
        worst = own
        for dep in self._records[component_id].dependencies:
            if dep not in self._records or dep in _visiting:
                continue
            _visiting.add(dep)
            dep_effective = self._assess(dep, _visiting)
            _visiting.discard(dep)
            if dep_effective is HealthState.UNKNOWN:
                continue  # unassessed dependencies never degrade dependents
            if worst is HealthState.UNKNOWN or (
                HEALTH_SEVERITY[dep_effective] > HEALTH_SEVERITY[worst]
            ):
                worst = dep_effective
        return worst

    # ------------------------------------------------------------- views
    def status(self, component_id: str) -> ComponentStatus:
        """The full view of one component (own + effective health)."""
        self._require(component_id)
        record = self._records[component_id]
        return ComponentStatus(
            component_id=record.component_id,
            name=record.name,
            kind=record.kind,
            health=self._health[component_id],
            reason=self._reasons[component_id],
            effective=self.assess(record.component_id),
            dependencies=record.dependencies,
            unresolved_dependencies=tuple(
                dep for dep in record.dependencies if dep not in self._records
            ),
        )

    def statuses(self) -> tuple[ComponentStatus, ...]:
        """Every component's view, id-sorted."""
        return tuple(self.status(cid) for cid in sorted(self._records))

    def component_ids(self) -> tuple[str, ...]:
        """Registered ids (sorted)."""
        return tuple(sorted(self._records))

    # ----------------------------------------------------------- listener
    def set_transition_listener(self, listener: Callable[[HealthTransition], None] | None) -> None:
        """Set the single transition-listener slot (the bus seam)."""
        self._listener = listener

    def _fire_listener(self, transition: HealthTransition) -> None:
        listener = self._listener
        if listener is None:
            return
        try:
            listener(transition)
        except Exception:
            # isolation by contract: a broken publisher must never
            # break the registry
            LOG.exception("transition listener failed on %s", transition.component_id)

    # ------------------------------------------------------------ helpers
    def _require(self, component_id: str) -> None:
        if component_id not in self._records:
            raise ValueError(f"unknown component {component_id!r}")

    def __repr__(self) -> str:
        return f"<ComponentRegistry components={len(self._records)}>"
