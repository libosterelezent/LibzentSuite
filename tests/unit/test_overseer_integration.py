"""Overseer integration tests (phase 4): the booted framework.

The full bootstrap wiring, end-to-end over a disposable database (the
test_bootstrap_fixes.py pattern — quiet build, temp dir, NEVER the real
``state/`` directory):

* the Overseer exists on a booted Framework, the monitored roster is
  registered, the evaluation worker runs (and its boot pass ran — the
  suite's health is fresh at boot, not 30s later);
* health transitions reach the BUS as ComponentHealthChanged;
* Framework.shutdown tears the worker and the telemetry drains down in
  the ordered steps — nothing leaks, no step fails;
* the ControlAPI verbs work wired and fail honestly unwired, with the
  audit trail carrying the mutation attribution.
"""

from __future__ import annotations

import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from libzentsuite.core.bootstrap import Framework, build
from libzentsuite.core.errors import DatabaseError
from libzentsuite.core.event_bus import ComponentHealthChanged, EventBus
from libzentsuite.core.overseer.evaluator import MONITORED_COMPONENTS
from libzentsuite.core.overseer.incidents import Incident, IncidentSeverity
from libzentsuite.core.overseer.otel import OverseerOtelBridge
from libzentsuite.core.overseer.service import Overseer
from libzentsuite.core.overseer.states import HealthState
from libzentsuite.database.db import Database


class _BootedCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ovs-int-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    async def _framework(self) -> Framework:
        # ISOLATION (review): a developer environment with LZ_OTEL_EXPORT
        # set would start a REAL bridge whose handle the tests replace
        # - orphaning its subscription and providers, possibly contacting
        # a real collector ("no real credentials or network in routine
        # tests")
        import os as _os
        from unittest import mock as _mock

        with _mock.patch.dict(_os.environ, {"LZ_OTEL_EXPORT": "off"}):
            return await build(
                env_file=str(self.root / "absent.env"),
                config_dir=str(self.root / "config"),
                db_path=str(self.root / "state" / "libzent.db"),
                plugin_dir="tests/fixtures/plugins",
                quiet=True,
            )


class BootWiringTests(_BootedCase):
    async def test_framework_carries_a_live_overseer(self) -> None:
        fw = await self._framework()
        try:
            overseer = fw.overseer
            self.assertIsNotNone(overseer)
            assert overseer is not None
            self.assertEqual(
                tuple(sorted(cid for cid, _, _ in MONITORED_COMPONENTS)),
                overseer.registry.component_ids(),
            )
            # the boot pass ran: every component carries a verdict —
            # task_runtime included: the bootstrap constructs the real
            # runner (an empty registry; the canary stack, addendum 16,
            # is its first live user) and binds its health_source
            for status in overseer.registry.statuses():
                self.assertNotEqual(status.health.value, "unknown")
        finally:
            await fw.shutdown()

    async def test_health_transitions_publish_on_the_bus(self) -> None:
        fw = await self._framework()
        try:
            seen: list[ComponentHealthChanged] = []
            await fw.bus.drain(timeout=1.0)  # deliver the boot pass's backlog
            unsub = fw.bus.subscribe(ComponentHealthChanged, seen.append)
            # a forced transition exercises the listener seam end-to-end
            fw.overseer.registry.set_health("database", HealthState.DEGRADED, reason="forced")
            await fw.bus.drain(timeout=1.0)  # publish_nowait defers delivery
            unsub()
            self.assertEqual(len(seen), 1)
            self.assertEqual(
                (seen[0].component_id, seen[0].from_state, seen[0].to_state),
                ("database", "healthy", "degraded"),
            )
        finally:
            await fw.shutdown()

    async def test_shutdown_is_clean_and_leaks_nothing(self) -> None:
        fw = await self._framework()
        overseer = fw.overseer
        assert overseer is not None
        reconciler = fw.workspace_reconciler
        assert reconciler is not None
        assert reconciler._task is not None  # the 30s loop is alive at boot
        await fw.shutdown()
        self.assertEqual(fw.shutdown_failures, [])
        self.assertFalse(overseer.evaluator.running)
        self.assertFalse(overseer.telemetry.active)
        # the workspace reconciler stops with the framework (integrity
        # audit 2026-12-02: the slot's comment existed, the step never
        # did — the loop outlived teardown and swept a closed database)
        self.assertIsNone(reconciler._task)
        await fw.shutdown()  # idempotent

    async def test_cancelled_shutdown_records_the_logger_flush_failure(self) -> None:
        fw = await self._framework()
        loop = asyncio.get_running_loop()
        logger_entered = asyncio.Event()
        logger_release = threading.Event()

        def flush_logger() -> None:
            loop.call_soon_threadsafe(logger_entered.set)
            logger_release.wait(timeout=10)
            raise RuntimeError("logger flush failed")

        assert fw.overseer is not None
        bridge = OverseerOtelBridge(fw.overseer, fw.bus, mode="console")
        bridge._logger_provider = SimpleNamespace(shutdown=flush_logger)
        fw._otel_bridge = bridge

        with self.assertLogs("libzent", level="WARNING") as logs:
            task = asyncio.create_task(fw.shutdown())
            try:
                await asyncio.wait_for(logger_entered.wait(), timeout=5.0)
                task.cancel()
                await asyncio.sleep(0)
                logger_release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                logger_release.set()
                await asyncio.gather(task, return_exceptions=True)
        self.assertIn(
            "step 'otel bridge' was cancelled: logger provider close failed: logger flush failed",
            fw.shutdown_failures,
        )
        self.assertTrue(
            any("otel bridge" in line and "logger flush failed" in line for line in logs.output)
        )

    async def test_shutdown_persists_incidents_the_pass_could_not_write(self) -> None:
        fw = await self._framework()
        try:

            async def store_down(entry: dict[str, Any]) -> int:
                raise RuntimeError("incident store down")

            with (
                mock.patch.object(fw.overseer.telemetry, "stats", lambda: {"critical_lost": 5}),
                mock.patch.object(fw.database.incidents, "add", store_down),
            ):
                report = await fw.overseer.evaluator.evaluate()
            self.assertEqual(report["incidents_deferred"], 1)  # queued, not written
        finally:
            await fw.shutdown()  # closes the database — the drain must beat it
        db = Database(str(self.root / "state" / "libzent.db"))
        await db.connect()
        try:
            titles = [row["title"] for row in await db.incidents.recent(10)]
        finally:
            await db.close()
        self.assertIn("database is degraded", titles)

    async def test_a_shutdown_cancelled_during_the_drain_reports_the_loss(self) -> None:
        """The reviewer's cancellation case: Framework.shutdown() is
        cancelled under the drain's write — the generic step loop absorbs
        the interruption, continues the teardown, and closes the
        database. The re-queued incidents must be persisted or
        explicitly reported as lost; this test pins the report, durable
        past the close (the telemetry lanes are still armed when the
        abandon fires)."""
        fw = await self._framework()
        try:

            async def store_down(entry: dict[str, Any]) -> int:
                raise RuntimeError("incident store down")

            with (
                mock.patch.object(fw.overseer.telemetry, "stats", lambda: {"critical_lost": 5}),
                mock.patch.object(fw.database.incidents, "add", store_down),
            ):
                report = await fw.overseer.evaluator.evaluate()
            self.assertEqual(report["incidents_deferred"], 1)  # queued by a failing store

            gate = asyncio.Event()

            async def parked(entry: dict[str, Any]) -> int:
                gate.set()  # the drain's write is in flight
                await asyncio.Event().wait()
                return 1

            with mock.patch.object(fw.database.incidents, "add", parked):
                shutdown_task = asyncio.create_task(fw.shutdown())
                try:
                    await asyncio.wait_for(gate.wait(), timeout=5.0)
                except TimeoutError:
                    self.fail("the shutdown drain never reached its write")
                shutdown_task.cancel()  # cancelled DURING Framework.shutdown
                with self.assertRaises(asyncio.CancelledError):
                    await shutdown_task  # teardown ran to completion; the interruption re-raised
        finally:
            await fw.shutdown()  # idempotent completion of anything a failure skipped
        self.assertIn("step 'overseer worker' was cancelled", " ".join(fw.shutdown_failures))
        db = Database(str(self.root / "state" / "libzent.db"))
        await db.connect()
        try:
            rows = await db.overseer_telemetry.recent(50)
        finally:
            await db.close()
        dropped = [r for r in rows if r["kind"] == "incident_retry_dropped"]
        self.assertEqual(len(dropped), 1)  # explicitly reported as lost — not vanished
        self.assertEqual(dropped[0]["payload"]["dropped"], 1)
        self.assertIn("database is degraded", dropped[0]["payload"]["titles"])

    async def test_shutdown_stops_the_reconciler_before_the_scheduler(self) -> None:
        """The reviewer's ordering finding: the reconciler stopped AFTER
        the scheduler, so its final outbox sweep could submit chain runs
        into a stopped scheduler — rejected submits mark the step FAILED
        and ack the signal: lost, not retried. The reconciler's sweep
        must submit into a LIVE scheduler; the drain then waits for it."""
        fw = await self._framework()
        order: list[str] = []
        real_reconciler = fw._stop_workspace_reconciler
        real_scheduler = fw.scheduler.stop

        async def recorder_reconciler() -> None:
            order.append("reconciler")
            await real_reconciler()

        async def recorder_scheduler(drain: bool = True) -> Any:
            order.append("scheduler")
            return await real_scheduler(drain=drain)

        try:
            with (
                mock.patch.object(fw, "_stop_workspace_reconciler", recorder_reconciler),
                mock.patch.object(fw.scheduler, "stop", recorder_scheduler),
            ):
                await fw.shutdown()
        finally:
            await fw.shutdown()  # idempotent, in case the assert below fails
        self.assertEqual(order, ["reconciler", "scheduler"])


class ControlAPIAccessTests(_BootedCase):
    async def test_overseer_verbs_over_the_wired_api(self) -> None:
        fw = await self._framework()
        try:
            api = fw.api
            status = await api.overseer_status()
            self.assertIn(status["health"], {"healthy", "degraded"})
            self.assertEqual(status["components"], len(MONITORED_COMPONENTS))
            self.assertTrue(status["worker_running"])

            components = await api.overseer_components()
            self.assertEqual(
                {c["component_id"] for c in components},
                {cid for cid, _, _ in MONITORED_COMPONENTS},
            )

            incident_id = await fw.database.incidents.add(
                {
                    "severity": "medium",
                    "category": "health",
                    "title": "integration incident",
                    "component_id": "bus",
                }
            )
            listed = await api.overseer_incidents(status="open")
            self.assertEqual([r["id"] for r in listed], [incident_id])
            acked = await api.overseer_incident_ack(incident_id, surface="cli")
            self.assertEqual(acked["status"], "acknowledged")
            resolved = await api.overseer_incident_resolve(
                incident_id, surface="cli", note="handled"
            )
            self.assertEqual(resolved["status"], "resolved")
            self.assertEqual(resolved["resolve_note"], "handled")
            self.assertEqual(await api.overseer_incidents(status="open"), [])
        finally:
            await fw.shutdown()

    async def test_unwired_verbs_fail_honestly(self) -> None:
        fw = await self._framework()
        try:
            with mock.patch.object(fw.api, "_overseer", None):
                for verb in (
                    fw.api.overseer_status,
                    fw.api.overseer_components,
                    fw.api.overseer_incidents,
                ):
                    with self.subTest(verb=verb):
                        with self.assertRaises(RuntimeError) as ctx:
                            await verb()
                        self.assertIn("overseer is not configured", str(ctx.exception))
                with self.assertRaises(RuntimeError):
                    await fw.api.overseer_incident_ack(1)
                status = await fw.api.status()
                self.assertIsNone(status["overseer"])
        finally:
            await fw.shutdown()

    async def test_status_overview_carries_the_health_line(self) -> None:
        fw = await self._framework()
        try:
            status = await fw.api.status()
            line = status["overseer"]
            self.assertIsNotNone(line)
            assert line is not None
            self.assertIn(line["health"], {"healthy", "degraded"})
            self.assertEqual(line["components"], len(MONITORED_COMPONENTS))
            self.assertIn("incidents_open", line)
        finally:
            await fw.shutdown()

    async def test_incident_mutations_carry_audit_attribution(self) -> None:
        fw = await self._framework()
        try:
            incident_id = await fw.database.incidents.add(
                {
                    "severity": "low",
                    "category": "security.config",
                    "title": "audit attribution probe",
                }
            )
            await fw.api.overseer_incident_resolve(incident_id, surface="dashboard")
            await fw.audit.stop_persistence()  # flush the queued audit rows
            trail = await fw.api.audit_tail(20)
            row = next(
                (r for r in trail if r.get("action") == "mgmt:overseer-incident-resolve"),
                None,
            )
            self.assertIsNotNone(row, "the mutation left its management audit row")
            assert row is not None
            self.assertIn("surface=dashboard", str(row.get("note") or ""))
        finally:
            await fw.shutdown()

    async def test_the_overview_reports_an_unreadable_tally_as_unknown(self) -> None:
        fw = await self._framework()
        try:

            async def closing() -> dict[str, int]:
                raise RuntimeError("database is closing")

            with mock.patch.object(fw.database.incidents, "counts", closing):
                line = (await fw.api.status())["overseer"]
            self.assertIsNone(line["incidents_open"])  # unknown, never a measured-looking 0
            self.assertIn(line["health"], {"healthy", "degraded"})  # the rest of the line holds
        finally:
            await fw.shutdown()

    async def test_a_refused_incident_mutation_leaves_no_completion_audit_row(self) -> None:
        fw = await self._framework()
        try:
            with self.assertRaises(DatabaseError):
                await fw.api.overseer_incident_ack(999999, surface="cli")  # unknown id
            with mock.patch.object(fw.api, "_overseer", None):
                with self.assertRaises(RuntimeError):
                    await fw.api.overseer_incident_resolve(1, surface="cli")  # unwired
            await fw.audit.stop_persistence()  # flush the queued audit rows
            actions = {r.get("action") for r in await fw.api.audit_tail(50)}
            # audited AFTER the delegation: a refused mutation leaves no
            # completion row (the adjacent mutation verbs' convention)
            self.assertNotIn("mgmt:overseer-incident-ack", actions)
            self.assertNotIn("mgmt:overseer-incident-resolve", actions)
        finally:
            await fw.shutdown()


class TelemetryWiringTests(_BootedCase):
    async def test_transitions_persist_into_the_telemetry_trail(self) -> None:
        fw = await self._framework()
        try:
            fw.overseer.registry.set_health("bus", HealthState.DEGRADED, reason="forced")
            fw.overseer.registry.set_health("bus", HealthState.HEALTHY, reason="recovered")
            await fw.overseer.telemetry.stop()  # bounded flush
            rows = await fw.database.overseer_telemetry.recent(50)
            transitions = [r for r in rows if r["kind"] == "health_transition"]
            # the boot pass's seven transitions precede the forced pair
            self.assertEqual(
                [(t["payload"]["to"], t["payload"]["component_id"]) for t in transitions[-2:]],
                [("degraded", "bus"), ("healthy", "bus")],
            )
        finally:
            await fw.shutdown()


class _FakeIncidentCounts:
    """Duck-typed incidents repository: ``counts()`` that can fail."""

    def __init__(self) -> None:
        self.fail_counts = False

    async def counts(self) -> dict[str, int]:
        if self.fail_counts:
            raise RuntimeError("database is closing")
        return {"open": 2, "acknowledged": 1}

    async def add(self, entry: dict[str, Any]) -> int:
        return 1


class _FakeTelemetrySink:
    """Duck-typed OverseerTelemetryRepository for the drain arming."""

    def __init__(self) -> None:
        self.batches = 0
        self.entries: list[dict[str, Any]] = []  # what actually landed, by kind

    async def add_many(self, entries: list[dict[str, Any]]) -> int:
        self.batches += 1
        self.entries.extend(dict(entry) for entry in entries)
        return len(entries)

    async def add(self, entry: dict[str, Any]) -> None:
        self.batches += 1
        self.entries.append(dict(entry))


class _ParkedSink(_FakeTelemetrySink):
    """A drain whose batch write sits on a gate the test controls."""

    def __init__(self) -> None:
        super().__init__()
        self.parked = asyncio.Event()
        self.gate = asyncio.Event()

    async def add_many(self, entries: list[dict[str, Any]]) -> int:
        self.parked.set()
        await self.gate.wait()
        return await super().add_many(entries)


class _FakeDatabase:
    def __init__(self) -> None:
        self.incidents = _FakeIncidentCounts()
        self.overseer_telemetry = _FakeTelemetrySink()


class ServiceLifecycleTests(unittest.IsolatedAsyncioTestCase):
    """The CodeRabbit round on the service seam: a failed persistence
    start stays retryable, a never-armed teardown counts its loss, and
    the overview's health line survives an incident-counts read failure."""

    def _overseer(self) -> tuple[Overseer, _FakeDatabase, EventBus]:
        database = _FakeDatabase()
        bus = EventBus()
        return Overseer(database, bus), database, bus

    async def test_a_failed_persistence_start_stays_retryable(self) -> None:
        overseer, _database, _ = self._overseer()
        calls = {"n": 0}
        real_start = overseer.telemetry.start

        async def flaky(repo: Any) -> Any:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("drain arm failed")
            return await real_start(repo)

        with mock.patch.object(overseer.telemetry, "start", flaky):
            with self.assertRaises(RuntimeError):
                await overseer.start_persistence()
            self.assertFalse(overseer._telemetry_started)  # NOT remembered as armed
            await overseer.start_persistence()  # the retry arms for real
            self.assertTrue(overseer._telemetry_started)
            self.assertEqual(calls["n"], 2)
        await overseer.stop_telemetry()

    async def test_a_never_armed_teardown_counts_the_loss_visibly(self) -> None:
        overseer, _database, _ = self._overseer()
        overseer.telemetry.record_critical({"kind": "boot evidence"})
        await overseer.stop_telemetry()  # never started: the rollback path
        stats = overseer.telemetry.stats()
        self.assertEqual(stats["critical_lost"], 1)
        self.assertEqual(stats["critical_queued"], 0)

    async def test_the_health_line_survives_a_counts_read_failure(self) -> None:
        overseer, database, _ = self._overseer()
        database.incidents.fail_counts = True
        line = await overseer.health_line()  # must not raise
        self.assertIsNone(line["incidents_open"])  # UNKNOWN, never a measured-looking zero
        self.assertIn("health", line)
        database.incidents.fail_counts = False
        self.assertEqual((await overseer.health_line())["incidents_open"], 3)

    async def test_a_teardown_call_racing_the_drain_waits_its_turn(self) -> None:
        overseer, database, _ = self._overseer()
        sink = _ParkedSink()
        database.overseer_telemetry = sink
        overseer.telemetry.record_critical({"kind": "boot evidence"})
        overseer.telemetry.record_critical({"kind": "auth failure"})
        await overseer.start_persistence()
        first = asyncio.create_task(overseer.stop_telemetry())
        await sink.parked.wait()  # the first drain holds a batch from the critical lane
        second = asyncio.create_task(overseer.stop_telemetry())  # races the first
        await asyncio.sleep(0)  # the second call runs up to its own await
        sink.gate.set()
        await asyncio.gather(first, second)  # neither raises
        stats = overseer.telemetry.stats()
        self.assertEqual(stats["critical_written"], 2)  # each landed exactly once
        self.assertEqual(stats["critical_lost"], 0)
        self.assertEqual(sink.batches, 1)
        self.assertFalse(overseer.telemetry.active)
        self.assertFalse(overseer._telemetry_started)  # flipped once the drain RETURNED

    async def test_aclose_stops_telemetry_even_when_the_worker_step_is_cancelled(self) -> None:
        """The reviewer's rollback finding: aclose() ran stop_telemetry()
        only after stop_worker() returned normally — a cancellation at
        the drain propagated past the telemetry teardown, leaving the
        lanes armed under a closing database."""
        overseer, _database, _ = self._overseer()
        await overseer.start_persistence()
        self.assertTrue(overseer._telemetry_started)
        entered = asyncio.Event()

        async def hung_worker_stop() -> None:
            entered.set()
            await asyncio.Event().wait()

        with mock.patch.object(overseer, "stop_worker", hung_worker_stop):
            task = asyncio.create_task(overseer.aclose())
            try:
                await asyncio.wait_for(entered.wait(), timeout=2.0)
            except TimeoutError:
                self.fail("aclose never reached the worker step")
            task.cancel()  # the rollback task itself is cancelled
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(overseer.telemetry.active)  # the lanes stopped anyway
        self.assertFalse(overseer._telemetry_started)

    async def test_aclose_reports_deferred_incidents_when_the_rollback_is_cancelled(self) -> None:
        """The reviewer's refinement: the finally-teardown drains the
        lanes but never REPORTS the re-queued incidents — an interrupted
        rollback continues to database close in the caller's cleanup
        loop, so the re-queue would be a silent loss. aclose() now
        abandons them first, while the lanes are still armed."""
        overseer, database, _ = self._overseer()
        await overseer.start_persistence()
        overseer.evaluator._retry[:] = [
            Incident(
                severity=IncidentSeverity.MEDIUM,
                category="health",
                title="database is degraded",
            )
        ]
        entered = asyncio.Event()

        async def hung_worker_stop() -> None:
            entered.set()
            await asyncio.Event().wait()

        with mock.patch.object(overseer, "stop_worker", hung_worker_stop):
            task = asyncio.create_task(overseer.aclose())
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            task.cancel()  # the rollback task itself is cancelled
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(overseer.telemetry.active)  # the lanes stopped — and drained
        self.assertEqual(overseer.evaluator._retry, [])  # abandoned: never re-dropped silently
        dropped = [
            e
            for e in database.overseer_telemetry.entries
            if e.get("kind") == "incident_retry_dropped"
        ]
        self.assertEqual(len(dropped), 1)  # the loss record outlived the rollback
        self.assertEqual(dropped[0]["payload"]["dropped"], 1)
        self.assertIn("database is degraded", dropped[0]["payload"]["titles"])


if __name__ == "__main__":
    unittest.main()
