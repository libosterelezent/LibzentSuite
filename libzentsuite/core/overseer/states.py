"""Component health states — the Overseer's assessment vocabulary.

The five states and their meanings come from the design contract
(docs/plans/overseer-future-planned-lifecycle-upgrade.md, domain A);
``HealthState`` is the vocabulary every monitored component shares.

Two rules govern transitions, both deliberate:

* ``UNKNOWN`` is a birth state, never a transition TARGET — a
  component does not become "unassessed"; it becomes ``UNAVAILABLE``.
  (Re-registration resets a component to ``UNKNOWN`` — that is a new
  lifecycle, not a transition.)
* Failure AND recovery are first-class: any state may move to any
  other (``FAILED -> HEALTHY`` is the recovery jump the contract
  demands). A same-state observation is a no-op, not a transition.

Severity order (the dependency-aware assessment's worst-wins rule):
``HEALTHY < DEGRADED < UNAVAILABLE < FAILED``; ``UNKNOWN`` is outside
the order — an unassessed dependency never degrades its dependent.
"""

from __future__ import annotations

from enum import StrEnum

__all__ = [
    "HEALTH_SEVERITY",
    "HealthState",
    "transition_allowed",
]


class HealthState(StrEnum):
    """One monitored component's health (contract domain A)."""

    UNKNOWN = "unknown"
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"


#: severity ladder for dependency-aware assessment (worst wins);
#: UNKNOWN is absent on purpose — see the module docstring.
HEALTH_SEVERITY: dict[HealthState, int] = {
    HealthState.HEALTHY: 0,
    HealthState.DEGRADED: 1,
    HealthState.UNAVAILABLE: 2,
    HealthState.FAILED: 3,
}


def transition_allowed(current: HealthState, target: HealthState) -> bool:
    """True when ``current -> target`` is a legal observation transition.

    Same-state is NOT a transition (callers treat it as a no-op);
    ``UNKNOWN`` is never a target. Everything else is legal: the
    overseer records failures and recoveries in every direction.
    """
    if target is HealthState.UNKNOWN:
        return False
    return current is not target
