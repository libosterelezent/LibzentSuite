"""The Overseer — core monitoring infrastructure.

Ships per docs/plans/overseer-future-planned-lifecycle-upgrade.md: the
component registry and health states first (the foundation), then
incidents + telemetry persistence, evaluation + security monitoring,
and finally the bootstrap/ControlAPI integration (the Overseer
composite in service.py). Task execution and chain execution are
EXPLICIT EXCLUSIONS — the Task Runtime (its own contract) registers
here as a component later.
"""

from .adapters import SUPERVISOR_DEATH_MARKER, Assessment
from .evaluator import MONITORED_COMPONENTS, HealthEvaluator
from .incidents import (
    CRITICAL_SEVERITIES,
    HEALTH_INCIDENT_SEVERITY,
    INCIDENT_SEVERITIES,
    Incident,
    IncidentSeverity,
    IncidentStatus,
)
from .registry import (
    ComponentRecord,
    ComponentRegistry,
    ComponentStatus,
    HealthTransition,
)
from .security import SecurityFinding, SecurityMonitor
from .states import HEALTH_SEVERITY, HealthState, transition_allowed
from .telemetry import CRITICAL_LANE_CAP, LOSS_MARKER_KIND, OverseerTelemetry

__all__ = [
    "CRITICAL_LANE_CAP",
    "CRITICAL_SEVERITIES",
    "HEALTH_INCIDENT_SEVERITY",
    "HEALTH_SEVERITY",
    "INCIDENT_SEVERITIES",
    "LOSS_MARKER_KIND",
    "MONITORED_COMPONENTS",
    "SUPERVISOR_DEATH_MARKER",
    "Assessment",
    "ComponentRecord",
    "ComponentRegistry",
    "ComponentStatus",
    "HealthEvaluator",
    "HealthState",
    "HealthTransition",
    "Incident",
    "IncidentSeverity",
    "IncidentStatus",
    "OverseerTelemetry",
    "SecurityFinding",
    "SecurityMonitor",
    "transition_allowed",
]
