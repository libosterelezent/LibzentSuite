"""Overseer incidents persistence tests (phase 2, migration v18).

Covers the incident contract end-to-end over a disposable file
database: round-trip shape (ids stable across restart, JSON columns
decoded), the auditable transition trail (append-only, idempotent
duplicates, illegal next states rejected loudly), filters + tail
ordering, keep-newest retention with the orphaned-transition sweep,
and all-or-nothing batch opens. NEVER touches the real ``state/``
directory.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from libzentsuite.core.errors import DatabaseError
from libzentsuite.core.overseer.incidents import Incident
from libzentsuite.database.db import Database


def _incident(**overrides: Any) -> dict[str, Any]:
    """The canonical write-side entry (Incident.as_dict() shape)."""
    base = Incident(
        severity="medium",
        category="health",
        title="scheduler degraded",
        component_id="task_scheduler",
        account="alpha",
        detail="pressure CRITICAL for 2 minutes",
        correlation_ids=("corr-1", "corr-2"),
        evidence=({"kind": "log", "id": 12},),
        source="overseer:evaluator",
    ).as_dict()
    base.update(overrides)
    return base


class _DbCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ovs-inc-")
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "incidents.db")

    async def asyncSetUp(self) -> None:
        self.db = Database(self.path)
        await self.db.connect()
        self.addCleanup(self._close)

    async def _close(self) -> None:
        await self.db.close()

    async def _reopen(self) -> Database:
        """A FRESH Database over the same file (restart survival)."""
        await self.db.close()
        self.db = Database(self.path)
        await self.db.connect()
        return self.db


class IncidentRoundTripTests(_DbCase):
    async def test_add_returns_stable_id_and_get_decodes_shape(self) -> None:
        incident_id = await self.db.incidents.add(_incident(ts=1000.0))
        row = await self.db.incidents.get(incident_id)
        assert row is not None
        self.assertEqual(row["id"], incident_id)
        self.assertEqual(row["severity"], "medium")
        self.assertEqual(row["category"], "health")
        self.assertEqual(row["component_id"], "task_scheduler")
        self.assertEqual(row["account"], "alpha")
        self.assertEqual(row["correlation_ids"], ["corr-1", "corr-2"])
        self.assertEqual(row["evidence"], [{"kind": "log", "id": 12}])
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["opened_at"], 1000.0)

    async def test_opened_transition_is_appended_at_birth(self) -> None:
        incident_id = await self.db.incidents.add(_incident())
        trail = await self.db.incidents.transitions(incident_id)
        self.assertEqual([t["kind"] for t in trail], ["opened"])
        self.assertEqual(trail[0]["actor"], "overseer:evaluator")

    async def test_invalid_entries_are_rejected_loudly(self) -> None:
        for bad in (
            _incident(severity="huge"),
            _incident(category=""),
            _incident(title=""),
            "not a dict",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(DatabaseError):
                    await self.db.incidents.add(bad)  # type: ignore[arg-type]

    async def test_evidence_is_capped_and_must_be_serializable(self) -> None:
        entry = _incident(evidence=[{"kind": "log", "id": i} for i in range(100)])
        incident_id = await self.db.incidents.add(entry)
        row = await self.db.incidents.get(incident_id)
        assert row is not None
        self.assertEqual(len(row["evidence"]), 64)
        with self.assertRaises(DatabaseError):
            await self.db.incidents.add(_incident(evidence=[{"m": object()}]))

    async def test_unknown_id_reads_are_none(self) -> None:
        self.assertIsNone(await self.db.incidents.get(999))
        self.assertEqual(await self.db.incidents.transitions(999), [])

    async def test_an_entry_carried_id_is_ignored_not_preserved(self) -> None:
        """Ids are database-assigned (the AUTOINCREMENT rowid): a carried
        "id" is an unknown key like any other, and a repeated submission
        opens a second incident, never a collision."""
        first = await self.db.incidents.add(_incident(id=42))
        second = await self.db.incidents.add(_incident(id=42))
        self.assertNotEqual(first, 42)
        self.assertEqual(second, first + 1)
        self.assertIsNone(await self.db.incidents.get(42))
        self.assertIsNotNone(await self.db.incidents.get(first))


class IncidentTransitionTests(_DbCase):
    async def test_acknowledge_appends_auditable_transition(self) -> None:
        incident_id = await self.db.incidents.add(_incident())
        row = await self.db.incidents.acknowledge(incident_id, actor="cli", note="seen")
        self.assertEqual(row["status"], "acknowledged")
        self.assertEqual(row["acknowledged_by"], "cli")
        trail = await self.db.incidents.transitions(incident_id)
        self.assertEqual([t["kind"] for t in trail], ["opened", "acknowledged"])
        self.assertEqual(trail[-1]["note"], "seen")

    async def test_duplicate_ack_is_idempotent(self) -> None:
        incident_id = await self.db.incidents.add(_incident())
        first = await self.db.incidents.acknowledge(incident_id, actor="cli")
        second = await self.db.incidents.acknowledge(incident_id, actor="other")
        self.assertEqual(first, second)  # no mutation, no extra trail row
        self.assertEqual(
            [t["kind"] for t in await self.db.incidents.transitions(incident_id)],
            ["opened", "acknowledged"],
        )

    async def test_resolve_records_note_and_is_idempotent(self) -> None:
        incident_id = await self.db.incidents.add(_incident())
        row = await self.db.incidents.resolve(incident_id, actor="cli", note="restarted")
        self.assertEqual(row["status"], "resolved")
        self.assertEqual(row["resolved_by"], "cli")
        self.assertEqual(row["resolve_note"], "restarted")
        again = await self.db.incidents.resolve(incident_id, actor="cli")
        self.assertEqual(again, row)
        self.assertEqual(
            [t["kind"] for t in await self.db.incidents.transitions(incident_id)],
            ["opened", "resolved"],
        )

    async def test_acknowledging_a_resolved_incident_is_rejected(self) -> None:
        incident_id = await self.db.incidents.add(_incident())
        await self.db.incidents.resolve(incident_id)
        with self.assertRaises(DatabaseError):
            await self.db.incidents.acknowledge(incident_id)

    async def test_unknown_incident_transitions_raise(self) -> None:
        for method in (self.db.incidents.acknowledge, self.db.incidents.resolve):
            with self.subTest(method=method):
                with self.assertRaises(DatabaseError):
                    await method(4242)


class IncidentQueryTests(_DbCase):
    async def _seed(self) -> None:
        await self.db.incidents.add(_incident(title="a", component_id="bus"))
        await self.db.incidents.add(
            _incident(title="b", severity="high", component_id="task_scheduler")
        )
        third = await self.db.incidents.add(_incident(title="c", component_id="bus"))
        await self.db.incidents.resolve(third)

    async def test_recent_returns_newest_tail_oldest_first(self) -> None:
        await self._seed()
        rows = await self.db.incidents.recent(2)
        self.assertEqual([r["title"] for r in rows], ["b", "c"])

    async def test_filters_and_together(self) -> None:
        await self._seed()
        rows = await self.db.incidents.recent(10, component_id="bus", status="open")
        self.assertEqual([r["title"] for r in rows], ["a"])

    async def test_counts_by_status(self) -> None:
        await self._seed()
        self.assertEqual(
            await self.db.incidents.counts(), {"open": 2, "acknowledged": 0, "resolved": 1}
        )

    async def test_add_many_opens_a_batch_atomically(self) -> None:
        written = await self.db.incidents.add_many([_incident(title="x"), _incident(title="y")])
        self.assertEqual(written, 2)
        self.assertEqual(len(await self.db.incidents.recent(10)), 2)
        with self.assertRaises(DatabaseError):
            await self.db.incidents.add_many([_incident(title="z"), _incident(severity="bad")])
        rows = await self.db.incidents.recent(10)
        self.assertEqual([r["title"] for r in rows], ["x", "y"])  # all-or-nothing


class IncidentRetentionTests(_DbCase):
    async def test_prune_keeps_newest_and_sweeps_orphaned_transitions(self) -> None:
        db = Database(self.path, incident_keep=3)
        await db.connect()
        try:
            ids = [await db.incidents.add(_incident(title=str(i))) for i in range(6)]
            rows = await db.incidents.recent(10)
            self.assertEqual([r["title"] for r in rows], ["3", "4", "5"])
            orphans = await db.connection.fetch_all(
                "SELECT COUNT(*) AS n FROM overseer_incident_transitions"
                " WHERE incident_id NOT IN (SELECT id FROM overseer_incidents)"
            )
            self.assertEqual(int(orphans[0]["n"]), 0)
            self.assertNotIn(ids[0], {r["id"] for r in rows})
        finally:
            await db.close()

    async def test_high_water_mark_survives_pruning(self) -> None:
        db = Database(self.path, incident_keep=2)
        await db.connect()
        try:
            for i in range(4):
                await db.incidents.add(_incident(title=str(i)))
            # AUTOINCREMENT: a pruned id is never reused (stable ids)
            fresh = await db.incidents.add(_incident(title="fresh"))
            self.assertEqual(fresh, 5)
            self.assertEqual(await db.incidents.max_id(), 5)
        finally:
            await db.close()


class IncidentRestartTests(_DbCase):
    async def test_ids_and_history_resolve_after_restart(self) -> None:
        incident_id = await self.db.incidents.add(_incident())
        await self.db.incidents.acknowledge(incident_id, actor="operator")
        db = await self._reopen()
        row = await db.incidents.get(incident_id)
        assert row is not None
        self.assertEqual(row["status"], "acknowledged")
        trail = await db.incidents.transitions(incident_id)
        self.assertEqual([t["kind"] for t in trail], ["opened", "acknowledged"])
        self.assertEqual(await db.incidents.max_id(), incident_id)


if __name__ == "__main__":
    unittest.main()
