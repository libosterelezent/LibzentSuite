"""Overseer security monitoring tests (phase 3): classification of
auth failures (via the account manager's OWN status verdict), identity
drift across reviews, boot-audit finding persistence, and the
never-enforce guarantee (the monitor writes records; it touches
nothing else).

Deterministic and offline: fakes for the incident store, the telemetry
pipeline, and the accounts manager. A REAL bus exercises the
subscription path.
"""

from __future__ import annotations

import unittest
from typing import Any

from libzentsuite.core.event_bus import AccountFailed, EventBus
from libzentsuite.core.overseer.security import SecurityMonitor


class FakeIncidentRepo:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    async def add(self, entry: dict[str, Any]) -> int:
        self.entries.append(dict(entry))
        return len(self.entries)


class FakeTelemetry:
    def __init__(self) -> None:
        self.ordinary: list[dict[str, Any]] = []
        self.critical: list[dict[str, Any]] = []

    def record(self, entry: dict[str, Any]) -> None:
        self.ordinary.append(dict(entry))

    def record_critical(self, entry: dict[str, Any]) -> None:
        self.critical.append(dict(entry))


class FakeAccounts:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[str] = []

    async def accounts(self) -> list[dict[str, Any]]:
        self.calls.append("accounts")
        return [dict(r) for r in self.rows]


def _row(name: str, status: str, user_id: int | None = None) -> dict[str, Any]:
    return {"name": name, "status": status, "user_id": user_id, "last_error": ""}


class MonitorCase(unittest.IsolatedAsyncioTestCase):
    def _monitor(self) -> tuple[SecurityMonitor, FakeIncidentRepo, FakeTelemetry]:
        incidents = FakeIncidentRepo()
        telemetry = FakeTelemetry()
        monitor = SecurityMonitor(incidents, telemetry, clock=lambda: 2000.0)
        return monitor, incidents, telemetry


class AuthFailureClassificationTests(MonitorCase):
    async def test_invalid_credential_event_persists_a_medium_finding(self) -> None:
        monitor, incidents, telemetry = self._monitor()
        monitor.bind_accounts(FakeAccounts([_row("alpha", "invalid_credential")]))
        await monitor.on_event(AccountFailed(account="alpha", error="bad token"))
        self.assertEqual(len(incidents.entries), 1)
        entry = incidents.entries[0]
        self.assertEqual(entry["severity"], "medium")
        self.assertEqual(entry["category"], "security.auth")
        self.assertEqual(entry["account"], "alpha")
        # medium severity rides the ORDINARY lane
        self.assertEqual(len(telemetry.ordinary), 1)
        self.assertEqual(len(telemetry.critical), 0)

    async def test_missing_credential_event_persists_a_low_finding(self) -> None:
        monitor, incidents, _ = self._monitor()
        monitor.bind_accounts(FakeAccounts([_row("beta", "missing_credential")]))
        await monitor.on_event(AccountFailed(account="beta", error="no token"))
        self.assertEqual(incidents.entries[0]["severity"], "low")
        self.assertEqual(incidents.entries[0]["category"], "security.config")

    async def test_ordinary_failure_is_not_a_security_finding(self) -> None:
        monitor, incidents, telemetry = self._monitor()
        monitor.bind_accounts(FakeAccounts([_row("gamma", "failed")]))
        await monitor.on_event(AccountFailed(account="gamma", error="network"))
        self.assertEqual(incidents.entries, [])
        self.assertEqual(telemetry.ordinary, [])
        self.assertEqual(telemetry.critical, [])

    async def test_unbound_manager_and_unnamed_events_are_ignored(self) -> None:
        monitor, incidents, _ = self._monitor()
        await monitor.on_event(AccountFailed(account="alpha", error="x"))
        monitor.bind_accounts(FakeAccounts([_row("alpha", "running")]))
        await monitor.on_event(AccountFailed(account="", error="x"))
        self.assertEqual(incidents.entries, [])

    async def test_classification_failure_never_breaks_dispatch(self) -> None:
        class ExplodingAccounts:
            async def accounts(self) -> list[dict[str, Any]]:
                raise RuntimeError("status page down")

        monitor, incidents, _ = self._monitor()
        monitor.bind_accounts(ExplodingAccounts())
        await monitor.on_event(AccountFailed(account="alpha", error="x"))  # must not raise
        self.assertEqual(incidents.entries, [])

    async def test_bus_subscription_classifies_real_events(self) -> None:
        bus = EventBus()
        monitor, incidents, _ = self._monitor()
        monitor.bind_accounts(FakeAccounts([_row("alpha", "invalid_credential")]))
        monitor.subscribe(bus)
        bus.publish_nowait(AccountFailed(account="alpha", error="bad token?"))
        await bus.drain(timeout=1.0)
        self.assertEqual(len(incidents.entries), 1)


class IdentityReviewTests(MonitorCase):
    async def test_identity_change_persists_a_medium_finding(self) -> None:
        monitor, incidents, _ = self._monitor()
        accounts = FakeAccounts([_row("alpha", "running", user_id=111)])
        monitor.bind_accounts(accounts)
        self.assertEqual(await monitor.review_accounts(), 0)  # baseline
        accounts.rows = [_row("alpha", "running", user_id=222)]
        self.assertEqual(await monitor.review_accounts(), 1)
        self.assertEqual(incidents.entries[0]["category"], "security.identity")
        self.assertIn("111", incidents.entries[0]["detail"])
        self.assertIn("222", incidents.entries[0]["detail"])

    async def test_stable_identity_persists_nothing(self) -> None:
        monitor, incidents, _ = self._monitor()
        monitor.bind_accounts(FakeAccounts([_row("alpha", "running", user_id=111)]))
        await monitor.review_accounts()
        self.assertEqual(await monitor.review_accounts(), 0)
        self.assertEqual(incidents.entries, [])

    async def test_first_seen_none_then_id_is_not_a_change(self) -> None:
        """user_id is absent until the first connect: None -> 111 is a
        baseline, not a drift."""
        monitor, incidents, _ = self._monitor()
        accounts = FakeAccounts([_row("alpha", "connecting")])
        monitor.bind_accounts(accounts)
        await monitor.review_accounts()
        accounts.rows = [_row("alpha", "running", user_id=111)]
        self.assertEqual(await monitor.review_accounts(), 0)
        self.assertEqual(incidents.entries, [])

    async def test_unbound_manager_reviews_nothing(self) -> None:
        monitor, _incidents, _ = self._monitor()
        self.assertEqual(await monitor.review_accounts(), 0)


class BootAuditTests(MonitorCase):
    async def test_findings_persist_with_the_boot_source(self) -> None:
        monitor, incidents, telemetry = self._monitor()
        count = await monitor.persist_audit_findings(
            [
                {
                    "severity": "low",
                    "category": "security.permissions",
                    "title": "loose permissions on state/libzent.db",
                    "detail": "0644 — chmod 600 recommended",
                },
                {
                    "severity": "high",
                    "category": "security.keys",
                    "title": "decrypt canary failed",
                    "detail": "master key does not match stored ciphertext",
                    "component_id": "database",
                },
            ]
        )
        self.assertEqual(count, 2)
        self.assertEqual(incidents.entries[0]["source"], "overseer:security:boot")
        # the HIGH finding rides the never-dropped lane
        self.assertEqual(len(telemetry.critical), 1)
        self.assertEqual(telemetry.critical[0]["severity"], "high")

    async def test_invalid_severities_are_rejected_loudly(self) -> None:
        monitor, _incidents, _ = self._monitor()
        with self.assertRaises(ValueError):
            await monitor.persist_audit_findings(
                [{"severity": "severe", "category": "x", "title": "t"}]
            )
        with self.assertRaises(ValueError):
            await monitor.persist_audit_findings(["not a dict"])  # type: ignore[list-item]

    async def test_empty_findings_persist_nothing(self) -> None:
        monitor, incidents, _ = self._monitor()
        self.assertEqual(await monitor.persist_audit_findings([]), 0)
        self.assertEqual(incidents.entries, [])


class ReviewRoundTests(MonitorCase):
    """The CodeRabbit round: the verdict rides the event (a recovered
    account still records its auth failure), and a transient identity
    blank never clobbers the drift baseline."""

    async def test_the_events_verdict_outranks_a_stale_reread(self) -> None:
        monitor, incidents, _ = self._monitor()
        # a re-read would say "running" — the account recovered first
        monitor.bind_accounts(FakeAccounts([{"name": "a", "status": "running"}]))
        await monitor.on_event(
            AccountFailed(account="a", error="login rejected", status="invalid_credential")
        )
        auths = [e for e in incidents.entries if e["category"] == "security.auth"]
        self.assertEqual(len(auths), 1)
        self.assertIn("invalid credential", auths[0]["title"].lower())

    async def test_an_event_without_a_verdict_falls_back_to_the_reread(self) -> None:
        monitor, incidents, _ = self._monitor()
        monitor.bind_accounts(FakeAccounts([{"name": "a", "status": "missing_credential"}]))
        await monitor.on_event(AccountFailed(account="a", error="no token"))  # pre-verdict event
        self.assertEqual([e["category"] for e in incidents.entries], ["security.config"])

    async def test_identity_drift_survives_a_transient_blank(self) -> None:
        monitor, incidents, _ = self._monitor()
        monitor.bind_accounts(FakeAccounts([{"name": "a", "user_id": 101}]))
        await monitor.review_accounts()  # baseline 101
        monitor.bind_accounts(FakeAccounts([{"name": "a", "user_id": None}]))  # a read glitch
        await monitor.review_accounts()
        monitor.bind_accounts(FakeAccounts([{"name": "a", "user_id": 202}]))  # the swap
        await monitor.review_accounts()
        drifts = [e for e in incidents.entries if e["category"] == "security.identity"]
        self.assertEqual(len(drifts), 1)
        self.assertIn("101 -> 202", drifts[0]["detail"])


if __name__ == "__main__":
    unittest.main()
