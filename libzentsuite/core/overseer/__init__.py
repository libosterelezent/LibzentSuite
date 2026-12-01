"""The Overseer — core monitoring infrastructure (in construction).

Ships per docs/plans/overseer-future-planned-lifecycle-upgrade.md:
the component registry and health states first (the foundation),
then incidents + telemetry persistence, evaluation + security
monitoring, and finally the bootstrap/ControlAPI integration. Task
execution and chain execution are EXPLICIT EXCLUSIONS — the Task
Runtime (its own contract) registers here as a component later.
"""

from .registry import (
    ComponentRecord,
    ComponentRegistry,
    ComponentStatus,
    HealthTransition,
)
from .states import HEALTH_SEVERITY, HealthState, transition_allowed

__all__ = [
    "HEALTH_SEVERITY",
    "ComponentRecord",
    "ComponentRegistry",
    "ComponentStatus",
    "HealthState",
    "HealthTransition",
    "transition_allowed",
]
