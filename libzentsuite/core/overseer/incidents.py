"""Incident domain vocabulary — severity, lifecycle, the Incident record.

The structured-incident contract (docs/plans/overseer-future-planned-
lifecycle-upgrade.md, "Incident management"): unique ids, severity and
category, affected component, timestamps, related correlation ids,
evidence references, acknowledgment and resolution states, and an
auditable transition trail.

Three rules, all deliberate:

* EVIDENCE IS REFERENCES, NEVER CONTENT. An incident row points at
  audit/log rows by id ("log:123") — copying evidence content would
  duplicate the trails and drag payloads (potentially sensitive) into
  a second store. The referenced rows age out under their own
  retention; the incident keeps the pointer and says so.
* THE SEVERITY TAXONOMY IS ONE LADDER shared by security findings and
  health incidents (``info < low < medium < high < critical``) so
  surfaces can rank one list. Security classification (which finding
  earns which severity) lives in core/overseer/security.py.
* ACKNOWLEDGE/RESOLVE ARE THE ONLY MUTATIONS. An incident is opened
  once, acknowledged at most once, resolved at most once — every real
  change appends to the transition trail (never rewrites history).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .states import HealthState

__all__ = [
    "INCIDENT_SEVERITIES",
    "Incident",
    "IncidentSeverity",
    "IncidentStatus",
]

#: severity ladder (shared by health incidents and security findings)
INCIDENT_SEVERITY_ORDER: dict[str, int] = {
    "info": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}


class IncidentSeverity:
    """Namespace of severity values (StrEnum is avoided on purpose: the
    values are plain lowercase strings everywhere — SQL rows, JSON —
    and a namespace of constants keeps the ladder explicit)."""

    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


#: every legal severity value (validation + JSON surfaces)
INCIDENT_SEVERITIES: frozenset[str] = frozenset(INCIDENT_SEVERITY_ORDER)

#: severities that must ride the telemetry CRITICAL lane (never dropped)
CRITICAL_SEVERITIES: frozenset[str] = frozenset({IncidentSeverity.HIGH, IncidentSeverity.CRITICAL})


class IncidentStatus:
    """Namespace of incident lifecycle values (open -> acknowledged ->
    resolved; each step at most once — see the module docstring)."""

    OPEN = "open"
    ACKNOWLEDGED = "acknowledged"
    RESOLVED = "resolved"


#: health state -> incident severity (the evaluator's classification):
#: a FAILED component is high (its dependents degrade too), DEGRADED is
#: medium, UNAVAILABLE is medium; HEALTHY/UNKNOWN never open incidents.
HEALTH_INCIDENT_SEVERITY: dict[HealthState, str] = {
    HealthState.FAILED: IncidentSeverity.HIGH,
    HealthState.DEGRADED: IncidentSeverity.MEDIUM,
    HealthState.UNAVAILABLE: IncidentSeverity.MEDIUM,
}


@dataclass(frozen=True)
class Incident:
    """One incident about to be opened (the write-side domain shape).

    The repository allocates the stable id and the timestamps; this
    record carries only what the OPENER knows. ``evidence`` entries are
    references — ``{"kind": "log", "id": 123}`` — never row content.
    """

    severity: str
    #: free-form dotted category, e.g. "health", "security.auth",
    #: "stalled.task"
    category: str
    #: one-line human summary (display; the id is the identifier)
    title: str
    #: the affected component id ("" when not component-scoped)
    component_id: str = ""
    #: the affected account name ("" when not account-scoped)
    account: str = ""
    #: longer human context, bounded by the repository
    detail: str = ""
    #: correlation ids of related operations (data-flow context)
    correlation_ids: tuple[str, ...] = ()
    #: evidence references (ids only — see the module docstring)
    evidence: tuple[dict[str, Any], ...] = ()
    #: who opened it (the transition trail's first actor)
    source: str = "overseer"

    def as_dict(self) -> dict[str, Any]:
        """The JSON-safe shape the repository persists."""
        return {
            "severity": str(self.severity),
            "category": str(self.category),
            "title": str(self.title),
            "component_id": str(self.component_id),
            "account": str(self.account),
            "detail": str(self.detail),
            "correlation_ids": list(self.correlation_ids),
            "evidence": [dict(entry) for entry in self.evidence],
            "source": str(self.source),
        }
