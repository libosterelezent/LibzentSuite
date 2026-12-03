"""Task execution repository tests (migration v19).

Deterministic and offline over a disposable file database. Covers the
create/transition/read round-trip, JSON decode, filters, the recovery
query, and restart survival. NEVER touches the real ``state/`` directory.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from libzentsuite.database.db import Database


class _DbCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="task-exec-")
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "executions.db")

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


def _entry(**overrides: Any) -> dict[str, Any]:
    """The canonical write-side entry."""
    base = {
        "id": "exec-001",
        "plugin_id": "example_plugin",
        "task_id": "collect_data",
        "definition_version": 1,
        "account_id": "alpha",
        "state": "queued",
        "payload": {"target": "example"},
        "correlation_id": "corr-1",
    }
    base.update(overrides)
    return base


class TaskExecutionRoundTripTests(_DbCase):
    async def test_create_and_get_round_trip(self) -> None:
        await self.db.task_executions.create(_entry())
        row = await self.db.task_executions.get("exec-001")
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["plugin_id"], "example_plugin")
        self.assertEqual(row["task_id"], "collect_data")
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["payload"], {"target": "example"})
        self.assertEqual(row["correlation_id"], "corr-1")
        self.assertEqual(row["attempt_count"], 1)

    async def test_transition_updates_state_and_result(self) -> None:
        await self.db.task_executions.create(_entry())
        await self.db.task_executions.transition(
            "exec-001", "running", started_at=1000.0
        )
        await self.db.task_executions.transition(
            "exec-001", "succeeded", result={"records": 42}, completed_at=2000.0
        )
        row = await self.db.task_executions.get("exec-001")
        assert row is not None
        self.assertEqual(row["state"], "succeeded")
        self.assertEqual(row["result"], {"records": 42})
        self.assertEqual(row["started_at"], 1000.0)
        self.assertEqual(row["completed_at"], 2000.0)

    async def test_error_is_stored(self) -> None:
        await self.db.task_executions.create(_entry())
        await self.db.task_executions.transition(
            "exec-001", "failed", error="ValueError: bad input", completed_at=2000.0
        )
        row = await self.db.task_executions.get("exec-001")
        assert row is not None
        self.assertEqual(row["state"], "failed")
        self.assertIn("ValueError", row["error"])

    async def test_unknown_id_returns_none(self) -> None:
        self.assertIsNone(await self.db.task_executions.get("nonexistent"))


class TaskExecutionQueryTests(_DbCase):
    async def test_recent_returns_newest_tail_oldest_first(self) -> None:
        for n in range(5):
            await self.db.task_executions.create(_entry(id=f"exec-{n:03d}"))
        rows = await self.db.task_executions.recent(3)
        self.assertEqual([r["id"] for r in rows], ["exec-002", "exec-003", "exec-004"])

    async def test_filters_and_together(self) -> None:
        await self.db.task_executions.create(_entry(id="a", plugin_id="plugin_a"))
        await self.db.task_executions.create(_entry(id="b", plugin_id="plugin_b"))
        await self.db.task_executions.create(_entry(id="c", plugin_id="plugin_a"))
        rows = await self.db.task_executions.recent(10, plugin_id="plugin_a")
        self.assertEqual([r["id"] for r in rows], ["a", "c"])

    async def test_recoverable_finds_running(self) -> None:
        await self.db.task_executions.create(_entry(id="queued-1", state="queued"))
        await self.db.task_executions.create(_entry(id="running-1", state="running"))
        await self.db.task_executions.create(_entry(id="done-1", state="succeeded"))
        rows = await self.db.task_executions.recoverable(state="running")
        self.assertEqual([r["id"] for r in rows], ["running-1"])
        rows = await self.db.task_executions.recoverable(state="queued")
        self.assertEqual([r["id"] for r in rows], ["queued-1"])


class TaskExecutionRestartTests(_DbCase):
    async def test_rows_survive_restart(self) -> None:
        await self.db.task_executions.create(_entry())
        await self.db.task_executions.transition(
            "exec-001", "succeeded", result={"data": 1}, completed_at=2000.0
        )
        db2 = await self._reopen()
        row = await db2.task_executions.get("exec-001")
        assert row is not None
        self.assertEqual(row["state"], "succeeded")
        self.assertEqual(row["result"], {"data": 1})


class TaskExecutionValidationTests(_DbCase):
    async def test_non_dict_entry_rejected(self) -> None:
        with self.assertRaises(ValueError):
            await self.db.task_executions.create("not a dict")  # type: ignore[arg-type]

    async def test_unserializable_payload_rejected(self) -> None:
        with self.assertRaises(ValueError):
            await self.db.task_executions.create(_entry(payload={"bad": object()}))


if __name__ == "__main__":
    unittest.main()
