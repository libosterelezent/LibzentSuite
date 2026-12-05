"""TaskExecutionRepository — the execution trail persistence (v19).

Persistence ONLY: lifecycle semantics live in the runner
(core/task_runtime/runner.py); this repo validates the data shape and
keeps the trail honest. The map's verdict #5: a NEW execution table,
not task_history — different domain (the scheduler's dispatch vs the
runner's execution record).

References, never callables: every row stores the task reference
(plugin_id, task_id, definition_version) — recovery resolves it
through the registry. Payloads and results are bounded JSON.
"""

from __future__ import annotations

import json
import logging
import time
from typing import TYPE_CHECKING, Any

from ..connection import DatabaseError
from .base import BaseRepository, row_to_dict

if TYPE_CHECKING:
    import aiosqlite

LOG = logging.getLogger("libzent.database")

__all__ = ["TaskExecutionRepository"]

_INSERT_SQL = """INSERT INTO task_executions
    (id, plugin_id, task_id, definition_version, account_id, state,
     payload_json, result_json, error, correlation_id,
     workspace_execution_id, requested_by, idempotency_key,
     attempt_count, created_at, schedule_id, occurrence_number)
    VALUES (?, ?, ?, ?, ?, ?, ?, 'null', '', ?, ?, ?, ?, 1, ?, ?, ?)"""

# Terminal states mirror core/task_runtime/execution.py's TERMINAL_STATES
# (succeeded/failed/timed_out/cancelled/interrupted/rejected) as SQL
# literals: terminal history is append-only (11.1), so a transition never
# rewrites a completed row — and the SQL stays self-contained.
_UPDATE_STATE_SQL = """UPDATE task_executions
    SET state = ?, error = ?, result_json = ?,
        started_at = COALESCE(started_at, ?),
        completed_at = COALESCE(completed_at, ?),
        attempt_count = COALESCE(?, attempt_count)
    WHERE id = ? AND state NOT IN (
        'succeeded', 'failed', 'timed_out', 'cancelled',
        'interrupted', 'rejected')"""

_MAX_TEXT = 2000


def _capped(value: str, what: str) -> str:
    """Bounded text: the trail stays small; the error field carries
    the reason, not the novel."""
    text = str(value or "")
    if len(text) > _MAX_TEXT:
        return text[:_MAX_TEXT]
    return text


def _bounded_json(text: str) -> str:
    """Bounded JSON that still parses: an oversized serialization is
    replaced by a truncation marker, never sliced mid-JSON (sliced
    text cannot be decoded, and one unreadable row would break
    recent()/recoverable() — the restart-recovery input)."""
    if len(text) > _MAX_TEXT:
        return json.dumps({"_truncated": True, "bytes": len(text)})
    return text


def _decode_json(raw: str | None, fallback: Any, context: str) -> Any:
    """Decode one stored JSON column, never raising.

    Text that no longer parses (a row written before the marker policy
    sliced its JSON) degrades to a marked value — visible in the row
    and the log — so one damaged row never blocks a read or recovery.
    Empty or missing keeps the column's natural default.
    """
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except ValueError:
        LOG.warning("corrupt JSON in %s; marking the value _invalid", context)
        return {"_invalid": True}


class TaskExecutionRepository(BaseRepository):
    """The task execution trail: append, transition, read."""

    async def create(self, entry: dict[str, Any]) -> None:
        """Record one accepted execution (the runner's first write).

        The entry carries the task reference (plugin_id, task_id,
        definition_version), the identity fields, and the payload. The
        state starts at whatever the runner accepted (typically
        'queued'). Raises ValueError for a non-dict entry or an
        unserializable payload; an oversized payload is stored as a
        truncation marker (still valid JSON), never sliced text.
        """
        if not isinstance(entry, dict):
            raise ValueError(f"execution entry must be a dict, got {type(entry).__name__}")
        payload = entry.get("payload") or {}
        try:
            payload_text = json.dumps(payload)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"execution payload is not JSON-serializable: {exc}") from exc
        async with self._tx("create task execution") as conn:
            await conn.execute(
                _INSERT_SQL,
                (
                    str(entry["id"]),
                    str(entry["plugin_id"]),
                    str(entry["task_id"]),
                    int(entry.get("definition_version", 1)),
                    # the nullable identity fields land as '': an explicit
                    # None must not become the string "None" (an account
                    # literally named "None", one shared idempotency key)
                    str(entry.get("account_id") or ""),
                    str(entry.get("state", "queued")),
                    _bounded_json(payload_text),
                    str(entry.get("correlation_id") or ""),
                    str(entry.get("workspace_execution_id") or ""),
                    str(entry.get("requested_by") or ""),
                    str(entry.get("idempotency_key") or ""),
                    float(entry.get("created_at") or time.time()),
                    # the occurrence identity (v21): NULL for manual
                    # submissions; the schedule's id + occurrence
                    # number for scheduled ones — the UNIQUE index on
                    # the pair is the duplicate-dispatch guard
                    entry.get("schedule_id"),
                    entry.get("occurrence_number"),
                ),
            )

    async def transition(
        self,
        execution_id: str,
        state: str,
        *,
        error: str = "",
        result: Any = None,
        started_at: float | None = None,
        completed_at: float | None = None,
        attempt_count: int | None = None,
    ) -> None:
        """Apply one lifecycle transition (the runner's state write).

        The runner owns all transitions (§11.2); this is the
        persistence projection — one row, one update. The timestamps
        ride COALESCE so only the first non-None sticks, and
        attempt_count follows the same rule (the insert's 1 stands
        until a retry's real count replaces it).

        Terminal history is append-only (§11.1): the UPDATE matches
        only non-terminal rows, so a late or reordered write can never
        rewrite a completed entry. Raises DatabaseError when the row
        is unknown or already terminal — the package's rowcount-zero
        convention (staying silent would hide caller bugs).
        """
        try:
            result_text = json.dumps(result) if result is not None else "null"
        except (TypeError, ValueError):
            result_text = '"<unserializable>"'
        async with (
            self._tx("transition task execution") as conn,
            conn.execute(
                _UPDATE_STATE_SQL,
                (
                    str(state),
                    _capped(error, "error"),
                    _bounded_json(result_text),
                    started_at,
                    completed_at,
                    int(attempt_count) if attempt_count is not None else None,
                    str(execution_id),
                ),
            ) as cur,
        ):
            if cur.rowcount == 0:
                # the UPDATE filtered the row out: unknown id, or a
                # terminal row the WHERE clause protects — say which
                async with conn.execute(
                    "SELECT state FROM task_executions WHERE id = ?",
                    (str(execution_id),),
                ) as probe:
                    row = await probe.fetchone()
                if row is None:
                    raise DatabaseError(f"no task execution row for id {execution_id!r}")
                raise DatabaseError(
                    f"task execution {execution_id!r} is already terminal"
                    f" ({row['state']!r}); the trail is append-only"
                )

    async def get(self, execution_id: str) -> dict[str, Any] | None:
        """One execution row (decoded), or None."""
        row = await self._fetch_one(
            "SELECT * FROM task_executions WHERE id = ?",
            (str(execution_id),),
            what="read task execution",
        )
        return self._decoded(row) if row is not None else None

    async def recent(
        self,
        limit: int = 100,
        *,
        plugin_id: str | None = None,
        task_id: str | None = None,
        account_id: str | None = None,
        state: str | None = None,
    ) -> list[dict[str, Any]]:
        """The newest executions (oldest-first tail, the package
        convention), filters AND-ed."""
        limit = max(0, int(limit))
        sql = "SELECT * FROM task_executions WHERE 1 = 1"
        params: list[Any] = []
        if plugin_id is not None:
            sql += " AND plugin_id = ?"
            params.append(str(plugin_id))
        if task_id is not None:
            sql += " AND task_id = ?"
            params.append(str(task_id))
        if account_id is not None:
            sql += " AND account_id = ?"
            params.append(str(account_id))
        if state is not None:
            sql += " AND state = ?"
            params.append(str(state))
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        rows = await self._fetch_all(sql, params, what="read task executions")
        return [self._decoded(row) for row in reversed(rows)]

    async def recoverable(self, *, state: str = "running") -> list[dict[str, Any]]:
        """Non-terminal executions in the given state — the restart
        recovery input (the map's verdict #5: requeue-safe 'queued'
        work, 'running' work marked interrupted)."""
        rows = await self._fetch_all(
            "SELECT * FROM task_executions WHERE state = ? ORDER BY created_at ASC",
            (str(state),),
            what="read recoverable task executions",
        )
        return [self._decoded(row) for row in rows]

    async def max_id(self) -> int:
        """The count of stored executions (the odometer)."""
        row = await self._fetch_one(
            "SELECT COUNT(*) AS n FROM task_executions",
            what="count task executions",
        )
        return int(row["n"]) if row is not None else 0

    def _decoded(self, row: aiosqlite.Row) -> dict[str, Any]:
        """Row -> plain dict with the JSON columns decoded — never
        raising on stored JSON that no longer parses."""
        out = row_to_dict(row)
        out["payload"] = _decode_json(out.pop("payload_json"), {}, "task execution payload")
        out["result"] = _decode_json(out.pop("result_json"), None, "task execution result")
        return out
