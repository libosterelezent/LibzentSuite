"""TaskScheduleRepository — the schedule persistence (migration v21).

Persistence ONLY (the task_executions precedent): recurrence timing,
misfire, rejection, and failure policy live in the timing engine
(core/task_runtime/scheduling.py); this repository validates the data
shape and keeps the schedule rows honest. Execution rows record what
happened; schedule rows describe what is INTENDED next (§9.1) — the
restart-recovery input the runtime reloads and recalculates from
(§9.3).

Every persisted write carries the row's REVISION (optimistic
concurrency, §9.4): the WHERE matches only the expected revision, a
successful write bumps it, and a rowcount of zero raises — a stale
write refuses rather than clobbering newer state. The JSON columns
follow the bounded-JSON discipline the execution trail set: an
oversized serialization becomes a parseable truncation marker, and
stored JSON that no longer parses never blocks a read or recovery.

All datetime parameters are UTC ISO-8601 strings (§3.2: persisted
schedule state is UTC; monotonic time never persists).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ..connection import DatabaseError
from .base import BaseRepository, row_to_dict

# the bounded-JSON, cap, and decode helpers are the Task Runtime
# persistence pair's SHARED policy (the v19 trail, the v21 schedules):
# imported from their owner rather than duplicated here — promoting
# them into base.py is a later-wave refactor that belongs to both
# files.
from .task_executions import _bounded_json, _capped, _decode_json

if TYPE_CHECKING:
    import aiosqlite

__all__ = ["TaskScheduleRepository"]

# INSERT OR REPLACE: one row per schedule id — its state IS the
# schedule's current truth (9.2). The scheduler refuses a duplicate
# id holding a LIVE schedule in memory, so a replace only ever
# re-incarnates a TERMINAL id: the 16.3 reactivation path.
_INSERT_SQL = """INSERT OR REPLACE INTO task_schedules
    (schedule_id, plugin_id, task_id, definition_version, account_id,
     payload_json, recurrence_json, retry_policy_json, state,
     created_at, updated_at, next_run_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

#: the state machine write — the WHERE carries the expected revision
#: (optimistic concurrency, §9.4) and the SET bumps it: a successful
#: write at revision N leaves the row at N+1
_TRANSITION_STATE_SQL = """UPDATE task_schedules
    SET state = ?, last_error = ?, revision = revision + 1, updated_at = ?
    WHERE schedule_id = ? AND revision = ?"""

_RECORD_DISPATCH_SQL = """UPDATE task_schedules
    SET next_run_at = ?, occurrence_count = ?, last_scheduled_at = ?,
        revision = revision + 1, updated_at = ?
    WHERE schedule_id = ? AND revision = ?"""

_RECORD_OUTCOME_SQL = """UPDATE task_schedules
    SET last_execution_id = ?, last_outcome_state = ?, last_dispatched_at = ?,
        next_run_at = ?, consecutive_rejections = ?,
        last_rejection_reason = ?, last_error = ?,
        revision = revision + 1, updated_at = ?
    WHERE schedule_id = ? AND revision = ?"""


def _utc_now() -> str:
    """The UTC ISO-8601 stamp schedule writes carry (§3.2: persisted
    schedule state is UTC; monotonic time never persists)."""
    return datetime.now(UTC).isoformat()


def _encode_json(value: Any, what: str) -> str:
    """Bounded JSON for one stored column: an unserializable value is a
    caller bug (ValueError — the task_executions contract); an
    oversized serialization becomes a parseable truncation marker,
    never sliced text."""
    try:
        text = json.dumps(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"schedule {what} is not JSON-serializable: {exc}") from exc
    return _bounded_json(text)


class TaskScheduleRepository(BaseRepository):
    """The schedule rows: create, read, and the revision-guarded
    writes (transition, dispatch, outcome)."""

    async def create(self, entry: dict[str, Any]) -> None:
        """Record one accepted schedule (the scheduling service's
        first write — durable acceptance, §10.3).

        The entry carries the task reference (plugin_id, task_id,
        definition_version), the account scope, the payload and
        recurrence as JSON-ready objects, the optional retry policy,
        the initial state, and the UTC ISO-8601 created_at / next_run_at
        stamps (next_run_at may be None: no next run yet). ``updated_at``
        defaults to ``created_at`` (the row's birth stamp). Raises
        ValueError for a non-dict entry or an unserializable
        payload/recurrence/retry policy; an oversized serialization is
        stored as a truncation marker (still valid JSON), never sliced
        text.
        """
        if not isinstance(entry, dict):
            raise ValueError(f"schedule entry must be a dict, got {type(entry).__name__}")
        payload_text = _encode_json(entry.get("payload") or {}, "payload")
        recurrence_text = _encode_json(entry.get("recurrence") or {}, "recurrence")
        retry_policy = entry.get("retry_policy")
        retry_text = (
            _encode_json(retry_policy, "retry policy") if retry_policy is not None else None
        )
        created_at = str(entry.get("created_at") or _utc_now())
        next_run = entry.get("next_run_at")
        account_id = entry.get("account_id")
        async with self._tx("create task schedule") as conn:
            await conn.execute(
                _INSERT_SQL,
                (
                    str(entry["schedule_id"]),
                    str(entry["plugin_id"]),
                    str(entry["task_id"]),
                    int(entry.get("definition_version", 1)),
                    # the column is genuinely nullable: a global-scope
                    # schedule stores NULL, never the '' sentinel the
                    # trail's NOT NULL identity columns use
                    account_id if account_id is None else str(account_id),
                    payload_text,
                    recurrence_text,
                    retry_text,
                    str(entry.get("state", "active")),
                    created_at,
                    str(entry.get("updated_at") or created_at),
                    next_run if next_run is None else str(next_run),
                ),
            )

    async def get(self, schedule_id: str) -> dict[str, Any] | None:
        """One schedule row (decoded), or None."""
        row = await self._fetch_one(
            "SELECT * FROM task_schedules WHERE schedule_id = ?",
            (str(schedule_id),),
            what="read task schedule",
        )
        return self._decoded(row) if row is not None else None

    async def list_schedules(
        self,
        *,
        state: str | None = None,
        plugin_id: str | None = None,
        account_id: str | None = None,
        due_before: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """The schedule rows matching the AND-ed filters, ordered by
        next_run_at ascending (SQLite's NULLs-first default).

        ``due_before`` is the RECOVERY QUERY's bound (§9.3): a UTC
        ISO-8601 stamp; only schedules whose next_run_at is at or
        before it match — a NULL next_run_at never matches (not due).
        ISO-8601 strings compare correctly lexicographically while
        the stamp format is uniform, which the runtime's one writer
        keeps.
        """
        limit = max(0, int(limit))
        sql = "SELECT * FROM task_schedules WHERE 1 = 1"
        params: list[Any] = []
        if state is not None:
            sql += " AND state = ?"
            params.append(str(state))
        if plugin_id is not None:
            sql += " AND plugin_id = ?"
            params.append(str(plugin_id))
        if account_id is not None:
            sql += " AND account_id = ?"
            params.append(str(account_id))
        if due_before is not None:
            sql += " AND next_run_at <= ?"
            params.append(str(due_before))
        sql += " ORDER BY next_run_at ASC LIMIT ?"
        params.append(limit)
        rows = await self._fetch_all(sql, params, what="read task schedules")
        return [self._decoded(row) for row in rows]

    async def transition_state(
        self, schedule_id: str, state: str, *, reason: str = "", revision: int
    ) -> None:
        """Apply one schedule state change (the state machine write).

        The runner owns the transition law (§3.3's states, §6's
        policies); this is the persistence projection. ``reason`` is
        the operator/policy explanation (why paused, blocked,
        cancelled) and lands in the row's last_error, written as
        given — '' clears it, echoing the prior value preserves it.
        Raises DatabaseError when the row is unknown or the revision
        is stale.
        """
        await self._revisioned_write(
            "transition task schedule",
            _TRANSITION_STATE_SQL,
            (str(state), _capped(reason, "reason"), _utc_now()),
            schedule_id,
            revision,
        )

    async def record_dispatch(
        self,
        schedule_id: str,
        *,
        next_run_at: str,
        occurrence_count: int,
        last_scheduled_at: str,
        revision: int,
    ) -> None:
        """Record one occurrence's submission (the dispatch write).

        The occurrence has been submitted through the runner's normal
        path (§9.1's occurrence identity): ``occurrence_count`` is the
        count AFTER this occurrence, ``last_scheduled_at`` the time it
        was scheduled for, ``next_run_at`` the next occurrence's time
        (a rejection backoff's retry time rides the same column). All
        stamps are UTC ISO-8601. Raises DatabaseError when the row is
        unknown or the revision is stale.
        """
        await self._revisioned_write(
            "record task schedule dispatch",
            _RECORD_DISPATCH_SQL,
            (str(next_run_at), int(occurrence_count), str(last_scheduled_at), _utc_now()),
            schedule_id,
            revision,
        )

    async def record_outcome(
        self,
        schedule_id: str,
        *,
        last_execution_id: str,
        last_outcome_state: str,
        last_dispatched_at: str,
        next_run_at: str | None,
        consecutive_rejections: int = 0,
        last_rejection_reason: str = "",
        last_error: str = "",
        revision: int,
    ) -> None:
        """Record what the last dispatch-or-refusal produced (the
        outcome + next-run write).

        A terminal outcome carries its execution's id and state and
        the next occurrence's time. A REFUSED admission (§6.1: no
        execution row exists) carries the rejection counters instead —
        ``consecutive_rejections``, ``last_rejection_reason``, and the
        backoff retry time as ``next_run_at`` — with empty execution
        identity. Every field is written as given: '' clears, echoing
        the prior value preserves it (the caller read the row for the
        revision anyway). ``next_run_at`` None means no next run (the
        schedule's end). Raises DatabaseError when the row is unknown
        or the revision is stale.
        """
        next_run = next_run_at if next_run_at is None else str(next_run_at)
        await self._revisioned_write(
            "record task schedule outcome",
            _RECORD_OUTCOME_SQL,
            (
                str(last_execution_id),
                str(last_outcome_state),
                str(last_dispatched_at),
                next_run,
                int(consecutive_rejections),
                _capped(last_rejection_reason, "rejection reason"),
                _capped(last_error, "error"),
                _utc_now(),
            ),
            schedule_id,
            revision,
        )

    async def _revisioned_write(
        self,
        what: str,
        sql: str,
        params: tuple[Any, ...],
        schedule_id: str,
        revision: int,
    ) -> None:
        """One revision-guarded write: the WHERE carries the expected
        revision (optimistic concurrency, §9.4) and a rowcount of zero
        REFUSES — the schedule changed underneath, and clobbering the
        newer state would silently lose a dispatch or a transition. A
        successful write bumps the row's revision, so the next writer
        re-reads it. Raises DatabaseError for an unknown id too (the
        package's rowcount-zero convention: staying silent would hide
        caller bugs).
        """
        async with (
            self._tx(what) as conn,
            conn.execute(sql, (*params, str(schedule_id), int(revision))) as cur,
        ):
            if cur.rowcount == 0:
                # the UPDATE filtered the row out: unknown id, or a
                # revision another writer already moved — say which
                async with conn.execute(
                    "SELECT revision FROM task_schedules WHERE schedule_id = ?",
                    (str(schedule_id),),
                ) as probe:
                    row = await probe.fetchone()
                if row is None:
                    raise DatabaseError(f"no task schedule row for id {schedule_id!r}")
                raise DatabaseError(
                    f"stale revision for task schedule {schedule_id!r}: expected"
                    f" {int(revision)}, found {row['revision']}"
                    f" — the schedule changed underneath"
                )

    def _decoded(self, row: aiosqlite.Row) -> dict[str, Any]:
        """Row -> plain dict with the JSON columns decoded — never
        raising on stored JSON that no longer parses."""
        out = row_to_dict(row)
        out["payload"] = _decode_json(out.pop("payload_json"), {}, "task schedule payload")
        out["recurrence"] = _decode_json(out.pop("recurrence_json"), {}, "task schedule recurrence")
        out["retry_policy"] = _decode_json(
            out.pop("retry_policy_json"), None, "task schedule retry policy"
        )
        return out
