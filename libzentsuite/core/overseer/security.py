"""Security monitoring — observation and evaluation, NEVER enforcement.

The contract's domain B: the Overseer observes and classifies
security-relevant signals and persists them as incidents. It must not
(and does not) replace AccessManager, the credential service, or any
gate: no checks are consulted, no decisions influenced — a security
finding is a RECORD, not an action (the design contract's hard rule).

Severity taxonomy (the shared ``IncidentSeverity`` ladder, security
meanings):

* ``info``    — recorded for context only.
* ``low``     — hygiene finding (loose file permissions, a missing
                credential where one is expected).
* ``medium``  — credible security-relevant event (a login rejected for
                a bad token, an account's Discord identity changed
                under it — a token swap).
* ``high``    — strong indicator of misconfiguration or compromise
                (the master key cannot decrypt stored credentials).
* ``critical``— active-compromise class. Nothing classifies into it
                today; the telemetry critical lane and the taxonomy
                slot exist so it never needs a migration.

Classification sources (all read-only):

* ``AccountFailed`` on the bus — classified by the account manager's
  OWN status verdict (``invalid_credential`` / ``missing_credential``):
  the manager already ran the auth-error heuristics, so the monitor
  never re-runs or duplicates them. Timely (bus-driven) and accurate
  (status-driven).
* the periodic identity review (``review_accounts``) — the evaluator
  calls it each pass; an account whose ``user_id`` differs from the
  last-seen baseline is a token-swap observation (in-memory baseline
  since boot: a restart re-baselines, documented limitation).
* the boot security audit (``persist_audit_findings``) — bootstrap's
  permission/decrypt findings persisted as incidents (wired where
  ``_security_audit`` runs today; the finding shape is this module's
  contract with the bootstrap).

Permission denials are NOT classified yet: the command gate refuses
invokers inside the Discord adapter with a debug line and publishes no
bus event (observation seam noted; wiring it is a deliberate future
step, not silent scope creep).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from libzentsuite.core.event_bus import AccountFailed

from .incidents import (
    CRITICAL_SEVERITIES,
    INCIDENT_SEVERITIES,
    Incident,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from libzentsuite.core.account_manager import AccountManager
    from libzentsuite.core.event_bus import Event, EventBus

    from .telemetry import OverseerTelemetry

__all__ = ["SecurityFinding", "SecurityMonitor"]

LOG = logging.getLogger("libzent.overseer")


@dataclass(frozen=True)
class SecurityFinding:
    """One classified security observation, ready to persist."""

    severity: str
    #: dotted aspect: "security.auth", "security.identity", ...
    category: str
    title: str
    detail: str = ""
    account: str = ""
    correlation_ids: tuple[str, ...] = ()

    def as_incident(self) -> Incident:
        """The write-side incident (source marks the security monitor)."""
        return Incident(
            severity=self.severity,
            category=self.category,
            title=self.title,
            account=self.account,
            detail=self.detail,
            correlation_ids=self.correlation_ids,
            source="overseer:security",
        )


def _finding_from_status(name: str, status: str) -> SecurityFinding | None:
    """Account status -> security finding (the manager's OWN verdict is
    the classification authority — see the module docstring)."""
    if status == "invalid_credential":
        return SecurityFinding(
            severity="medium",
            category="security.auth",
            title=f"account {name}: login rejected (invalid credential)",
            detail="the credential was rejected at login — replace the token; "
            "repeated rejections under rotation are worth a second look",
            account=name,
        )
    if status == "missing_credential":
        return SecurityFinding(
            severity="low",
            category="security.config",
            title=f"account {name}: no credential stored",
            detail="fix by storing a credential, not by restarting",
            account=name,
        )
    return None  # ordinary operational failure — the health domain


class SecurityMonitor:
    """Observes security signals; persists findings as incidents."""

    def __init__(
        self,
        incidents: Any,
        telemetry: OverseerTelemetry,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._incidents = incidents
        self._telemetry = telemetry
        self._clock = clock
        self._accounts: Any = None
        #: last-seen Discord user id per account (identity baseline,
        #: in-memory since boot — see the module docstring)
        self._seen_ids: dict[str, int | None] = {}

    # ------------------------------------------------------------- binding
    def bind_accounts(self, manager: AccountManager) -> None:
        """Late-bind the accounts manager (duck-typed; the bootstrap
        binds it once the local exists)."""
        self._accounts = manager

    def subscribe(self, bus: EventBus) -> Callable[[], None]:
        """Subscribe the monitor to the bus (narrow: ``AccountFailed``
        only — the one security-classifiable event today). Returns the
        unsubscribe callable."""
        return bus.subscribe(AccountFailed, self.on_event)

    # ------------------------------------------------------------- intake
    async def on_event(self, event: Event) -> None:
        """Bus handler: classify one event, persist the finding.

        The classification re-reads the account's status (the manager's
        verdict) rather than parsing the error text — the account just
        failed, so the status row IS the classification. Failures are
        logged, never raised into the bus dispatcher.
        """
        name = str(getattr(event, "account", "") or "")
        if not name:
            return
        status = str(getattr(event, "status", "") or "")
        if not status:
            # an event from before the verdict rode it: fall back to a
            # re-read — racy by nature (the account may have moved on),
            # which is exactly why the verdict now rides the event
            if self._accounts is None:
                return
            try:
                statuses = await self._accounts.accounts()
                status = next(
                    (str(row.get("status")) for row in statuses if str(row.get("name")) == name),
                    "",
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # observation must never break dispatch
                LOG.warning(
                    "security classification could not read account %s: %s: %s",
                    name,
                    type(exc).__name__,
                    exc,
                )
                return
        finding = _finding_from_status(name, status)
        if finding is not None:
            await self._persist(finding)

    async def review_accounts(self) -> int:
        """Identity review (the evaluator's periodic call): an account
        whose Discord user id CHANGED since the last look is a token
        swap — a security-sensitive configuration change worth a
        record, not an alarm. Returns findings persisted."""
        if self._accounts is None:
            return 0
        try:
            statuses = await self._accounts.accounts()
        except Exception as exc:
            LOG.warning("security identity review failed: %s: %s", type(exc).__name__, exc)
            return 0
        persisted = 0
        for row in statuses:
            name = str(row.get("name") or "")
            if not name:
                continue
            user_id = row.get("user_id")
            previous = self._seen_ids.get(name, _MISSING)
            if (
                previous is not _MISSING
                and previous is not None
                and user_id is not None
                and user_id != previous
            ):
                persisted += await self._persist(
                    SecurityFinding(
                        severity="medium",
                        category="security.identity",
                        title=f"account {name}: identity changed",
                        detail=f"Discord user id {previous} -> {user_id} — a "
                        "credential swap under the same account name",
                        account=name,
                    )
                )
            if user_id is not None:
                # a transient None (pre-connect, a read glitch) never
                # clobbers a known baseline — or the next real change
                # would go unnoticed
                self._seen_ids[name] = user_id
        return persisted

    async def persist_audit_findings(self, findings: list[dict[str, Any]]) -> int:
        """Persist boot security-audit findings as incidents (the
        bootstrap calls this where ``_security_audit`` runs).

        Finding shape (the bootstrap contract): ``severity`` (the shared
        ladder), ``category`` (e.g. "security.permissions"), ``title``,
        ``detail``, optional ``component_id``/``account``. Returns the
        count persisted; invalid severities are rejected loudly (a
        mis-shaped audit must never boot silently green).
        """
        persisted = 0
        for finding in findings:
            if not isinstance(finding, dict):
                raise ValueError(f"security finding must be a dict, got {finding!r}")
            severity = str(finding.get("severity") or "")
            if severity not in INCIDENT_SEVERITIES:
                raise ValueError(
                    f"security finding severity must be one of "
                    f"{sorted(INCIDENT_SEVERITIES)}, got {severity!r}"
                )
            incident = Incident(
                severity=severity,
                category=str(finding.get("category") or "security.audit"),
                title=str(finding.get("title") or "security audit finding"),
                component_id=str(finding.get("component_id") or ""),
                account=str(finding.get("account") or ""),
                detail=str(finding.get("detail") or ""),
                source="overseer:security:boot",
            )
            try:
                entry = incident.as_dict()
                entry["ts"] = self._clock()
                await self._incidents.add(entry)
            except Exception:
                LOG.exception("could not persist boot security finding %r", incident.title)
                continue
            self._telemetry_entry(incident)
            persisted += 1
        return persisted

    # ----------------------------------------------------------- persist
    async def _persist(self, finding: SecurityFinding) -> int:
        """One finding -> one incident (+ telemetry). Returns 1 when the
        incident landed. Persistence failure is logged, never raised
        (the bus dispatcher must stay healthy); the loss is visible in
        the log, not silently swallowed."""
        incident = finding.as_incident()
        try:
            entry = incident.as_dict()
            entry["ts"] = self._clock()
            await self._incidents.add(entry)
        except Exception:
            LOG.exception("could not persist security finding %r", incident.title)
            return 0
        self._telemetry_entry(incident)
        return 1

    def _telemetry_entry(self, incident: Incident) -> None:
        """High/critical findings ride the never-dropped lane; the rest
        are ordinary records. TelemetryOverflow is LOUD but not fatal —
        the incident row is the durable record, the telemetry row is
        the redundant copy."""
        entry = {
            "source": "overseer:security",
            "kind": incident.category,
            "severity": incident.severity,
            "account": incident.account,
            "payload": {"title": incident.title},
        }
        try:
            if incident.severity in CRITICAL_SEVERITIES:
                self._telemetry.record_critical(entry)
            else:
                self._telemetry.record(entry)
        except Exception as exc:
            LOG.warning(
                "security telemetry record failed (%s: %s) — the incident row "
                "remains the durable record",
                type(exc).__name__,
                exc,
            )


#: sentinel distinguishing "never seen" from "seen as None" (user ids
#: are absent until the first successful connect)
_MISSING = object()
