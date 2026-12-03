"""Overseer telemetry pipeline tests (phase 2).

Covers the two-lane backpressure contract: ordinary records drop under
pressure with the loss OBSERVABLE (counter + persisted loss marker),
critical records NEVER silently drop (TelemetryOverflow at capacity,
persistence failures counted + never swallowed), records accepted
before start() persist once the drain is armed, stop() flushes within
a bounded budget, and the write path never blocks the record path.

Deterministic and offline: a duck-typed fake repository (the queued-
persistence suite's pattern) — no real database, no wall-clock sleeps.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from libzentsuite.core.errors import TelemetryOverflow
from libzentsuite.core.overseer.telemetry import LOSS_MARKER_KIND, OverseerTelemetry
from libzentsuite.database.db import Database


class FakeTelemetryRepo:
    """Duck-typed OverseerTelemetryRepository: records writes."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.fail_add_many = False
        self.fail_add = False

    async def add(self, entry: dict[str, Any]) -> None:
        if self.fail_add:
            raise RuntimeError("disk full")
        self.rows.append(dict(entry))

    async def add_many(self, entries: list[dict[str, Any]]) -> int:
        if self.fail_add_many:
            raise RuntimeError("batch write failed")
        for entry in entries:
            await self.add(entry)
        return len(entries)



class _ParkedWriteRepo:
    """A scripted repo: writes of the parked kind sit on a gate the test
    controls (the write that outlives any budget); writes of the failing
    kind raise; everything else lands. ``fail_batch`` fails add_many so
    the per-item fallback path runs."""

    def __init__(self, parked_kind: str, failing_kind: str = "") -> None:
        self._parked_kind = parked_kind
        self._failing_kind = failing_kind
        self.parked = asyncio.Event()
        self.gate = asyncio.Event()
        self.fail_batch = False
        self.rows: list[dict[str, Any]] = []

    async def add(self, entry: dict[str, Any]) -> None:
        kind = entry.get("kind")
        if kind == self._failing_kind:
            raise RuntimeError("row rejected")
        if kind == self._parked_kind:
            self.parked.set()
            await self.gate.wait()
        self.rows.append(dict(entry))

    async def add_many(self, entries: list[dict[str, Any]]) -> int:
        if self.fail_batch:
            raise RuntimeError("batch write failed")
        if any(entry.get("kind") == self._parked_kind for entry in entries):
            self.parked.set()
            await self.gate.wait()
        for entry in entries:
            self.rows.append(dict(entry))
        return len(entries)


class RecordPathTests(unittest.IsolatedAsyncioTestCase):
    async def test_critical_records_persist_through_flush(self) -> None:
        repo = FakeTelemetryRepo()
        telemetry = OverseerTelemetry()
        telemetry.record_critical(
            {"source": "overseer:security", "kind": "auth_failure", "severity": "high"}
        )
        await telemetry.start(repo)
        await telemetry.flush()
        self.assertEqual(len(repo.rows), 1)
        self.assertEqual(repo.rows[0]["kind"], "auth_failure")
        self.assertEqual(repo.rows[0]["severity"], "high")
        await telemetry.stop()

    async def test_critical_lane_overflow_raises_and_counts(self) -> None:
        telemetry = OverseerTelemetry(critical_cap=2)
        telemetry.record_critical({"kind": "a"})
        telemetry.record_critical({"kind": "b"})
        with self.assertRaises(TelemetryOverflow):
            telemetry.record_critical({"kind": "c"})
        stats = telemetry.stats()
        self.assertEqual(stats["critical_refused"], 1)
        self.assertEqual(stats["critical_queued"], 2)

    async def test_ordinary_records_persist_via_flush(self) -> None:
        repo = FakeTelemetryRepo()
        telemetry = OverseerTelemetry()
        telemetry.record({"source": "overseer", "kind": "transition"})
        await telemetry.start(repo)
        await telemetry.flush()
        self.assertEqual([r["kind"] for r in repo.rows], ["transition"])
        await telemetry.stop()

    async def test_records_accepted_before_start_persist_once_started(self) -> None:
        repo = FakeTelemetryRepo()
        telemetry = OverseerTelemetry()
        telemetry.record({"kind": "boot-finding"})
        telemetry.record_critical({"kind": "security-seed"})
        await telemetry.start(repo)
        await telemetry.flush()
        self.assertEqual(len(repo.rows), 2)
        await telemetry.stop()


class BackpressureTests(unittest.IsolatedAsyncioTestCase):
    async def test_ordinary_drop_leaves_counter_and_persisted_marker(self) -> None:
        repo = FakeTelemetryRepo()
        # cap 1 with no drain running: the second record is dropped
        telemetry = OverseerTelemetry(max_inflight=1)
        telemetry.record({"kind": "first"})
        telemetry.record({"kind": "second"})
        stats = telemetry.stats()
        self.assertEqual(stats["ordinary_dropped"], 1)
        # the loss marker rides the critical lane into the trail
        await telemetry.start(repo)
        await telemetry.flush()
        kinds = [r["kind"] for r in repo.rows]
        self.assertIn(LOSS_MARKER_KIND, kinds)
        marker = next(r for r in repo.rows if r["kind"] == LOSS_MARKER_KIND)
        self.assertEqual(marker["payload"], {"ordinary_dropped": 1})
        await telemetry.stop()

    async def test_critical_write_failure_is_counted_never_silent(self) -> None:
        repo = FakeTelemetryRepo()
        repo.fail_add_many = True
        repo.fail_add = True
        telemetry = OverseerTelemetry()
        telemetry.record_critical({"kind": "evidence"})
        await telemetry.start(repo)
        await telemetry.flush()
        stats = telemetry.stats()
        self.assertEqual(stats["critical_lost"], 1)
        self.assertEqual(stats["critical_written"], 0)
        self.assertEqual(stats["critical_queued"], 0)  # counted, then gone
        await telemetry.stop()

    async def test_add_many_failure_falls_back_per_item(self) -> None:
        repo = FakeTelemetryRepo()
        repo.fail_add_many = True
        telemetry = OverseerTelemetry()
        telemetry.record_critical({"kind": "one"})
        telemetry.record_critical({"kind": "two"})
        await telemetry.start(repo)
        await telemetry.flush()
        self.assertEqual(len(repo.rows), 2)  # per-item fallback wrote both
        self.assertEqual(telemetry.stats()["critical_written"], 2)
        await telemetry.stop()

    async def test_a_failed_row_retires_so_later_rows_settle_normally(self) -> None:
        """The follow-up round: a fallback row that FAILS is retired at
        once (counted lost, off the lane), so a later row's success
        releases normally and a final timeout counts only the row that
        never landed — not the failed one twice, not the landed one."""
        repo = _ParkedWriteRepo(parked_kind="three", failing_kind="one")
        repo.fail_batch = True  # add_many fails: the per-item fallback runs
        telemetry = OverseerTelemetry()
        telemetry.record_critical({"kind": "one"})  # fails, retires
        telemetry.record_critical({"kind": "two"})  # lands
        telemetry.record_critical({"kind": "three"})  # outlives the budget
        await telemetry.start(repo)
        await telemetry.stop(timeout=0.3)
        stats = telemetry.stats()
        self.assertEqual([r["kind"] for r in repo.rows], ["two"])
        self.assertEqual(stats["critical_written"], 1)
        self.assertEqual(stats["critical_lost"], 2)  # one (failed) + three (timed out)
        self.assertEqual(stats["critical_queued"], 0)

    async def test_stop_flushes_queued_critical_records(self) -> None:
        repo = FakeTelemetryRepo()
        telemetry = OverseerTelemetry()
        telemetry.record_critical({"kind": "at-shutdown"})
        await telemetry.start(repo)
        await telemetry.stop(timeout=2.0)
        self.assertEqual([r["kind"] for r in repo.rows], ["at-shutdown"])
        self.assertFalse(telemetry.active)

    async def test_stop_without_writer_counts_visible_loss(self) -> None:
        telemetry = OverseerTelemetry()
        telemetry.record_critical({"kind": "nowhere"})
        await telemetry.stop(timeout=1.0)
        self.assertEqual(telemetry.stats()["critical_lost"], 1)


class WorkerLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_is_idempotent_and_stop_leaves_no_task(self) -> None:
        repo = FakeTelemetryRepo()
        telemetry = OverseerTelemetry()
        first = await telemetry.start(repo)
        second = await telemetry.start(repo)
        self.assertIs(first, second)
        assert first is not None
        self.assertFalse(first.done())
        await telemetry.stop(timeout=2.0)
        self.assertTrue(first.done())
        self.assertEqual(telemetry.stats()["critical_queued"], 0)

    async def test_worker_survives_repository_outage_and_recovers(self) -> None:
        repo = FakeTelemetryRepo()
        telemetry = OverseerTelemetry()
        await telemetry.start(repo)
        repo.fail_add = True
        telemetry.record_critical({"kind": "during-outage"})
        await telemetry.flush()
        self.assertEqual(telemetry.stats()["critical_lost"], 1)  # visible
        repo.fail_add = False
        telemetry.record_critical({"kind": "after-recovery"})
        await telemetry.flush()
        self.assertEqual([r["kind"] for r in repo.rows], ["after-recovery"])
        await telemetry.stop()


class ReviewRoundTests(unittest.IsolatedAsyncioTestCase):
    """The CodeRabbit round: one drain owner, the marker reserve, and the
    never-armed teardown path."""

    async def test_concurrent_flushes_write_each_record_once(self) -> None:
        repo = FakeTelemetryRepo()
        telemetry = OverseerTelemetry()
        for index in range(20):
            telemetry.record_critical({"kind": f"evidence-{index}"})
        await telemetry.start(repo)
        await asyncio.gather(telemetry.flush(), telemetry.flush(), telemetry.flush())
        kinds = [r["kind"] for r in repo.rows if r["kind"] != LOSS_MARKER_KIND]
        self.assertEqual(len(kinds), 20)
        self.assertEqual(len(set(kinds)), 20)  # no duplicates — one drain owner
        await telemetry.stop()

    async def test_markers_leave_the_last_slot_for_security(self) -> None:
        repo = FakeTelemetryRepo()
        telemetry = OverseerTelemetry(max_inflight=1, critical_cap=2)
        telemetry.record({"kind": "first"})
        telemetry.record({"kind": "second"})  # dropped -> a loss marker wants the lane
        telemetry.record_critical({"kind": "evidence"})  # fits the reserved slot
        self.assertEqual(telemetry.stats()["marker_failures"], 0)
        with self.assertRaises(TelemetryOverflow):
            telemetry.record_critical({"kind": "one too many"})
        await telemetry.start(repo)
        await telemetry.flush()
        kinds = [r["kind"] for r in repo.rows]
        self.assertIn(LOSS_MARKER_KIND, kinds)  # the marker got a slot
        self.assertIn("evidence", kinds)  # and the security record kept its reserve
        self.assertEqual(kinds.count(LOSS_MARKER_KIND), 1)
        await telemetry.stop()

    async def test_never_armed_teardown_counts_the_loss_visibly(self) -> None:
        telemetry = OverseerTelemetry()
        telemetry.record_critical({"kind": "boot evidence"})
        telemetry.count_unwritten()  # the boot-rolled-back-before-start path
        stats = telemetry.stats()
        self.assertEqual(stats["critical_lost"], 1)
        self.assertEqual(stats["critical_queued"], 0)


class TeardownOwnershipTests(unittest.IsolatedAsyncioTestCase):
    """The second CodeRabbit round: teardown owns its lanes. A stop()
    cancelled during the critical drain still stops the ordinary worker
    (the database closes right after), and a fallback row that landed
    leaves the lane at once, so a later row's timeout never counts it
    as lost."""

    async def test_a_cancelled_stop_still_stops_the_ordinary_worker(self) -> None:
        repo = _ParkedWriteRepo("evidence")
        telemetry = OverseerTelemetry()
        telemetry.record({"kind": "ordinary note"})
        telemetry.record_critical({"kind": "evidence"})
        await telemetry.start(repo)
        ordinary = telemetry._ordinary
        self.assertTrue(ordinary.active)
        stop = asyncio.create_task(telemetry.stop(timeout=5.0))
        await repo.parked.wait()  # the critical write is in flight
        stop.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await stop
        self.assertFalse(ordinary.active)  # stopped BEFORE the cancellation propagated
        stats = telemetry.stats()
        self.assertEqual(stats["critical_queued"], 1)  # neither written...
        self.assertEqual(stats["critical_lost"], 0)  # ...nor counted lost: kept for a retry
        repo.gate.set()
        await telemetry.stop(timeout=2.0)  # the retry drains it
        self.assertEqual(telemetry.stats()["critical_written"], 1)
        self.assertEqual([r["kind"] for r in repo.rows], ["ordinary note", "evidence"])

    async def test_a_fallback_row_that_landed_is_not_counted_lost(self) -> None:
        repo = _ParkedWriteRepo("slow evidence")
        repo.fail_batch = True  # add_many fails: the per-item fallback runs
        telemetry = OverseerTelemetry()
        telemetry.record_critical({"kind": "landed"})
        telemetry.record_critical({"kind": "slow evidence"})
        await telemetry.start(repo)
        await telemetry.stop(timeout=0.3)  # the second row outlives the budget
        stats = telemetry.stats()
        self.assertEqual([r["kind"] for r in repo.rows], ["landed"])
        self.assertEqual(stats["critical_written"], 1)
        self.assertEqual(stats["critical_lost"], 1)  # only the row that never landed
        self.assertEqual(stats["critical_queued"], 0)

    async def test_a_cancelled_stop_does_not_orphan_the_ordinary_worker(self) -> None:
        """The reviewer's ownership finding: PersistQueue.stop() detached
        _worker before the join, so a caller cancelled mid-join left the
        worker running (a retried stop() no-ops — _worker is None). The
        stop owns the worker until it terminates; the task itself must
        be finished, not merely .active-False."""
        repo = _ParkedWriteRepo("stuck ordinary")
        telemetry = OverseerTelemetry()
        telemetry.record({"kind": "stuck ordinary"})  # the worker picks it up and hangs
        await telemetry.start(repo)
        worker = telemetry._ordinary._worker
        assert worker is not None
        await asyncio.wait_for(repo.parked.wait(), timeout=2.0)  # the worker is mid-write
        stop_task = asyncio.create_task(telemetry.stop(timeout=5.0))
        await asyncio.sleep(0.1)  # inside the ordinary join (the critical lane is empty)
        stop_task.cancel()  # the CALLER of stop() is cancelled mid-join
        with self.assertRaises(asyncio.CancelledError):
            await stop_task
        self.assertTrue(worker.done())  # not orphaned: cancelled and joined
        worker.cancel()  # cleanup no-op when done
        await asyncio.gather(worker, return_exceptions=True)


class TelemetryTrailRetentionTests(unittest.IsolatedAsyncioTestCase):
    """The second CodeRabbit round: the trail's retention setting is a
    bound, and ``0`` disables it. An unguarded prune at 0 selected the
    newest row with OFFSET 0 and deleted the whole trail under it, so
    every write wiped the record of the writes before it (the critical
    security records included). Over a disposable file database; never
    the real ``state/`` directory."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="ovs-tel-")
        self.addCleanup(tmp.cleanup)
        self._path = str(Path(tmp.name) / "telemetry.db")

    async def _database(self, keep: int) -> Database:
        db = Database(self._path, telemetry_keep=keep)
        await db.connect()
        self.addCleanup(db.close)
        return db

    async def test_keep_zero_disables_pruning(self) -> None:
        db = await self._database(keep=0)
        for n in range(3):
            await db.overseer_telemetry.add({"kind": f"single-{n}", "severity": "high"})
        await db.overseer_telemetry.add_many([{"kind": f"batch-{n}"} for n in range(2)])
        kinds = [row["kind"] for row in await db.overseer_telemetry.recent(50)]
        self.assertEqual(
            kinds, [f"single-{n}" for n in range(3)] + [f"batch-{n}" for n in range(2)]
        )

    async def test_a_positive_keep_bounds_the_trail(self) -> None:
        db = await self._database(keep=2)
        for n in range(4):
            await db.overseer_telemetry.add({"kind": f"row-{n}"})
        kinds = [row["kind"] for row in await db.overseer_telemetry.recent(50)]
        self.assertEqual(kinds, ["row-2", "row-3"])  # the newest two, oldest-first tail


class PayloadCapTests(unittest.TestCase):
    def test_an_oversized_payload_degrades_to_valid_json(self) -> None:
        from libzentsuite.database.repositories.overseer_telemetry import (
            _PAYLOAD_CAP,
            _capped_payload_text,
        )

        payload = {"blob": "x" * (_PAYLOAD_CAP + 500)}
        text = _capped_payload_text(payload, json.dumps(payload))
        parsed = json.loads(text)  # a raw slice would not parse
        self.assertTrue(parsed["_truncated"])
        self.assertEqual(parsed["keys"], ["blob"])
        small = {"ok": 1}
        self.assertEqual(_capped_payload_text(small, json.dumps(small)), json.dumps(small))


if __name__ == "__main__":
    unittest.main()
