"""PluginDataStore — AccountPluginData persistence (PHASE 10, B3 LOCKED).

SEPARATE DATABASE FLOW (operator decision 2026-10-22): the documents
live in their own WAL SQLite file ``state/plugin-data.db`` with a
SELF-INITIALIZING schema (CREATE IF NOT EXISTS at connect — no main
migrator involvement). Rationale (spec §7): the documents are standalone
copies with no relations to config truth, so nothing needs cross-DB
transactions, while churn isolation, independent backup/retention and
failure isolation all favor the split.

    plugin_data(account, plugin, guild_id, channel_id,
                data_json, version, updated_at)
    PRIMARY KEY (account, plugin, guild_id, channel_id)

Scope lattice (FIXED, option A): account -> plugin -> guild -> channel.
``guild_id``/``channel_id`` use the STRING ``"0"`` as the plugin-global
/guild-level sentinel; every real id is a digit STRING (the snowflake
transport rule — JS rounds 19-digit numbers).

STANDALONE COPIES (no inheritance): channel A's document never inherits
channel B's — a missing document is absent, not a parent's data.

Optimistic writes: ``put`` with ``expected_version`` bumps version and
REFUSES a stale writer (VersionConflict) so two concurrent writers can
never silently clobber — last-writer-wins only when the caller opts out
by passing ``expected_version=None``. The guard rides IN the SQL (the
version predicate is part of the UPDATE's WHERE, the create-expectation
is the INSERT itself) and every operation holds the store's task lock —
one aiosqlite connection is one shared transaction, so interleaved
statements would cross-commit another task's partial write and reads
could see uncommitted rows.

Pure persistence: no policy, no fleet knowledge, game-agnostic
vocabulary only (§10b).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiosqlite

from libzentsuite.core.errors import PluginError

if TYPE_CHECKING:
    import builtins

__all__ = ["PLUGIN_GLOBAL", "PluginDataStore", "VersionConflict"]

LOG = logging.getLogger("libzent.plugin_data")

#: sentinel scope ids: "0" = plugin-global (guild row) / guild-level (channel row)
PLUGIN_GLOBAL = "0"

#: how long close() waits for an in-flight operation before closing
#: anyway — the main database's CLOSE_TIMEOUT_S discipline
_CLOSE_TIMEOUT_S = 5.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS plugin_data (
    account    TEXT NOT NULL,
    plugin     TEXT NOT NULL,
    guild_id   TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    data_json  TEXT NOT NULL DEFAULT '{}',
    version    INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL,
    PRIMARY KEY (account, plugin, guild_id, channel_id)
);
"""

_INSERT_SQL = (
    "INSERT INTO plugin_data (account, plugin, guild_id, channel_id,"
    " data_json, version, updated_at) VALUES (?, ?, ?, ?, ?, 1, ?)"
)
_BUMP_SQL = (
    "UPDATE plugin_data SET data_json=?, version=version+1, updated_at=?"
    " WHERE account=? AND plugin=? AND guild_id=? AND channel_id=?"
)
_GUARDED_BUMP_SQL = (
    "UPDATE plugin_data SET data_json=?, version=version+1, updated_at=?"
    " WHERE account=? AND plugin=? AND guild_id=? AND channel_id=?"
    " AND version=?"
)
_VERSION_SQL = (
    "SELECT version FROM plugin_data WHERE account=? AND plugin=? AND guild_id=? AND channel_id=?"
)


class VersionConflict(PluginError):
    """An optimistic put raced a newer writer: the stored version moved
    past ``expected_version``. Refetch and re-apply — never a silent
    clobber."""


class PluginDataStore:
    """Owns ONE connection to state/plugin-data.db (separate from the
    main Database). The constructor does NO I/O; ``await connect()`` at
    boot; plugins never see this class — they get the scoped facade
    through ctx.services (AccountPluginServices).

    The single connection serializes through ``_guard``: aiosqlite runs
    one worker thread per connection with ONE shared transaction state,
    so two tasks interleaving statements would commit each other's
    half-built writes and read each other's uncommitted rows — the main
    database's _TaskGuard exists for exactly this; here one lock is the
    whole need.
    """

    def __init__(self, path: str | Path = "state/plugin-data.db") -> None:
        self._path = str(path)
        self._conn: aiosqlite.Connection | None = None
        self._guard = asyncio.Lock()

    # ------------------------------------------------------------- boot

    async def connect(self) -> None:
        """Open the connection, apply pragmas, self-initialize the
        schema. Idempotent.

        A setup failure CLOSES the connection before raising — the
        worker thread never leaks (it would keep the interpreter alive
        at exit) and a later retry starts clean instead of succeeding
        over a half-configured connection (the main database's
        connect() discipline)."""
        if self._conn is not None:
            return
        async with self._guard:
            if self._conn is not None:
                return
            if self._path != ":memory:":
                Path(self._path).parent.mkdir(parents=True, exist_ok=True)
            conn = await aiosqlite.connect(self._path)
            try:
                await conn.execute("PRAGMA journal_mode=WAL")
                await conn.execute("PRAGMA busy_timeout=5000")
                await conn.execute("PRAGMA foreign_keys=ON")
                await conn.executescript(_SCHEMA)
                await conn.commit()
            except BaseException:
                with suppress(Exception):
                    await conn.close()
                raise
            self._conn = conn
        if self._path != ":memory:":
            # same tightening discipline as the main database
            with suppress(OSError):
                os.chmod(self._path, 0o600)
        LOG.info("plugin-data store ready (%s)", self._path)

    async def close(self, timeout: float = _CLOSE_TIMEOUT_S) -> None:
        """Close the connection (idempotent; safe during shutdown).

        Waits (bounded) for an in-flight operation so a graceful
        shutdown never cuts a write in half; after the timeout it
        closes anyway. The guard is reborn after a locked close so a
        reopened store never inherits a loop-bound lock (the main
        database's close() discipline)."""
        if self._conn is None:
            return
        guard = self._guard
        locked = False
        try:
            async with asyncio.timeout(timeout):
                await guard.acquire()
                locked = True
        except TimeoutError:
            LOG.warning(
                "plugin-data close: an operation is still in flight after %.1fs; closing anyway",
                timeout,
            )
        conn, self._conn = self._conn, None
        try:
            if conn is not None:
                with suppress(Exception):
                    await conn.close()
        finally:
            if locked:
                guard.release()
                if self._guard is guard:
                    self._guard = asyncio.Lock()

    @property
    def path(self) -> str:
        return self._path

    # ------------------------------------------------------------ helpers

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise PluginError("plugin-data store is not connected")
        return self._conn

    @staticmethod
    async def _rollback_quietly(conn: aiosqlite.Connection) -> None:
        """Best-effort rollback on the way out of an interrupted write:
        the exception or cancellation already in flight is the one that
        matters, so a rollback that itself fails is logged, never raised."""
        try:
            await conn.rollback()
        except Exception:
            LOG.exception("plugin-data rollback failed after an interrupted write")

    @staticmethod
    def _validate_scope(guild_id: str, channel_id: str) -> None:
        for name, value in (("guild_id", guild_id), ("channel_id", channel_id)):
            if not isinstance(value, str) or not (value == PLUGIN_GLOBAL or value.isdigit()):
                raise PluginError(
                    f"plugin-data {name} must be a digit string or '0' "
                    f"(snowflakes are STRINGS end to end), got {value!r}"
                )

    @staticmethod
    def _row_to_doc(row: Any) -> dict[str, Any]:
        return {
            "account": row[0],
            "plugin": row[1],
            "guild_id": row[2],
            "channel_id": row[3],
            "data": json.loads(row[4]) if row[4] else {},
            "version": int(row[5]),
            "updated_at": float(row[6]),
        }

    async def _fetch_doc(
        self,
        conn: aiosqlite.Connection,
        account: str,
        plugin: str,
        guild_id: str,
        channel_id: str,
    ) -> dict[str, Any] | None:
        """One-document read, WITHOUT taking the guard (the caller
        holds it) — the shared primitive of get() and put()'s conflict
        diagnostics."""
        async with conn.execute(
            "SELECT account, plugin, guild_id, channel_id, data_json,"
            " version, updated_at FROM plugin_data"
            " WHERE account=? AND plugin=? AND guild_id=? AND channel_id=?",
            (account, plugin, guild_id, channel_id),
        ) as cur:
            row = await cur.fetchone()
        return self._row_to_doc(row) if row else None

    async def _fetch_version(
        self,
        conn: aiosqlite.Connection,
        account: str,
        plugin: str,
        guild_id: str,
        channel_id: str,
    ) -> int | None:
        """Current version read, WITHOUT taking the guard (the caller
        holds it and is inside its own open transaction)."""
        async with conn.execute(_VERSION_SQL, (account, plugin, guild_id, channel_id)) as cur:
            row = await cur.fetchone()
        return int(row[0]) if row else None

    # -------------------------------------------------------------- reads

    async def get(
        self,
        account: str,
        plugin: str,
        *,
        guild_id: str = PLUGIN_GLOBAL,
        channel_id: str = PLUGIN_GLOBAL,
    ) -> dict[str, Any] | None:
        """One document (None when absent — standalone copies never
        fall through to a parent scope)."""
        self._validate_scope(guild_id, channel_id)
        async with self._guard:
            conn = self._require_conn()
            return await self._fetch_doc(conn, account, plugin, guild_id, channel_id)

    async def list(
        self,
        account: str,
        plugin: str | None = None,
        *,
        guild_id: str | None = None,
        channel_id: str | None = None,
    ) -> builtins.list[dict[str, Any]]:
        """Scope nodes matching the given filters (each row = one doc)."""
        async with self._guard:
            conn = self._require_conn()
            sql = (
                "SELECT account, plugin, guild_id, channel_id, data_json,"
                " version, updated_at FROM plugin_data WHERE account=?"
            )
            params: list[Any] = [account]
            if plugin is not None:
                sql += " AND plugin=?"
                params.append(plugin)
            if guild_id is not None:
                sql += " AND guild_id=?"
                params.append(guild_id)
            if channel_id is not None:
                sql += " AND channel_id=?"
                params.append(channel_id)
            sql += " ORDER BY plugin, guild_id, channel_id"
            async with conn.execute(sql, tuple(params)) as cur:
                rows = await cur.fetchall()
            return [self._row_to_doc(r) for r in rows]

    # ------------------------------------------------------------- writes

    async def put(
        self,
        account: str,
        plugin: str,
        guild_id: str,
        channel_id: str,
        data: Any,
        *,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        """Write ONE document. ``expected_version`` enables the
        optimistic guard (VersionConflict on a racing writer); None
        means last-writer-wins (the dashboard's simple path).

        The guard is atomic IN the statement, not a read-then-write:
        the UPDATE carries ``AND version=?`` and a racing writer cannot
        slip between the check and the write — one statement under the
        store's lock decides the outcome."""
        self._validate_scope(guild_id, channel_id)
        if not isinstance(data, dict):
            raise PluginError(
                f"plugin-data document must be a JSON object, got {type(data).__name__}"
            )
        if expected_version is not None and not isinstance(expected_version, int):
            raise PluginError(
                "plugin-data expected_version must be an int or None, got"
                f" {type(expected_version).__name__}"
            )
        try:
            payload = json.dumps(data, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise PluginError(f"plugin-data document is not JSON-able: {exc}") from exc
        conn = self._require_conn()
        now = time.time()
        async with self._guard:
            try:
                if expected_version is None:
                    version = await self._put_last_write_wins(
                        conn, account, plugin, guild_id, channel_id, payload, now
                    )
                else:
                    version = await self._put_guarded(
                        conn,
                        account,
                        plugin,
                        guild_id,
                        channel_id,
                        payload,
                        now,
                        expected_version,
                    )
                await conn.commit()
            except BaseException:
                # an interrupted write — a cancellation included — must
                # not release the guard with SQLite's write transaction
                # still open: the writer lock would then block every other
                # connection to the file, and this connection's next commit
                # would land whatever the interrupted statement left behind
                # (PR #48 review, 2026-12-20)
                await self._rollback_quietly(conn)
                raise
        return {
            "account": account,
            "plugin": plugin,
            "guild_id": guild_id,
            "channel_id": channel_id,
            "data": data,
            "version": version,
            "updated_at": now,
        }

    async def _put_last_write_wins(
        self,
        conn: aiosqlite.Connection,
        account: str,
        plugin: str,
        guild_id: str,
        channel_id: str,
        payload: str,
        now: float,
    ) -> int:
        """Last-writer-wins: bump when present, create when absent. A
        create race with ANOTHER process sharing the file (the guard
        lock only serializes this one) falls back to the bump WAL
        forced; a delete racing both attempts is refused loudly rather
        than guessed at. Returns the new version."""
        key = (account, plugin, guild_id, channel_id)
        async with conn.execute(_BUMP_SQL, (payload, now, *key)) as cur:
            bumped = cur.rowcount > 0
        if not bumped:
            try:
                async with conn.execute(_INSERT_SQL, (*key, payload, now)):
                    pass
            except sqlite3.IntegrityError:
                # a racing creator won the insert — bump what it wrote
                async with conn.execute(_BUMP_SQL, (payload, now, *key)) as cur:
                    bumped = cur.rowcount > 0
                if not bumped:
                    # deleted between the failed insert and this bump
                    await conn.rollback()
                    raise PluginError(
                        f"plugin-data put for ({plugin} {guild_id}/{channel_id})"
                        " raced a concurrent delete; retry the write"
                    ) from None
        version = await self._fetch_version(conn, account, plugin, guild_id, channel_id)
        if version is None:
            # unreachable under the lock (the write is in this very
            # transaction) — the honest refusal, never a fabricated
            # version in the return document
            await conn.rollback()
            raise PluginError(
                f"plugin-data put for ({plugin} {guild_id}/{channel_id})"
                " could not read back its own write"
            )
        return version

    async def _put_guarded(
        self,
        conn: aiosqlite.Connection,
        account: str,
        plugin: str,
        guild_id: str,
        channel_id: str,
        payload: str,
        now: float,
        expected_version: int,
    ) -> int:
        """The optimistic guard: the version predicate rides IN the
        UPDATE's WHERE (``expected_version`` 0 = "I expect absent").
        Returns the new version; raises VersionConflict on any race
        (deleted or moved), never a raw IntegrityError."""
        key = (account, plugin, guild_id, channel_id)
        if expected_version == 0:
            # "I expect absent" — the explicit create expectation
            try:
                async with conn.execute(_INSERT_SQL, (*key, payload, now)):
                    pass
            except sqlite3.IntegrityError:
                await conn.rollback()
                raise VersionConflict(
                    f"plugin-data document ({plugin} {guild_id}/{channel_id})"
                    " already exists — refetch and re-apply"
                ) from None
            return 1
        async with conn.execute(_GUARDED_BUMP_SQL, (payload, now, *key, expected_version)) as cur:
            matched = cur.rowcount > 0
        if not matched:
            await conn.rollback()
            current = await self._fetch_doc(conn, account, plugin, guild_id, channel_id)
            # close the DIAGNOSTIC read too (review wave round, 2026-12-10):
            # the fetch after the rollback opened a fresh read
            # transaction — raising out of the guard with it open would
            # release the lock mid-transaction (an open WAL read pins
            # the checkpoint)
            await conn.rollback()
            if current is None:
                # the writer READ a document that is now gone (deleted
                # by a racing writer) — a conflict, not a recreate
                raise VersionConflict(
                    f"plugin-data document ({plugin} {guild_id}/{channel_id})"
                    f" was deleted by another writer"
                    f" (expected version {expected_version})"
                )
            raise VersionConflict(
                f"plugin-data document ({plugin} {guild_id}/{channel_id})"
                f" moved to version {current['version']}"
                f" (expected {expected_version}) — refetch and re-apply"
            )
        return expected_version + 1

    async def delete(
        self,
        account: str,
        plugin: str,
        *,
        guild_id: str = PLUGIN_GLOBAL,
        channel_id: str = PLUGIN_GLOBAL,
    ) -> bool:
        """Remove one document (True when it existed)."""
        self._validate_scope(guild_id, channel_id)
        async with self._guard:
            conn = self._require_conn()
            try:
                async with conn.execute(
                    "DELETE FROM plugin_data WHERE account=? AND plugin=?"
                    " AND guild_id=? AND channel_id=?",
                    (account, plugin, guild_id, channel_id),
                ) as cur:
                    removed = cur.rowcount > 0
                await conn.commit()
            except BaseException:
                await self._rollback_quietly(conn)
                raise
            return removed

    async def drop_account(self, account: str) -> int:
        """Delete EVERY document keyed under one account.

        The cross-store deletion boundary (WORKSPACE_DESIGN §13.3,
        decision 18): account removal invokes this idempotently inside
        its durable deletion-job workflow — a re-created same-named
        account must never inherit the old one's documents (the gap
        found 2026-11-13). Returns rows removed; 0 is the normal
        second call (idempotent by construction)."""
        if not account or not str(account).strip():
            raise PluginError("drop_account needs a non-empty account name")
        async with self._guard:
            conn = self._require_conn()
            try:
                async with conn.execute(
                    "DELETE FROM plugin_data WHERE account=?",
                    (str(account).strip(),),
                ) as cur:
                    removed = int(cur.rowcount or 0)
                await conn.commit()
            except BaseException:
                await self._rollback_quietly(conn)
                raise
            return removed
