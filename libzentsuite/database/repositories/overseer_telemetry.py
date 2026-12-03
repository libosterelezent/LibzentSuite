"""OverseerTelemetryRepository — the bounded telemetry trail (v18).

Persistence ONLY: ingestion semantics (bounded queues, critical-lane
priority, drop observability) live in core/overseer/telemetry.py, which
writes through here exactly the way LogService/AuditRecorder write
through their repositories — ``add``/``add_many`` are the PersistQueue
contract, keep-newest pruning applies on every write, and rows are
plain dicts (``ts``/``source``/``kind``/``severity``/``account``/
``correlation_id``/``payload``).

``payload`` is a small summary the overseer itself builds — counters,
ids, state names. It is capped at serialization time (2000 chars of
JSON) so a runaway producer cannot bloat the trail; message content and
credentials never ride here (the data-flow contract's "do not
indiscriminately collect payloads" rule).
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

from libzentsuite.core.errors import DatabaseError

from .base import BaseRepository, loads_tolerant

if TYPE_CHECKING:
    import aiosqlite

    from libzentsuite.database.db import Database

__all__ = ["OverseerTelemetryRepository"]

_INSERT_SQL = """INSERT INTO overseer_telemetry
    (ts, source, kind, severity, account, correlation_id, payload_json)
    VALUES (?, ?, ?, ?, ?, ?, ?)"""

#: payload cap in characters (the logs' message cap — rich enough for
#: counters + ids, bounded against runaway producers)
_PAYLOAD_CAP = 2000


def _row(entry: dict[str, Any]) -> tuple[Any, ...]:
    """dict -> INSERT parameter tuple (shape-checked, defaults safe)."""
    if not isinstance(entry, dict):
        raise DatabaseError(f"telemetry entry must be a dict, got {type(entry).__name__}")
    payload = entry.get("payload")
    if payload is None:
        payload_text = "{}"
    else:
        try:
            payload_text = json.dumps(payload)
        except (TypeError, ValueError) as exc:
            raise DatabaseError(f"telemetry payload is not JSON-serializable: {exc}") from exc
    return (
        float(entry.get("ts") or time.time()),
        str(entry.get("source") or "overseer"),
        str(entry.get("kind") or "record"),
        str(entry.get("severity") or ""),
        str(entry.get("account") or ""),
        str(entry.get("correlation_id") or ""),
        _capped_payload_text(payload, payload_text),
    )


def _capped_payload_text(payload: Any, text: str) -> str:
    """The JSON text, capped WITHOUT breaking parseability.

    A raw string slice can cut an escape or a brace mid-token, and the
    stored row would no longer parse. Over the cap the payload degrades
    to a compact marker carrying the original keys — the row stays
    valid JSON and the loss is explicit.
    """
    if len(text) <= _PAYLOAD_CAP:
        return text
    keys: list[str] = []
    if isinstance(payload, dict):
        keys = sorted(str(key) for key in payload)[:50]
    marker = json.dumps({"_truncated": True, "keys": keys}, separators=(",", ":"))
    if len(marker) <= _PAYLOAD_CAP:
        return marker
    return json.dumps({"_truncated": True}, separators=(",", ":"))


class OverseerTelemetryRepository(BaseRepository):
    """Append-only telemetry rows, pruned to the newest ``keep``."""

    def __init__(self, database: Database, keep: int = 20_000) -> None:
        """``keep`` is the pruning bound applied on every write (0
        disables pruning — the retention setting the telemetry pipeline
        is configured with)."""
        super().__init__(database)
        self._keep = max(0, int(keep))

    async def add(self, entry: dict[str, Any]) -> None:
        """Append one telemetry record, then prune (the PersistQueue's
        item-by-item fallback path). Raises DatabaseError for a non-dict
        entry or a non-serializable payload."""
        row = _row(entry)
        async with self._tx("append telemetry entry") as conn:
            await conn.execute(_INSERT_SQL, row)
            await self._prune(conn)

    async def add_many(self, entries: list[dict[str, Any]]) -> int:
        """Append a batch in ONE transaction with ONE prune (the drain
        worker's fast path); all-or-nothing. Returns rows written."""
        rows = [_row(entry) for entry in entries]
        if not rows:
            return 0
        async with self._tx("append telemetry batch") as conn:
            await conn.executemany(_INSERT_SQL, rows)
            await self._prune(conn)
        return len(rows)

    async def recent(
        self, limit: int = 100, *, source: str | None = None, severity: str | None = None
    ) -> list[dict[str, Any]]:
        """The newest ``limit`` records (oldest-first tail, the package
        convention), optionally filtered by source/severity."""
        limit = max(0, int(limit))
        sql = "SELECT * FROM overseer_telemetry WHERE 1 = 1"
        params: list[Any] = []
        if source is not None:
            sql += " AND source = ?"
            params.append(str(source))
        if severity is not None:
            sql += " AND severity = ?"
            params.append(str(severity))
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        rows = await self._fetch_all(sql, params, what="read telemetry")
        return [_decoded(row) for row in reversed(rows)]

    async def max_id(self) -> int:
        """Highest stored telemetry row id (0 when empty)."""
        row = await self._fetch_one(
            "SELECT COALESCE(MAX(id), 0) AS m FROM overseer_telemetry",
            what="read telemetry high-water mark",
        )
        return int(row["m"]) if row is not None else 0

    async def _prune(self, conn: aiosqlite.Connection) -> None:
        """Keep-newest retention; ``keep=0`` disables it (the incidents
        pattern). An unguarded prune at 0 selects the newest row with
        OFFSET 0 and deletes the whole trail under it."""
        if self._keep:
            await self._prune_newest(conn, "overseer_telemetry", self._keep)


def _decoded(row: aiosqlite.Row) -> dict[str, Any]:
    """Row -> plain dict with the payload column decoded."""
    out = {key: row[key] for key in tuple(row.keys())}
    out["payload"] = loads_tolerant(out.pop("payload_json"), {}, "telemetry payload")
    return out
