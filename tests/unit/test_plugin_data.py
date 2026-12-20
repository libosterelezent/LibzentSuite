"""AccountPluginData tests (PHASE 10, B3 LOCKED).

The separate-database document store, the services facade's scoping,
and the REST surface — pinned to the locked decisions: scope lattice
account->plugin->guild->channel with '0' sentinels, STANDALONE copies
(no inheritance), optimistic writes on version, snowflake-STRING ids,
plugins reach the store ONLY through the (account, plugin) facade.
"""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

from libzentsuite.core.account_manager.services import AccountPluginServices
from libzentsuite.core.api import ControlAPI
from libzentsuite.core.errors import PluginError
from libzentsuite.database.plugin_data import PLUGIN_GLOBAL, PluginDataStore, VersionConflict

TOKEN = "MTMxNzg1MDk2MTY4Mjg5NDkxOA.GmW8Wg.qG4vmMjd"


class _PausedStatement:
    """What the real ``conn.execute(...)`` returns — an async context
    manager that can also be awaited — with the pause sitting right
    AFTER the statement ran."""

    def __init__(self, owner: "_PausingConn", sql: str, params: Any) -> None:
        self._owner = owner
        self._sql = sql
        self._params = params
        self._cursor: Any = None

    async def _run(self) -> Any:
        self._cursor = await self._owner._conn.execute(self._sql, self._params)
        await self._owner._pause_after(self._sql, self._cursor)
        return self._cursor

    def __await__(self) -> Any:
        return self._run().__await__()

    async def __aenter__(self) -> Any:
        return await self._run()

    async def __aexit__(self, *_exc: Any) -> None:
        if self._cursor is not None:  # the real cursor's own exit
            await self._cursor.close()


class _PausingConn:
    """The real connection, delegated — except that the FIRST statement
    carrying ``marker`` runs and then parks until released: a write
    interrupted at a chosen point."""

    def __init__(self, conn: Any, marker: str) -> None:
        self._conn = conn
        self._marker = marker
        self.at_marker = asyncio.Event()
        self.release = asyncio.Event()
        self._paused = False

    def execute(self, sql: str, params: Any = ()) -> _PausedStatement:
        return _PausedStatement(self, sql, params)

    async def _pause_after(self, sql: str, cursor: Any) -> None:
        if not self._paused and self._marker in sql:
            self._paused = True
            await cursor.close()
            self.at_marker.set()
            await self.release.wait()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


class PluginDataStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "plugin-data.db")
        self.store = PluginDataStore(self.path)
        await self.store.connect()

    async def asyncTearDown(self) -> None:
        await self.store.close()
        self.tmp.cleanup()

    async def test_schema_self_initializes_and_reopens(self) -> None:
        """Separate flow: no migrator — connect() creates, a SECOND
        store on the same file reopens with the data intact."""
        doc = await self.store.put("bravo", "game_roll", "111", "222", {"count": 3})
        self.assertEqual(doc["version"], 1)
        await self.store.close()
        again = PluginDataStore(self.path)
        await again.connect()
        try:
            kept = await again.get("bravo", "game_roll", guild_id="111", channel_id="222")
            assert kept is not None
            self.assertEqual(kept["data"], {"count": 3})
            self.assertEqual(kept["version"], 1)
        finally:
            await again.close()

    async def test_scope_lattice_and_sentinels(self) -> None:
        """Four dimensions: plugin-global (0/0), guild-level (g/0),
        channel (g/c) — each its OWN document."""
        await self.store.put("a", "p", PLUGIN_GLOBAL, PLUGIN_GLOBAL, {"s": "global"})
        await self.store.put("a", "p", "111", PLUGIN_GLOBAL, {"s": "guild"})
        await self.store.put("a", "p", "111", "222", {"s": "channel"})
        plugin_global_doc = await self.store.get("a", "p")
        assert plugin_global_doc is not None
        self.assertEqual(plugin_global_doc["data"]["s"], "global")
        guild_doc = await self.store.get("a", "p", guild_id="111")
        assert guild_doc is not None
        self.assertEqual(guild_doc["data"]["s"], "guild")
        channel_doc = await self.store.get("a", "p", guild_id="111", channel_id="222")
        assert channel_doc is not None
        self.assertEqual(channel_doc["data"]["s"], "channel")

    async def test_standalone_copies_no_inheritance(self) -> None:
        """A missing channel document is ABSENT — never the guild's or
        the plugin-global document (locked: no inheritance)."""
        await self.store.put("a", "p", "111", PLUGIN_GLOBAL, {"guild": True})
        self.assertIsNone(await self.store.get("a", "p", guild_id="111", channel_id="999"))
        await self.store.put("a", "p", PLUGIN_GLOBAL, PLUGIN_GLOBAL, {"global": True})
        self.assertIsNone(await self.store.get("a", "p", guild_id="888", channel_id="999"))

    async def test_optimistic_write_guard(self) -> None:
        first = await self.store.put("a", "p", "1", "1", {"v": 1})
        # correct expected version -> bump
        second = await self.store.put(
            "a", "p", "1", "1", {"v": 2}, expected_version=first["version"]
        )
        self.assertEqual(second["version"], 2)
        # stale writer -> refused, data intact
        with self.assertRaises(VersionConflict):
            await self.store.put("a", "p", "1", "1", {"v": "clobber"}, expected_version=1)
        kept = await self.store.get("a", "p", guild_id="1", channel_id="1")
        assert kept is not None
        self.assertEqual(kept["data"], {"v": 2})
        self.assertEqual(kept["version"], 2)
        # None = the simple last-writer-wins path (the dashboard's)
        third = await self.store.put("a", "p", "1", "1", {"v": 3})
        self.assertEqual(third["version"], 3)

    async def test_put_over_deleted_with_stale_version_refused(self) -> None:
        doc = await self.store.put("a", "p", "1", "1", {"v": 1})
        await self.store.delete("a", "p", guild_id="1", channel_id="1")
        with self.assertRaises(VersionConflict):
            await self.store.put("a", "p", "1", "1", {"v": 2}, expected_version=doc["version"])

    async def test_snowflake_ids_must_be_digit_strings(self) -> None:
        bad_channel_ids: tuple[Any, ...] = (123, "abc", "12 3", None, "", "channel-general")
        for bad in bad_channel_ids:
            with self.subTest(bad=bad), self.assertRaises(PluginError):
                await self.store.put("a", "p", "1", bad, {})
        # the REAL transport hazard: a 19-digit id as an int (JS rounds)
        js_rounded_int_id: Any = 1553823440471986326
        with self.assertRaises(PluginError):
            await self.store.put("a", "p", js_rounded_int_id, "0", {})
        # digit strings of any length are exact
        ok = await self.store.put("a", "p", "1553823440471986326", "0", {})
        self.assertEqual(ok["version"], 1)

    async def test_document_must_be_a_json_object(self) -> None:
        with self.assertRaises(PluginError):
            await self.store.put("a", "p", "1", "1", [1, 2, 3])
        with self.assertRaises(PluginError):
            await self.store.put("a", "p", "1", "1", object())

    async def test_list_filters_and_isolation(self) -> None:
        await self.store.put("a", "p1", "0", "0", {})
        await self.store.put("a", "p1", "111", "222", {})
        await self.store.put("a", "p2", "0", "0", {})
        await self.store.put("b", "p1", "0", "0", {})  # other account
        self.assertEqual([n["plugin"] for n in await self.store.list("a")], ["p1", "p1", "p2"])
        self.assertEqual(len(await self.store.list("a", "p1")), 2)
        self.assertEqual(len(await self.store.list("a", "p1", guild_id="111")), 1)
        self.assertEqual(
            await self.store.list("b"), [{**n, "plugin": "p1"} for n in await self.store.list("b")]
        )
        # store-level cross-account read is possible (the API layer
        # validates account); the FACADE is what scopes plugins
        self.assertEqual((await self.store.list("b"))[0]["account"], "b")

    async def test_delete_reports_existence(self) -> None:
        await self.store.put("a", "p", "0", "0", {})
        self.assertTrue(await self.store.delete("a", "p"))
        self.assertFalse(await self.store.delete("a", "p"))
        self.assertIsNone(await self.store.get("a", "p"))

    async def test_wal_mode_active(self) -> None:
        conn = self.store._conn
        assert conn is not None
        cur = await conn.execute("PRAGMA journal_mode")
        row = await cur.fetchone()
        assert row is not None
        mode = row[0]
        self.assertEqual(mode.lower(), "wal")

    async def test_concurrent_guarded_writers_exactly_one_wins(self) -> None:
        """The version guard is atomic IN the statement: two writers
        holding the same expected version race, exactly one bump
        lands, the loser gets VersionConflict — never the silent
        double-bump the read-then-write check allowed."""
        first = await self.store.put("a", "p", "1", "1", {"v": 1})
        results = await asyncio.gather(
            self.store.put("a", "p", "1", "1", {"w": "left"}, expected_version=first["version"]),
            self.store.put("a", "p", "1", "1", {"w": "right"}, expected_version=first["version"]),
            return_exceptions=True,
        )
        winners = [r for r in results if not isinstance(r, BaseException)]
        conflicts = [r for r in results if isinstance(r, VersionConflict)]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(conflicts), 1)
        kept = await self.store.get("a", "p", guild_id="1", channel_id="1")
        assert kept is not None
        self.assertEqual(kept["version"], 2)
        self.assertEqual(kept["data"], winners[0]["data"])

    async def test_concurrent_last_write_wins_writes_serialize(self) -> None:
        docs = await asyncio.gather(
            self.store.put("a", "p", "1", "1", {"w": 1}),
            self.store.put("a", "p", "1", "1", {"w": 2}),
        )
        kept = await self.store.get("a", "p", guild_id="1", channel_id="1")
        assert kept is not None
        self.assertEqual(kept["version"], 2)
        self.assertEqual({d["version"] for d in docs}, {1, 2})

    async def test_expected_version_zero_is_the_create_expectation(self) -> None:
        await self.store.put("a", "p", "1", "1", {"v": 1})
        with self.assertRaises(VersionConflict):
            await self.store.put("a", "p", "1", "1", {"v": 2}, expected_version=0)
        fresh = await self.store.put("a", "p", "2", "2", {"v": 1}, expected_version=0)
        self.assertEqual(fresh["version"], 1)

    async def test_expected_version_type_is_validated(self) -> None:
        stale: Any = "1"
        with self.assertRaises(PluginError):
            await self.store.put("a", "p", "1", "1", {}, expected_version=stale)

    async def test_connect_failure_never_leaks_the_connection(self) -> None:
        """A setup failure closes the connection before raising (the
        worker thread would otherwise keep the interpreter alive at
        exit) and a later retry starts clean — never a false success
        over a half-configured connection."""
        from libzentsuite.database import plugin_data as plugin_data_module

        class _ExplodingConn:
            closed = False

            async def execute(self, sql: str, params: Any = ()) -> None:
                raise sqlite3.OperationalError("pragma failed")

            async def executescript(self, script: str) -> None:
                raise sqlite3.OperationalError("schema failed")

            async def commit(self) -> None:
                return None

            async def close(self) -> None:
                self.closed = True

        fake = _ExplodingConn()
        original_connect = plugin_data_module.aiosqlite.connect

        async def fake_connect(path: str) -> Any:
            return fake

        plugin_data_module.aiosqlite.connect = fake_connect
        try:
            store = PluginDataStore(str(Path(self.tmp.name) / "leak.db"))
            with self.assertRaises(sqlite3.OperationalError):
                await store.connect()
        finally:
            plugin_data_module.aiosqlite.connect = original_connect
        self.assertTrue(fake.closed)
        self.assertIsNone(store._conn)
        await store.connect()
        doc = await store.put("a", "p", "0", "0", {})
        self.assertEqual(doc["version"], 1)
        await store.close()

    async def test_an_interrupted_write_rolls_back_before_releasing_the_guard(
        self,
    ) -> None:
        """PR #48 review, major: a write cancelled mid-statement used to
        release the store lock with SQLite's write transaction still open.
        The writer lock then blocked every other connection to the file,
        and the connection's next commit would land whatever the
        interrupted statement left behind."""
        conn = self.store._conn
        assert conn is not None
        pause = _PausingConn(conn, marker="INSERT INTO plugin_data")
        self.store._conn = pause  # type: ignore[assignment]
        write = asyncio.get_running_loop().create_task(self.store.put("a", "p", "1", "1", {"v": 1}))
        await asyncio.wait_for(pause.at_marker.wait(), timeout=5.0)
        self.assertTrue(conn.in_transaction)  # the INSERT ran, uncommitted
        write.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await write
        # rolled back on the way out: nothing of the interrupted write
        # survives, on this connection or in the file
        self.assertFalse(conn.in_transaction)
        self.store._conn = conn
        self.assertIsNone(await self.store.get("a", "p", guild_id="1", channel_id="1"))
        other = PluginDataStore(self.path)
        await other.connect()
        await asyncio.wait_for(other.put("a", "p", "2", "2", {"v": 2}), timeout=5.0)
        await other.close()


class FacadeScopeTests(unittest.IsolatedAsyncioTestCase):
    """The plugin-facing API: (account, plugin) scoping is STRUCTURAL —
    the facade never accepts an account/plugin argument at all."""

    def _facade(
        self, account: str, plugin: str, store: PluginDataStore | None
    ) -> AccountPluginServices:
        bus: Any = _Bus()  # duck-typed EventBus double
        cache: Any = _Cache()  # duck-typed DiscordCache double
        return AccountPluginServices(
            account,
            plugin,
            bus=bus,
            scheduler=None,
            credentials=None,
            cache=cache,
            plugin_data=store,
        )

    async def test_facade_scopes_reads_and_writes(self) -> None:
        async with _store() as store:
            bravo = self._facade("bravo", "roll", store)
            alpha = self._facade("alpha", "roll", store)
            other = self._facade("bravo", "grind", store)
            await bravo.data_put("111", "222", {"rolls": 5})
            readback = await bravo.data_get("111", "222")
            assert readback is not None
            self.assertEqual(readback["data"], {"rolls": 5})
            # a different ACCOUNT sees nothing at that scope
            self.assertIsNone(await alpha.data_get("111", "222"))
            # a different PLUGIN on the same account sees nothing
            self.assertIsNone(await other.data_get("111", "222"))
            self.assertEqual(await other.data_list(), [])
            self.assertEqual(len(await bravo.data_list()), 1)

    async def test_facade_version_guard_passes_through(self) -> None:
        async with _store() as store:
            facade = self._facade("bravo", "roll", store)
            doc = await facade.data_put("0", "0", {"n": 1})
            with self.assertRaises(VersionConflict):
                await facade.data_put("0", "0", {"n": 2}, expected_version=doc["version"] - 1)
            bumped = await facade.data_put("0", "0", {"n": 2}, expected_version=doc["version"])
            self.assertEqual(bumped["version"], 2)

    async def test_unwired_store_raises_honest_error(self) -> None:
        facade = self._facade("bravo", "roll", None)
        with self.assertRaises(PluginError) as ctx:
            await facade.data_get("0", "0")
        self.assertIn("not wired", str(ctx.exception))


class _Bus:
    def subscribe(self, *a: Any, **k: Any) -> Callable[[], None]:
        return lambda: None

    def publish(self, *a: Any, **k: Any) -> None:
        return None


class _Cache:
    pass


def _store() -> Any:
    class _Ctx:
        tmp: tempfile.TemporaryDirectory[str]
        store: PluginDataStore

        async def __aenter__(self) -> PluginDataStore:
            self.tmp = tempfile.TemporaryDirectory()
            s = PluginDataStore(str(Path(self.tmp.name) / "pd.db"))
            await s.connect()
            self.store = s
            return s

        async def __aexit__(self, *exc: Any) -> None:
            await self.store.close()
            self.tmp.cleanup()

    return _Ctx()


class ScopeValidationTests(unittest.TestCase):
    """ControlAPI._data_scope: the transport rule at the API boundary."""

    def test_digit_strings_and_sentinels_pass(self) -> None:
        self.assertEqual(ControlAPI._data_scope("0", "0"), ["0", "0"])
        self.assertEqual(
            ControlAPI._data_scope("1553823440471986326", "222"), ["1553823440471986326", "222"]
        )

    def test_everything_else_refused(self) -> None:
        for gid, cid in (
            (123, "0"),
            ("0", 456),
            ("abc", "0"),
            ("12 3", "0"),
            (None, "0"),
            ("", "0"),
        ):
            with self.subTest(gid=gid, cid=cid):
                with self.assertRaises(ValueError) as ctx:
                    ControlAPI._data_scope(gid, cid)
                self.assertIn("digit string", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
