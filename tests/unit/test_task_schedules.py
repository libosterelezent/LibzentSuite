"""Task schedule repository and type tests (migration v21).

Deterministic and offline over a disposable file database. Covers the
recurrence validation contract (§3.2), the schedule state enum's wire
values and terminal law, the domain record's composition, the
create/get round-trip with decoded JSON columns, the recovery query's
filters and due ordering, the revision-guarded writes
(transition/dispatch/outcome — optimistic concurrency, §9.4), restart
survival, and the bounded-JSON discipline. NEVER touches the real
``state/`` directory.
"""

from __future__ import annotations

import math
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from libzentsuite.core import task_runtime
from libzentsuite.core.task_runtime.definitions import TaskReference
from libzentsuite.core.task_runtime.schedules import (
    MisfirePolicy,
    Recurrence,
    RecurrenceMode,
    ScheduleFailurePolicy,
    ScheduleOperationResult,
    ScheduleRejectionPolicy,
    ScheduleSubmission,
    TaskSchedule,
    TaskScheduleState,
)
from libzentsuite.database.connection import DatabaseError
from libzentsuite.database.db import Database
from libzentsuite.database.repositories.task_schedules import TaskScheduleRepository


class _DbCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="task-sched-")
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "schedules.db")

    async def asyncSetUp(self) -> None:
        self.db = Database(self.path)
        await self.db.connect()
        # wired directly: the Database attribute arrives with the
        # Stage-4 wiring wave; the repository itself is complete here
        self.repo = TaskScheduleRepository(self.db)
        self.addCleanup(self._close)

    async def _close(self) -> None:
        await self.db.close()

    async def _reopen(self) -> TaskScheduleRepository:
        """A FRESH Database over the same file (restart survival)."""
        await self.db.close()
        self.db = Database(self.path)
        await self.db.connect()
        self.repo = TaskScheduleRepository(self.db)
        return self.repo


def _entry(**overrides: Any) -> dict[str, Any]:
    """The canonical write-side entry (UTC ISO-8601 stamps)."""
    base = {
        "schedule_id": "sched-001",
        "plugin_id": "example_plugin",
        "task_id": "collect_data",
        "definition_version": 2,
        "account_id": "alpha",
        "payload": {"target": "example"},
        "recurrence": {"every_s": 60.0, "mode": "fixed_delay"},
        "retry_policy": {"max_attempts": 3},
        "state": "active",
        "created_at": "2026-12-05T10:00:00+00:00",
        "next_run_at": "2026-12-05T10:01:00+00:00",
    }
    base.update(overrides)
    return base


class RecurrenceValidationTests(unittest.TestCase):
    """§3.2's fail-fast contract: malformed declarations are
    programmer errors (ValueError), never silent schedules."""

    def test_defaults(self) -> None:
        recurrence = Recurrence(every_s=60.0)
        self.assertIs(recurrence.mode, RecurrenceMode.FIXED_DELAY)
        self.assertIs(recurrence.misfire_policy, MisfirePolicy.COALESCE)
        self.assertIs(recurrence.rejection_policy, ScheduleRejectionPolicy.RETRY)
        self.assertIs(recurrence.failure_policy, ScheduleFailurePolicy.CONTINUE)
        self.assertEqual(recurrence.max_dispatch_backoff_s, 300.0)
        self.assertEqual(recurrence.max_consecutive_rejections, 5)
        self.assertIsNone(recurrence.starts_at)
        self.assertIsNone(recurrence.ends_at)

    def test_nonpositive_every_s_rejected(self) -> None:
        for bad in (0, -5):
            with self.assertRaises(ValueError):
                Recurrence(every_s=bad)

    def test_nonfinite_every_s_rejected(self) -> None:
        for bad in (math.inf, -math.inf, math.nan):
            with self.assertRaises(ValueError):
                Recurrence(every_s=bad)

    def test_nonpositive_backoff_and_rejections_rejected(self) -> None:
        with self.assertRaises(ValueError):
            Recurrence(every_s=60.0, max_dispatch_backoff_s=0.0)
        with self.assertRaises(ValueError):
            Recurrence(every_s=60.0, max_consecutive_rejections=0)

    def test_naive_datetimes_rejected(self) -> None:
        naive = datetime(2026, 12, 5, 10, 0, 0)
        with self.assertRaises(ValueError):
            Recurrence(every_s=60.0, starts_at=naive)
        with self.assertRaises(ValueError):
            Recurrence(every_s=60.0, ends_at=naive)

    def test_non_datetime_values_rejected(self) -> None:
        with self.assertRaises(ValueError):
            Recurrence(every_s=60.0, starts_at="2026-12-05T10:00:00+00:00")  # type: ignore[arg-type]

    def test_ends_at_not_after_starts_at_rejected(self) -> None:
        start = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
        with self.assertRaises(ValueError):
            Recurrence(every_s=60.0, starts_at=start, ends_at=start)
        with self.assertRaises(ValueError):
            Recurrence(every_s=60.0, starts_at=start, ends_at=start - timedelta(seconds=1))

    def test_aware_window_accepted(self) -> None:
        start = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
        end = start + timedelta(hours=1)
        recurrence = Recurrence(every_s=60.0, starts_at=start, ends_at=end)
        self.assertEqual(recurrence.starts_at, start)
        self.assertEqual(recurrence.ends_at, end)


class ScheduleEnumTests(unittest.TestCase):
    """The wire vocabulary (StrEnum values are the persisted strings)
    and the terminal law (§3.3)."""

    def test_wire_values(self) -> None:
        self.assertEqual(RecurrenceMode.FIXED_DELAY, "fixed_delay")
        self.assertEqual(RecurrenceMode.FIXED_RATE, "fixed_rate")
        self.assertEqual(MisfirePolicy.SKIP, "skip")
        self.assertEqual(MisfirePolicy.COALESCE, "coalesce")
        self.assertEqual(ScheduleRejectionPolicy.RETRY, "retry")
        self.assertEqual(ScheduleRejectionPolicy.PAUSE, "pause")
        self.assertEqual(ScheduleRejectionPolicy.STOP, "stop")
        self.assertEqual(ScheduleFailurePolicy.CONTINUE, "continue")
        self.assertEqual(ScheduleFailurePolicy.PAUSE, "pause")
        self.assertEqual(ScheduleFailurePolicy.STOP, "stop")
        self.assertEqual(TaskScheduleState.ACTIVE, "active")
        self.assertEqual(TaskScheduleState.PAUSED, "paused")
        self.assertEqual(TaskScheduleState.CANCELLED, "cancelled")
        self.assertEqual(TaskScheduleState.COMPLETED, "completed")
        self.assertEqual(TaskScheduleState.BLOCKED, "blocked")

    def test_is_terminal(self) -> None:
        self.assertTrue(TaskScheduleState.CANCELLED.is_terminal)
        self.assertTrue(TaskScheduleState.COMPLETED.is_terminal)
        self.assertFalse(TaskScheduleState.ACTIVE.is_terminal)
        self.assertFalse(TaskScheduleState.PAUSED.is_terminal)
        # blocked awaits an explicit resolution — never a silent exit
        self.assertFalse(TaskScheduleState.BLOCKED.is_terminal)


class TaskScheduleRecordTests(unittest.TestCase):
    """The domain record composes the shipped contracts: the pinned
    TaskReference, the recurrence, the retry policy, and the last
    execution's state (the runtime field-type imports)."""

    def test_record_constructs_with_the_pinned_reference(self) -> None:
        from libzentsuite.core.task_runtime.execution import TaskExecutionState
        from libzentsuite.core.task_runtime.retry import RetryPolicy

        start = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
        schedule = TaskSchedule(
            schedule_id="sched-001",
            definition=TaskReference(plugin_id="example_plugin", task_id="collect_data", version=2),
            plugin_id="example_plugin",
            account_id=None,
            payload={"target": "example"},
            recurrence=Recurrence(every_s=60.0, starts_at=start),
            retry_policy=RetryPolicy(max_attempts=3),
            state=TaskScheduleState.ACTIVE,
            created_at=start,
            next_run_at=start,
            occurrence_count=0,
            consecutive_rejections=0,
            last_execution_id=None,
            last_outcome_state=TaskExecutionState.SUCCEEDED,
        )
        self.assertEqual(schedule.definition.version, 2)
        self.assertEqual(schedule.definition.key, ("example_plugin", "collect_data"))
        self.assertIs(schedule.state, TaskScheduleState.ACTIVE)
        self.assertEqual(schedule.payload, {"target": "example"})
        self.assertEqual(schedule.retry_policy.max_attempts, 3)
        self.assertEqual(schedule.last_outcome_state, TaskExecutionState.SUCCEEDED)

    def test_submission_and_operation_results_carry_the_contract(self) -> None:
        start = datetime(2026, 12, 5, 10, 1, 0, tzinfo=UTC)
        accepted = ScheduleSubmission(
            accepted=True,
            schedule_id="sched-001",
            state=TaskScheduleState.ACTIVE,
            next_run_at=start,
        )
        self.assertIsNone(accepted.rejection_reason)
        refused = ScheduleSubmission(
            accepted=False,
            schedule_id=None,
            state=None,
            next_run_at=None,
            rejection_reason="recurrence is not permitted",
        )
        self.assertFalse(refused.accepted)
        self.assertEqual(refused.rejection_reason, "recurrence is not permitted")
        result = ScheduleOperationResult(
            accepted=True, schedule_id="sched-001", state=TaskScheduleState.PAUSED
        )
        self.assertIsNone(result.reason)
        self.assertEqual(result.state, TaskScheduleState.PAUSED)


class PackageExportTests(unittest.TestCase):
    """The package facade re-exports the schedule contract (the
    interfaces import from libzentsuite.core.task_runtime)."""

    def test_exports_resolve(self) -> None:
        for name in (
            "MisfirePolicy",
            "Recurrence",
            "RecurrenceMode",
            "ScheduleFailurePolicy",
            "ScheduleOperationResult",
            "ScheduleRejectionPolicy",
            "ScheduleSubmission",
            "TaskSchedule",
            "TaskScheduleState",
            "TaskScheduleBlocked",
            "TaskScheduleCancelled",
            "TaskScheduleCompleted",
            "TaskScheduleCreated",
            "TaskScheduleDue",
            "TaskScheduleMisfire",
            "TaskScheduleOccurrenceRejected",
            "TaskScheduleOccurrenceSubmitted",
            "TaskSchedulePaused",
            "TaskScheduleResumed",
        ):
            self.assertTrue(hasattr(task_runtime, name), name)


class TaskScheduleRoundTripTests(_DbCase):
    async def test_create_and_get_round_trip(self) -> None:
        await self.repo.create(_entry())
        row = await self.repo.get("sched-001")
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["plugin_id"], "example_plugin")
        self.assertEqual(row["task_id"], "collect_data")
        self.assertEqual(row["definition_version"], 2)
        self.assertEqual(row["state"], "active")
        self.assertEqual(row["payload"], {"target": "example"})
        self.assertEqual(row["recurrence"], {"every_s": 60.0, "mode": "fixed_delay"})
        self.assertEqual(row["retry_policy"], {"max_attempts": 3})
        self.assertEqual(row["created_at"], "2026-12-05T10:00:00+00:00")
        self.assertEqual(row["next_run_at"], "2026-12-05T10:01:00+00:00")
        self.assertEqual(row["occurrence_count"], 0)
        self.assertEqual(row["consecutive_rejections"], 0)
        self.assertEqual(row["revision"], 1)
        self.assertIsNone(row["last_execution_id"])

    async def test_get_unknown_returns_none(self) -> None:
        self.assertIsNone(await self.repo.get("nonexistent"))

    async def test_nullable_columns_round_trip(self) -> None:
        await self.repo.create(_entry(account_id=None, retry_policy=None, next_run_at=None))
        row = await self.repo.get("sched-001")
        assert row is not None
        self.assertIsNone(row["account_id"])
        self.assertIsNone(row["retry_policy"])
        self.assertIsNone(row["next_run_at"])

    async def test_non_dict_entry_rejected(self) -> None:
        with self.assertRaises(ValueError):
            await self.repo.create("not a dict")  # type: ignore[arg-type]

    async def test_unserializable_recurrence_rejected(self) -> None:
        with self.assertRaises(ValueError):
            await self.repo.create(_entry(recurrence={"bad": object()}))

    async def test_unserializable_payload_rejected(self) -> None:
        with self.assertRaises(ValueError):
            await self.repo.create(_entry(payload={"bad": object()}))


class TaskScheduleListTests(_DbCase):
    async def test_state_and_plugin_filters_and_together(self) -> None:
        await self.repo.create(_entry(schedule_id="a", plugin_id="plugin_a", state="active"))
        await self.repo.create(_entry(schedule_id="b", plugin_id="plugin_b", state="active"))
        await self.repo.create(_entry(schedule_id="c", plugin_id="plugin_a", state="paused"))
        rows = await self.repo.list_schedules(state="active")
        self.assertEqual([r["schedule_id"] for r in rows], ["a", "b"])
        rows = await self.repo.list_schedules(plugin_id="plugin_a")
        self.assertEqual([r["schedule_id"] for r in rows], ["a", "c"])
        rows = await self.repo.list_schedules(state="active", plugin_id="plugin_a")
        self.assertEqual([r["schedule_id"] for r in rows], ["a"])

    async def test_account_filter(self) -> None:
        await self.repo.create(_entry(schedule_id="scoped", account_id="alpha"))
        await self.repo.create(_entry(schedule_id="global", account_id=None))
        rows = await self.repo.list_schedules(account_id="alpha")
        self.assertEqual([r["schedule_id"] for r in rows], ["scoped"])
        rows = await self.repo.list_schedules(account_id="beta")
        self.assertEqual(rows, [])

    async def test_due_before_orders_by_next_run_at(self) -> None:
        # the recovery query (§9.3): active and due, earliest first
        await self.repo.create(_entry(schedule_id="late", next_run_at="2026-12-05T12:00:00+00:00"))
        await self.repo.create(_entry(schedule_id="first", next_run_at="2026-12-05T10:00:00+00:00"))
        await self.repo.create(_entry(schedule_id="mid", next_run_at="2026-12-05T11:00:00+00:00"))
        await self.repo.create(
            _entry(schedule_id="paused", state="paused", next_run_at="2026-12-05T09:00:00+00:00")
        )
        await self.repo.create(_entry(schedule_id="no-next", next_run_at=None))
        rows = await self.repo.list_schedules(
            state="active", due_before="2026-12-05T11:30:00+00:00"
        )
        self.assertEqual([r["schedule_id"] for r in rows], ["first", "mid"])

    async def test_limit_bounds_the_result(self) -> None:
        for n in range(5):
            await self.repo.create(_entry(schedule_id=f"s-{n}"))
        rows = await self.repo.list_schedules(limit=3)
        self.assertEqual(len(rows), 3)


class TaskScheduleTransitionTests(_DbCase):
    async def test_legal_transition_bumps_state_and_revision(self) -> None:
        await self.repo.create(_entry())
        await self.repo.transition_state("sched-001", "paused", reason="operator pause", revision=1)
        row = await self.repo.get("sched-001")
        assert row is not None
        self.assertEqual(row["state"], "paused")
        self.assertEqual(row["last_error"], "operator pause")
        self.assertEqual(row["revision"], 2)

    async def test_stale_revision_refused_and_row_unchanged(self) -> None:
        await self.repo.create(_entry())
        await self.repo.transition_state("sched-001", "paused", revision=1)
        with self.assertRaises(DatabaseError) as ctx:
            await self.repo.transition_state("sched-001", "active", revision=1)
        self.assertIn("stale revision", str(ctx.exception))
        row = await self.repo.get("sched-001")
        assert row is not None
        self.assertEqual(row["state"], "paused")  # the newer state stands
        self.assertEqual(row["revision"], 2)

    async def test_unknown_schedule_raises(self) -> None:
        with self.assertRaises(DatabaseError):
            await self.repo.transition_state("no-such", "paused", revision=1)


class TaskScheduleDispatchOutcomeTests(_DbCase):
    async def test_record_dispatch_round_trip(self) -> None:
        await self.repo.create(_entry())
        await self.repo.record_dispatch(
            "sched-001",
            next_run_at="2026-12-05T11:00:00+00:00",
            occurrence_count=1,
            last_scheduled_at="2026-12-05T10:59:00+00:00",
            revision=1,
        )
        row = await self.repo.get("sched-001")
        assert row is not None
        self.assertEqual(row["occurrence_count"], 1)
        self.assertEqual(row["next_run_at"], "2026-12-05T11:00:00+00:00")
        self.assertEqual(row["last_scheduled_at"], "2026-12-05T10:59:00+00:00")
        self.assertEqual(row["revision"], 2)

    async def test_record_outcome_round_trip(self) -> None:
        await self.repo.create(_entry())
        await self.repo.record_dispatch(
            "sched-001",
            next_run_at="2026-12-05T11:00:00+00:00",
            occurrence_count=1,
            last_scheduled_at="2026-12-05T10:59:00+00:00",
            revision=1,
        )
        await self.repo.record_outcome(
            "sched-001",
            last_execution_id="exec-007",
            last_outcome_state="succeeded",
            last_dispatched_at="2026-12-05T11:00:05+00:00",
            next_run_at="2026-12-05T11:01:05+00:00",
            revision=2,
        )
        row = await self.repo.get("sched-001")
        assert row is not None
        self.assertEqual(row["last_execution_id"], "exec-007")
        self.assertEqual(row["last_outcome_state"], "succeeded")
        self.assertEqual(row["last_dispatched_at"], "2026-12-05T11:00:05+00:00")
        self.assertEqual(row["next_run_at"], "2026-12-05T11:01:05+00:00")
        self.assertEqual(row["consecutive_rejections"], 0)
        self.assertEqual(row["revision"], 3)

    async def test_record_outcome_carries_the_rejection_counters(self) -> None:
        # §6.1: a refused admission writes the counter, the reason, and
        # the backoff retry time — no execution row exists
        await self.repo.create(_entry())
        await self.repo.record_outcome(
            "sched-001",
            last_execution_id="",
            last_outcome_state="",
            last_dispatched_at="",
            next_run_at="2026-12-05T10:00:08+00:00",
            consecutive_rejections=3,
            last_rejection_reason="queue bound reached",
            revision=1,
        )
        row = await self.repo.get("sched-001")
        assert row is not None
        self.assertEqual(row["consecutive_rejections"], 3)
        self.assertEqual(row["last_rejection_reason"], "queue bound reached")
        self.assertEqual(row["next_run_at"], "2026-12-05T10:00:08+00:00")
        self.assertEqual(row["revision"], 2)

    async def test_record_outcome_null_next_run_completes(self) -> None:
        await self.repo.create(_entry())
        await self.repo.record_outcome(
            "sched-001",
            last_execution_id="exec-007",
            last_outcome_state="succeeded",
            last_dispatched_at="2026-12-05T11:00:05+00:00",
            next_run_at=None,
            revision=1,
        )
        row = await self.repo.get("sched-001")
        assert row is not None
        self.assertIsNone(row["next_run_at"])

    async def test_stale_revision_refused_on_dispatch_and_outcome(self) -> None:
        await self.repo.create(_entry())
        with self.assertRaises(DatabaseError):
            await self.repo.record_dispatch(
                "sched-001",
                next_run_at="2026-12-05T11:00:00+00:00",
                occurrence_count=1,
                last_scheduled_at="2026-12-05T10:59:00+00:00",
                revision=7,
            )
        with self.assertRaises(DatabaseError):
            await self.repo.record_outcome(
                "sched-001",
                last_execution_id="exec-007",
                last_outcome_state="succeeded",
                last_dispatched_at="2026-12-05T11:00:05+00:00",
                next_run_at="2026-12-05T11:01:05+00:00",
                revision=7,
            )
        row = await self.repo.get("sched-001")
        assert row is not None
        self.assertEqual(row["occurrence_count"], 0)  # neither write landed


class TaskScheduleRestartTests(_DbCase):
    async def test_rows_survive_restart(self) -> None:
        await self.repo.create(_entry())
        await self.repo.record_dispatch(
            "sched-001",
            next_run_at="2026-12-05T11:00:00+00:00",
            occurrence_count=1,
            last_scheduled_at="2026-12-05T10:59:00+00:00",
            revision=1,
        )
        repo2 = await self._reopen()
        row = await repo2.get("sched-001")
        assert row is not None
        self.assertEqual(row["state"], "active")
        self.assertEqual(row["occurrence_count"], 1)
        self.assertEqual(row["revision"], 2)
        due = await repo2.list_schedules(state="active", due_before="2026-12-05T23:59:00+00:00")
        self.assertEqual([r["schedule_id"] for r in due], ["sched-001"])


class TaskScheduleBoundedJsonTests(_DbCase):
    """The cap bounds the STRUCTURE, never the text (the execution
    trail's policy): an oversized serialization is stored as a
    parseable truncation marker, and stored JSON that no longer parses
    never blocks a read or recovery."""

    async def test_oversized_payload_stored_as_marker(self) -> None:
        await self.repo.create(_entry(payload={"blob": "x" * 5000}))
        row = await self.repo.get("sched-001")
        assert row is not None
        self.assertIsInstance(row["payload"], dict)
        self.assertIs(row["payload"]["_truncated"], True)
        self.assertGreater(row["payload"]["bytes"], 2000)

    async def test_invalid_stored_json_never_blocks_reads(self) -> None:
        # simulate a row written before the marker policy: sliced,
        # unparseable recurrence text in the middle of a good row
        await self.repo.create(_entry())
        await self.db.connection.execute(
            "UPDATE task_schedules SET recurrence_json = ? WHERE schedule_id = ?",
            ('{"every_s": ', "sched-001"),
        )
        row = await self.repo.get("sched-001")
        assert row is not None
        self.assertEqual(row["recurrence"], {"_invalid": True})
        rows = await self.repo.list_schedules(state="active")
        self.assertEqual(len(rows), 1)


if __name__ == "__main__":
    unittest.main()
