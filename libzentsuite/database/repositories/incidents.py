"""IncidentRepository — the structured incident store (migration v18).

Persistence ONLY: severity taxonomy and lifecycle semantics live in
core/overseer/incidents.py (the domain layer); this repo validates the
data shape and keeps the audit trail honest:

* ids come from the rowid (``inserted_rowid``) and AUTOINCREMENT pins
  the high-water mark — pruning the newest rows can never let a fresh
  incident inherit a retired id (the task-history pattern);
* the transition trail is APPEND-ONLY: ``add``/``acknowledge``/
  ``resolve`` each append one row and update the incident row's
  projection columns in the SAME transaction;
* retention is keep-newest (``_prune_newest``) and orphaned transition
  rows are swept in the prune's transaction.

Rows map to/from plain dicts; ``Incident.as_dict()`` is the canonical
producer. Every incident is born ``open`` — a caller-supplied status is
ignored (a resolved-at-birth incident would have no trail to audit).
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import TYPE_CHECKING, Any

from libzentsuite.core.errors import DatabaseError
from libzentsuite.core.overseer.incidents import INCIDENT_SEVERITIES

from .base import BaseRepository, inserted_rowid, loads_tolerant, row_to_dict

if TYPE_CHECKING:
    import aiosqlite

    from libzentsuite.database.db import Database

__all__ = ["IncidentRepository"]

#: transition kinds the trail accepts (the lifecycle's whole vocabulary)
_TRANSITION_KINDS = ("opened", "acknowledged", "resolved")

#: correlation ids / evidence entries per incident — a runaway producer
#: must not bloat every row (the ids are references, not payloads)
_MAX_REFS = 64

_INSERT_SQL = """INSERT INTO overseer_incidents
    (severity, category, component_id, account, title, detail,
     correlation_ids, evidence_json, status, opened_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)"""

_TRANSITION_SQL = """INSERT INTO overseer_incident_transitions
    (incident_id, kind, actor, note, occurred_at)
    VALUES (?, ?, ?, ?, ?)"""


def _refs(entry: dict[str, Any], key: str) -> list[Any]:
    """Bounded JSON-serializable reference list (ids, never content)."""
    raw = entry.get(key) or []
    if not isinstance(raw, (list, tuple)):
        raise DatabaseError(f"incident {key} must be a list, got {type(raw).__name__}")
    refs = [ref for ref in raw if ref is not None][:_MAX_REFS]
    try:
        json.dumps(refs)
    except (TypeError, ValueError) as exc:
        raise DatabaseError(f"incident {key} is not JSON-serializable: {exc}") from exc
    return refs


class IncidentRepository(BaseRepository):
    """Open / acknowledge / resolve incidents; read them + their trails."""

    def __init__(self, database: Database, keep: int = 5_000) -> None:
        """``keep`` is the keep-newest pruning bound (0 disables)."""
        super().__init__(database)
        self._keep = max(0, int(keep))

    # ------------------------------------------------------------- create
    async def add(self, entry: dict[str, Any]) -> int:
        """Open one incident; returns its stable id.

        Accepts the ``Incident.as_dict()`` shape (unknown keys ignored;
        a carried "status" is ignored — incidents are born open). An
        entry-provided "id" is preserved (task-history pattern) so a
        caller may keep its own sequence; collisions raise
        DatabaseError. Raises DatabaseError for a non-dict entry, an
        unknown severity, or an empty category/title.
        """
        row = self._validated(entry)
        async with self._tx("open incident") as conn:
            try:
                async with conn.execute(_INSERT_SQL, row) as cur:
                    incident_id = inserted_rowid(cur)
            except sqlite3.IntegrityError as exc:
                raise DatabaseError(
                    f"incident row for id {entry.get('id')!r} already exists"
                ) from exc
            await self._append_transition(
                conn, incident_id, "opened", str(entry.get("source") or "overseer"), "", row[-1]
            )
            await self._prune(conn)
            return incident_id

    async def add_many(self, entries: list[dict[str, Any]]) -> int:
        """Open a batch in ONE transaction (boot findings, evaluations);
        all-or-nothing. Returns ids count written."""
        if not entries:
            return 0
        rows = [self._validated(entry) for entry in entries]
        async with self._tx("open incident batch") as conn:
            for row in rows:
                async with conn.execute(_INSERT_SQL, row) as cur:
                    await self._append_transition(
                        conn, inserted_rowid(cur), "opened", "batch", "", row[-1]
                    )
            await self._prune(conn)
            return len(rows)

    # ---------------------------------------------------------- lifecycle
    async def acknowledge(
        self, incident_id: int, *, actor: str = "", note: str = ""
    ) -> dict[str, Any]:
        """Mark one incident acknowledged (open -> acknowledged).

        Idempotent on the acknowledged state (a duplicate ack mutates
        nothing and appends nothing); raises DatabaseError when the
        incident is unknown or already resolved (closed incidents have
        no further lifecycle).
        """
        return await self._transition(
            incident_id,
            from_statuses=("open",),
            target="acknowledged",
            actor=actor,
            note=note,
            columns=("acknowledged_at", "acknowledged_by"),
        )

    async def resolve(self, incident_id: int, *, actor: str = "", note: str = "") -> dict[str, Any]:
        """Mark one incident resolved (open or acknowledged -> resolved).

        Idempotent on the resolved state. The note records HOW it was
        resolved (the trail's most valuable line). Raises DatabaseError
        when the incident is unknown.
        """
        return await self._transition(
            incident_id,
            from_statuses=("open", "acknowledged"),
            target="resolved",
            actor=actor,
            note=note,
            columns=("resolved_at", "resolved_by", "resolve_note"),
        )

    # --------------------------------------------------------------- reads
    async def get(self, incident_id: int) -> dict[str, Any] | None:
        """One incident row (decoded), or None."""
        row = await self._fetch_one(
            "SELECT * FROM overseer_incidents WHERE id = ?",
            (int(incident_id),),
            what="read incident",
        )
        return self._decoded(row) if row is not None else None

    async def recent(
        self,
        limit: int = 100,
        *,
        status: str | None = None,
        severity: str | None = None,
        category: str | None = None,
        component_id: str | None = None,
        account: str | None = None,
    ) -> list[dict[str, Any]]:
        """The newest ``limit`` incidents (oldest-first tail ordering,
        the package convention), filters AND-ed. An explicit empty
        string filter matches nothing-real, exactly like logs.recent."""
        limit = max(0, int(limit))
        sql = "SELECT * FROM overseer_incidents WHERE 1 = 1"
        params: list[Any] = []
        if status is not None:
            sql += " AND status = ?"
            params.append(str(status))
        if severity is not None:
            sql += " AND severity = ?"
            params.append(str(severity))
        if category is not None:
            sql += " AND category = ?"
            params.append(str(category))
        if component_id is not None:
            sql += " AND component_id = ?"
            params.append(str(component_id))
        if account is not None:
            sql += " AND account = ?"
            params.append(str(account))
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        rows = await self._fetch_all(sql, params, what="read incidents")
        return [self._decoded(row) for row in reversed(rows)]

    async def transitions(self, incident_id: int) -> list[dict[str, Any]]:
        """One incident's transition trail, oldest-first (append order)."""
        rows = await self._fetch_all(
            "SELECT * FROM overseer_incident_transitions WHERE incident_id = ? ORDER BY id ASC",
            (int(incident_id),),
            what="read incident transitions",
        )
        return [dict(row) for row in rows]

    async def counts(self) -> dict[str, int]:
        """Incidents per lifecycle status (the status-page summary)."""
        rows = await self._fetch_all(
            "SELECT status, COUNT(*) AS n FROM overseer_incidents GROUP BY status",
            what="count incidents",
        )
        out = {"open": 0, "acknowledged": 0, "resolved": 0}
        for row in rows:
            out[str(row["status"])] = int(row["n"])
        return out

    async def max_id(self) -> int:
        """Highest stored incident id (0 when empty) — the high-water
        mark callers restore their own sequences from."""
        row = await self._fetch_one(
            "SELECT COALESCE(MAX(id), 0) AS m FROM overseer_incidents",
            what="read incident high-water mark",
        )
        return int(row["m"]) if row is not None else 0

    # -------------------------------------------------------------- shapes
    def _validated(self, entry: dict[str, Any]) -> tuple[Any, ...]:
        """dict -> INSERT parameter tuple (shape + vocabulary checks)."""
        if not isinstance(entry, dict):
            raise DatabaseError(f"incident entry must be a dict, got {type(entry).__name__}")
        severity = str(entry.get("severity") or "")
        if severity not in INCIDENT_SEVERITIES:
            raise DatabaseError(
                f"incident severity must be one of {sorted(INCIDENT_SEVERITIES)}, got {severity!r}"
            )
        category = str(entry.get("category") or "").strip()
        if not category:
            raise DatabaseError("incident category must be a non-empty string")
        title = str(entry.get("title") or "").strip()
        if not title:
            raise DatabaseError("incident title must be a non-empty string")
        return (
            severity,
            category,
            str(entry.get("component_id") or ""),
            str(entry.get("account") or ""),
            title,
            str(entry.get("detail") or "")[:2000],
            json.dumps(_refs(entry, "correlation_ids")),
            json.dumps(_refs(entry, "evidence")),
            float(entry.get("ts") or time.time()),
        )

    def _decoded(self, row: aiosqlite.Row) -> dict[str, Any]:
        """Row -> plain dict with the JSON columns decoded."""
        out = row_to_dict(row)
        out["correlation_ids"] = loads_tolerant(
            out.pop("correlation_ids"), [], "incident correlation_ids"
        )
        out["evidence"] = loads_tolerant(out.pop("evidence_json"), [], "incident evidence")
        return out

    async def _transition(
        self,
        incident_id: int,
        *,
        from_statuses: tuple[str, ...],
        target: str,
        actor: str,
        note: str,
        columns: tuple[str, ...],
    ) -> dict[str, Any]:
        """Apply one lifecycle transition (idempotent on the target)."""
        incident_id = int(incident_id)
        async with self._tx(f"{target} incident {incident_id}") as conn:
            row = await self._fetch_one(
                "SELECT * FROM overseer_incidents WHERE id = ?",
                (incident_id,),
                what=f"read incident for {target}",
            )
            if row is None:
                raise DatabaseError(f"no incident row for id {incident_id}")
            current = str(row["status"])
            now = float(time.time())
            if current == target:
                # idempotent duplicate: no mutation, no trail row
                return self._decoded(row)
            if current not in from_statuses:
                raise DatabaseError(
                    f"incident {incident_id} is {current!r}; {target} is not a legal next state"
                )
            # Bandit B608: columns expand a fixed in-repo tuple; values
            # ride the parameter tuple.
            assignments = ", ".join(f"{col} = ?" for col in columns)
            values: list[Any] = [
                now if col.endswith("_at") else actor for col in columns if col != "resolve_note"
            ]
            if "resolve_note" in columns:
                values.append(str(note)[:2000])
            await conn.execute(
                f"UPDATE overseer_incidents SET status = ?, {assignments} "  # nosec B608
                f"WHERE id = ?",
                (target, *values, incident_id),
            )
            await self._append_transition(
                conn, incident_id, target, str(actor or "unknown"), str(note), now
            )
            # the read-back happens INSIDE the transaction: releasing it
            # first lets a racing transition replace what THIS call returns
            # (the connection guard is per-task re-entrant, so the read is
            # safe here — the same task already holds the gate)
            updated = await self._fetch_one(
                "SELECT * FROM overseer_incidents WHERE id = ?",
                (incident_id,),
                what=f"read back {target} incident {incident_id}",
            )
            assert updated is not None, "the row was just written in-transaction"
        return self._decoded(updated)

    async def _append_transition(
        self,
        conn: aiosqlite.Connection,
        incident_id: int,
        kind: str,
        actor: str,
        note: str,
        at: float,
    ) -> None:
        if kind not in _TRANSITION_KINDS:
            raise DatabaseError(f"unknown incident transition kind {kind!r}")
        await conn.execute(_TRANSITION_SQL, (incident_id, kind, actor, note, at))

    async def _prune(self, conn: aiosqlite.Connection) -> None:
        """Keep-newest retention + orphaned transition sweep (one tx)."""
        if not self._keep:
            return
        await self._prune_newest(conn, "overseer_incidents", self._keep)
        await conn.execute(
            "DELETE FROM overseer_incident_transitions WHERE incident_id NOT IN"
            " (SELECT id FROM overseer_incidents)"
        )
