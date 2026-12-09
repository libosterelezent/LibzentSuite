"""Phase-1 hardening regressions (database / logging / boot / credentials).

Every test here pins a defect found in the audit; each failed on the
pre-audit code.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from libzentsuite.core._asyncutil import outer_cancel_pending
from libzentsuite.core._persist_queue import PersistQueue
from libzentsuite.core.bootstrap import build
from libzentsuite.core.cooldowns import CooldownService
from libzentsuite.core.credential_service import CredentialService
from libzentsuite.core.credentials import Credentials, CredentialsError
from libzentsuite.core.errors import CredentialsError as CoreCredentialsError
from libzentsuite.core.errors import DatabaseError
from libzentsuite.core.event_bus import Event, EventBus
from libzentsuite.core.logging_service import LogService, ServiceLogger
from libzentsuite.database.connection import DatabaseError as ConnDatabaseError
from libzentsuite.database.db import Database
from tests.unit.helpers import enforces_file_modes

#: fixture plugins (the framework ships none; the fixture keeps the boot
#: path exercising plugin discovery/attachment)
FIXTURE_PLUGINS = Path(__file__).resolve().parents[1] / "fixtures" / "plugins"


class _TmpCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sm-p1-")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    async def open_db(self, name: str = "t.db") -> Database:
        db = Database(self.dir / name)
        await db.connect()
        self.addAsyncCleanup(db.close)
        return db


class TestDatabaseLayer(_TmpCase):
    async def test_single_database_error_class(self) -> None:
        self.assertIs(ConnDatabaseError, DatabaseError)
        db = await self.open_db()
        await db.accounts.add("a")
        with self.assertRaises(DatabaseError) as ctx:
            await db.accounts.add("a")
        # not re-wrapped ("database add account failed: ...")
        self.assertEqual(str(ctx.exception), "account 'a' already exists")

    @unittest.skipUnless(enforces_file_modes(), "POSIX permission bits are not enforced here")
    async def test_file_created_private(self) -> None:
        await self.open_db()
        mode = stat.S_IMODE(os.stat(self.dir / "t.db").st_mode)
        self.assertEqual(mode & 0o077, 0)

    async def test_failed_migration_is_atomic(self) -> None:
        bad = ((1, "bad", "CREATE TABLE ok_t (x INTEGER);\nTHIS IS NOT SQL;"),)
        db = Database(self.dir / "m.db")
        with (
            mock.patch("libzentsuite.database.db.MIGRATIONS", bad),
            self.assertRaises(DatabaseError),
        ):
            await db.connect()
        # connection was released and nothing half-applied remained
        self.assertFalse(db.connection.connected)
        import sqlite3

        con = sqlite3.connect(self.dir / "m.db")
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        rows = con.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        con.close()
        self.assertNotIn("ok_t", tables)
        self.assertEqual(rows, 0)

    async def test_reader_never_sees_uncommitted_rows(self) -> None:
        db = await self.open_db()
        inside = asyncio.Event()
        release = asyncio.Event()

        async def writer() -> None:
            async with db.connection.write() as conn:
                await conn.execute("INSERT INTO kv (key, value) VALUES ('k', 'half')")
                inside.set()
                await release.wait()
                raise RuntimeError("abort")

        task = asyncio.create_task(writer())
        await inside.wait()
        reader = asyncio.create_task(db.connection.fetch_all("SELECT * FROM kv"))
        await asyncio.sleep(0.05)
        self.assertFalse(reader.done())  # waits for the transaction
        release.set()
        with self.assertRaises(RuntimeError):
            await task
        self.assertEqual(await reader, [])  # rolled back, never visible

    async def test_task_can_read_and_nest_inside_own_transaction(self) -> None:
        db = await self.open_db()
        async with db.connection.write() as conn:
            await conn.execute("INSERT INTO kv (key, value) VALUES ('a','1')")
            rows = await db.connection.fetch_all("SELECT * FROM kv")  # no deadlock
            self.assertEqual(len(rows), 1)
            async with db.connection.write() as inner:
                await inner.execute("INSERT INTO kv (key, value) VALUES ('b','2')")
        self.assertEqual(len(await db.connection.fetch_all("SELECT * FROM kv")), 2)

    async def test_close_waits_for_inflight_write(self) -> None:
        db = await self.open_db()
        started = asyncio.Event()

        async def slow_write() -> None:
            async with db.connection.write() as conn:
                await conn.execute("INSERT INTO kv (key, value) VALUES ('k','v')")
                started.set()
                await asyncio.sleep(0.2)

        task = asyncio.create_task(slow_write())
        await started.wait()
        await db.close()  # must wait, not cut the transaction off
        await task
        db2 = await self.open_db("t.db")
        self.assertEqual(len(await db2.connection.fetch_all("SELECT * FROM kv")), 1)

    async def test_delete_account_removes_credentials_and_cooldowns(self) -> None:
        db = await self.open_db()
        await db.accounts.add("a")
        await db.accounts.add("b")
        for acct in ("a", "b"):
            await db.credentials.store(acct, b"cipher-" + acct.encode())
            await db.cooldowns.upsert(
                account=acct, plugin="p", cooldown_key="k", started_at=1.0, expires_at=2e12
            )
        self.assertTrue(await db.accounts.delete("a"))
        self.assertIsNone(await db.credentials.load("a"))
        self.assertEqual(await db.cooldowns.active_for("a"), [])
        self.assertEqual(await db.credentials.load("b"), b"cipher-b")
        self.assertEqual(len(await db.cooldowns.active_for("b")), 1)

    async def test_corrupt_cooldown_metadata_does_not_crash_listing(self) -> None:
        db = await self.open_db()
        await db.cooldowns.upsert(
            account="a",
            plugin="p",
            cooldown_key="good",
            started_at=1.0,
            expires_at=2e12,
            metadata={"x": 1},
        )
        await db.cooldowns.upsert(
            account="a", plugin="p", cooldown_key="bad", started_at=1.0, expires_at=2e12
        )
        await db.connection.execute(
            "UPDATE cooldowns SET metadata_json='{broken' WHERE cooldown_key='bad'"
        )
        rows = await db.cooldowns.active_for("a")
        by_key = {r["cooldown_key"]: r for r in rows}
        self.assertEqual(by_key["good"]["metadata"], {"x": 1})
        self.assertEqual(by_key["bad"]["metadata"], {})

    async def test_cooldown_restore_single_query_all_accounts(self) -> None:
        db = await self.open_db()
        for acct in ("a", "b", "c"):
            await db.cooldowns.upsert(
                account=acct, plugin="p", cooldown_key="k", started_at=1.0, expires_at=2e12
            )
        await db.cooldowns.upsert(
            account="a", plugin="p", cooldown_key="old", started_at=1.0, expires_at=5.0
        )
        svc = CooldownService(db.cooldowns)
        self.assertEqual(
            await svc.restore(),
            {"restored": 3, "expired_cleared": 1, "orphans": 0},
        )
        self.assertTrue(await svc.is_active("b", "p", "k"))

    async def test_cooldown_rejects_non_finite_duration(self) -> None:
        svc = CooldownService(None)
        for bad in (math.inf, math.nan, "abc"):
            with self.assertRaises(ValueError):
                # "abc" is deliberately the wrong type: runtime must reject it
                await svc.set("a", "p", "k", bad)  # type: ignore[arg-type]
        await svc.set("a", "p", "k", 5)  # normal path still fine

    async def test_add_many_one_batch_prunes_once_and_keeps_newest(self) -> None:
        db = Database(self.dir / "p.db", log_keep=5, audit_keep=5)
        await db.connect()
        self.addAsyncCleanup(db.close)
        n = await db.logs.add_many(
            [{"message": f"m{i}", "severity": "info", "source": "s"} for i in range(12)]
        )
        self.assertEqual(n, 12)
        rows = await db.logs.recent(100)
        self.assertEqual([r["message"] for r in rows], [f"m{i}" for i in range(7, 12)])
        self.assertEqual(rows[0]["severity"], "INFO")
        await db.audit.add_many([{"account": "a", "content": str(i)} for i in range(9)])
        self.assertEqual(len(await db.audit.recent(100)), 5)


class TestTaskIdsSurviveRestart(_TmpCase):
    async def _boot(self, db_name: str, restore: bool, n: int) -> list[Any]:
        from libzentsuite.core.task_runtime.registry import TaskRegistry
        from libzentsuite.core.task_runtime.runner import TaskRunner
        from libzentsuite.core.task_scheduler import TaskScheduler
        from tests.unit.test_task_scheduler import FakeAudit, FakeLimiter, FakeLogger, FakeSender

        db = Database(self.dir / db_name)
        await db.connect()
        bus = EventBus()
        sched = TaskScheduler(
            bus,
            FakeLogger(),
            FakeLimiter(),
            FakeSender(),
            FakeAudit(),
            default_timeout=5.0,
            history_repo=db.tasks,
            task_runner=TaskRunner(TaskRegistry(), bus),
        )
        if restore:
            await sched.restore_sequence()
        sched.start()
        for _ in range(n):
            sched.submit("alpha", "p", "message", channel_id=1, content="x")
        await sched.stop(drain=True, timeout=5.0)
        ids = [r["id"] for r in await db.tasks.recent(100)]
        await db.close()
        return ids

    async def test_second_boot_archives_its_tasks(self) -> None:
        first = await self._boot("r.db", restore=True, n=3)
        self.assertEqual(first, [1, 2, 3])
        second = await self._boot("r.db", restore=True, n=3)
        # the restarted process archived ALL of its tasks, ids continuing
        self.assertEqual(second, [1, 2, 3, 4, 5, 6])

    async def test_without_restore_the_old_collision_is_real(self) -> None:
        """Documents the defect restore_sequence() fixes."""
        await self._boot("c.db", restore=False, n=3)
        again = await self._boot("c.db", restore=False, n=3)
        self.assertEqual(again, [1, 2, 3])  # new tasks silently NOT archived


class TestCancellationHelper(unittest.IsolatedAsyncioTestCase):
    @unittest.skipIf(
        sys.version_info < (3, 11),
        "Task.cancelling is 3.11+; on 3.10 the helper's getattr guard "
        "returns `unknown` and the count is unobservable",
    )
    async def test_check_does_not_consume_cancellation(self) -> None:
        seen = {}

        async def victim() -> None:
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                assert task is not None  # we are running inside it
                # Task.cancelling() is 3.11+; this test is skipIf-guarded
                # below 3.11, but mypy's typeshed is pinned to 3.10
                before = task.cancelling()  # type: ignore[attr-defined]
                seen["pending"] = outer_cancel_pending()
                seen["unchanged"] = task.cancelling() == before  # type: ignore[attr-defined]
                raise

        task = asyncio.create_task(victim())
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(seen["pending"])
        self.assertTrue(seen["unchanged"])  # old idiom decremented it

    async def test_internal_handler_cancel_is_isolated_not_propagated(self) -> None:
        bus = EventBus()

        async def selfcancel(event: Event) -> None:
            raise asyncio.CancelledError()

        got = []
        bus.subscribe(Event, selfcancel)
        bus.subscribe(Event, lambda e: got.append(1))
        results = await bus.publish(Event())
        self.assertEqual(got, [1])  # later handlers still ran
        self.assertIsInstance(results[0], asyncio.CancelledError)


class TestPersistQueue(unittest.IsolatedAsyncioTestCase):
    class Repo:
        def __init__(self, fail_batches: bool = False, bad: Any = None) -> None:
            self.batches: list[list[dict[str, Any]]] = []
            self.singles: list[dict[str, Any]] = []
            self.fail_batches, self.bad = fail_batches, bad

        async def add_many(self, items: list[dict[str, Any]]) -> int:
            if self.fail_batches:
                raise RuntimeError("batch down")
            self.batches.append(list(items))
            return len(items)

        async def add(self, item: dict[str, Any]) -> None:
            if item.get("n") == self.bad:
                raise RuntimeError("bad row")
            self.singles.append(item)

    async def test_batches_and_preserves_order_on_stop(self) -> None:
        repo = self.Repo()
        pq = PersistQueue("t")
        await pq.start(repo, batch=10, interval=0.01)
        for i in range(35):
            pq.put({"n": i})
        await pq.stop(2.0)
        flat = [x["n"] for b in repo.batches for x in b]
        self.assertEqual(flat, list(range(35)))
        self.assertTrue(all(len(b) <= 10 for b in repo.batches))
        self.assertEqual(pq.stats(), {"db_failures": 0, "dropped": 0})

    async def test_bad_row_isolated_when_batch_fails(self) -> None:
        repo = self.Repo(fail_batches=True, bad=2)
        pq = PersistQueue("t")
        await pq.start(repo, batch=10, interval=0.01)
        for i in range(5):
            pq.put({"n": i})
        await pq.stop(2.0)
        self.assertEqual([x["n"] for x in repo.singles], [0, 1, 3, 4])
        self.assertEqual(pq.stats()["db_failures"], 1)

    async def test_cancelled_stop_leaves_queue_restartable(self) -> None:
        repo = self.Repo()
        pq = PersistQueue("t")
        await pq.start(repo, batch=10, interval=0.01)
        stopper = asyncio.ensure_future(pq.stop(2.0))
        await asyncio.sleep(0)  # parked inside stop()'s first wait
        stopper.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await stopper
        self.assertFalse(pq._stopping)  # used to stay True forever
        assert pq._draining is not None
        self.assertTrue(pq._draining.done())
        await asyncio.wait_for(pq.stop(1.0), 2.0)  # must not hang or join a dead future

    async def test_overflow_counted(self) -> None:
        pq = PersistQueue("t", max_inflight=3)
        for i in range(5):
            pq.put({"n": i})
        self.assertEqual(pq.stats()["dropped"], 2)

    async def test_log_service_uses_batches(self) -> None:
        repo = self.Repo()
        logs = LogService()
        await logs.start_persistence(repo, batch=20, interval=0.01)
        for i in range(50):
            logs.record("INFO", "t", f"m{i}")
        await logs.stop_persistence()
        self.assertEqual(sum(len(b) for b in repo.batches), 50)


class TestLoggingDetails(unittest.TestCase):
    def test_exception_logger_includes_location(self) -> None:
        logs = LogService()
        log = ServiceLogger(logs, "x")
        try:
            raise ValueError("boom")
        except ValueError:
            log.exception("failed")
        msg = logs.tail(1)[0]["message"]
        self.assertIn("ValueError: boom @ test_hardening_phase1.py:", msg)

    def test_tail_filters_and_limits(self) -> None:
        logs = LogService()
        for i in range(10):
            logs.record("INFO" if i % 2 else "ERROR", "s", f"m{i}", account="a")
        out = logs.tail(3, severity="error")
        self.assertEqual([e["message"] for e in out], ["m4", "m6", "m8"])
        self.assertEqual(logs.tail(0), [])


class TestCredentials(_TmpCase):
    def test_single_credentials_error_class(self) -> None:
        self.assertIs(CredentialsError, CoreCredentialsError)

    def test_env_bom_and_inline_comments(self) -> None:
        env = Credentials.parse_env('\ufeffPRIMARY_BOT_ID=123 # the bot\nTOKEN=ab#cd\nQ="x # y"\n')
        self.assertEqual(env, {"PRIMARY_BOT_ID": "123", "TOKEN": "ab#cd", "Q": "x # y"})

    def test_owner_ids_parsed_once(self) -> None:
        creds = Credentials({"OWNER_USER_IDS": "1, 2;3"})
        first = creds.owner_user_ids
        self.assertEqual(first, frozenset({1, 2, 3}))
        self.assertIs(creds.owner_user_ids, first)

    async def test_key_file_created_and_reused(self) -> None:
        # creation and reuse hold on every platform: a second service over
        # the same path must find the first one's key, never replace it
        path = self.dir / "k" / "credentials.key"
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LZ_MASTER_KEY", None)
            svc = CredentialService(None, key_path=path)
            _ = svc.fernet
            self.assertTrue(path.is_file())
            key = path.read_text()
            self.assertEqual(
                CredentialService(None, key_path=path)._load_or_create_key().decode(), key
            )

    @unittest.skipUnless(enforces_file_modes(), "POSIX permission bits are not enforced here")
    async def test_key_file_created_private(self) -> None:
        path = self.dir / "k" / "credentials.key"
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LZ_MASTER_KEY", None)
            _ = CredentialService(None, key_path=path).fernet
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode) & 0o077, 0)

    async def test_corrupt_key_is_credentials_error(self) -> None:
        path = self.dir / "bad.key"
        path.write_text("not-a-fernet-key")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LZ_MASTER_KEY", None)
            with self.assertRaises(CredentialsError):
                _ = CredentialService(None, key_path=path).fernet


class TestBootstrapRobustness(_TmpCase):
    def _config(self) -> Path:
        cfg = self.dir / "cfg"
        cfg.mkdir()
        return cfg

    async def test_failed_build_releases_everything(self) -> None:
        db = Database(self.dir / "b.db")
        creds = Credentials.from_values({"PRIMARY_BOT_ID": "1"})

        # a mid-build failure AFTER some cleanups registered (a malformed
        # rate_limits spec used to be the trigger, but it is now — by
        # design — a skip-and-warn, so fail a later boot step instead)
        async def boom(*args: Any, **kwargs: Any) -> None:
            raise ValueError("mid-build failure")

        with (
            mock.patch("libzentsuite.core.bootstrap._seed_config_defaults", boom),
            self.assertRaises(ValueError),
        ):
            await build(
                config_dir=str(self._config()),
                plugin_dir=str(FIXTURE_PLUGINS),
                client_factory=lambda n, t: None,
                credentials=creds,
                database=db,
                db_path=str(self.dir / "b.db"),  # side-cars stay in the tmpdir
                quiet=True,
            )
        self.assertFalse(db.connection.connected)
        root = logging.getLogger("libzent")
        from libzentsuite.core.logging_service import StdlibBridge

        self.assertFalse([h for h in root.handlers if isinstance(h, StdlibBridge)])

    async def test_malformed_policy_spec_no_longer_bricks_boot(self) -> None:
        db = Database(self.dir / "m.db")
        creds = Credentials.from_values({"PRIMARY_BOT_ID": "1"})
        cfg = self.dir / "cfg-mal"
        cfg.mkdir()
        (cfg / "rate_limits.json").write_text(
            json.dumps({"global": {"message": {"interval": "oops"}}})
        )
        fw = await build(
            config_dir=str(cfg),
            plugin_dir=str(FIXTURE_PLUGINS),
            client_factory=lambda n, t: None,
            credentials=creds,
            database=db,
            db_path=str(self.dir / "m.db"),  # side-cars stay in the tmpdir
            quiet=True,
        )
        await fw.shutdown()
        self.assertFalse(db.connection.connected)
        self.assertEqual(fw.shutdown_failures, [])  # a clean teardown records nothing

    async def test_shutdown_survives_failing_step_and_closes_db(self) -> None:
        db = Database(self.dir / "s.db")
        creds = Credentials.from_values({"PRIMARY_BOT_ID": "1"})
        fw = await build(
            config_dir=str(self._config()),
            plugin_dir=str(FIXTURE_PLUGINS),
            client_factory=lambda n, t: None,
            credentials=creds,
            database=db,
            db_path=str(self.dir / "s.db"),  # side-cars stay in the tmpdir
            quiet=True,
        )

        async def boom() -> dict[str, Any]:
            raise RuntimeError("stop_all exploded")

        # deliberately swap in a failing stop_all: shutdown must survive it
        fw.accounts.stop_all = boom  # type: ignore[method-assign]
        await fw.shutdown()
        self.assertFalse(db.connection.connected)
        # the failure is RECORDED, not swallowed (PR review 2026-11-18):
        # the root-logger warning dies with the detached bridge, the
        # list is the durable witness callers read afterwards
        self.assertEqual(len(fw.shutdown_failures), 1)
        self.assertIn("accounts", fw.shutdown_failures[0])
        self.assertIn("stop_all exploded", fw.shutdown_failures[0])
        await fw.shutdown()  # idempotent
        self.assertEqual(len(fw.shutdown_failures), 1)  # the retry re-recorded nothing

    async def test_a_cancelled_step_keeps_its_payload_in_the_record(self) -> None:
        """The Framework.shutdown() boundary (review round 9): the otel
        bridge's aclose raises CancelledError CARRYING the provider
        failure text (round 8's coexistence rule). The step runner used
        to reduce that to 'step 'otel bridge' was cancelled' - the
        logger flush failure invisible to operators. The message must
        ride the durable record, and the cancellation must still
        re-raise after teardown."""
        db = Database(self.dir / "p.db")
        creds = Credentials.from_values({"PRIMARY_BOT_ID": "1"})
        # ISOLATION (review): with LZ_OTEL_EXPORT set in the dev
        # environment, build() would start a REAL bridge whose handle
        # the fake below replaces - orphaning its subscription and
        # providers, and possibly contacting a real collector
        with mock.patch.dict(os.environ, {"LZ_OTEL_EXPORT": "off"}):
            fw = await build(
                config_dir=str(self._config()),
                plugin_dir=str(FIXTURE_PLUGINS),
                client_factory=lambda n, t: None,
                credentials=creds,
                database=db,
                db_path=str(self.dir / "p.db"),
                quiet=True,
            )

        class _CancelledBridge:
            """aclose as round 8 leaves it: the pending cancellation
            propagating with the provider failure aboard."""

            async def aclose(self) -> None:
                raise asyncio.CancelledError("logger provider close failed: chain failed")

        fw._otel_bridge = _CancelledBridge()
        with self.assertRaises(asyncio.CancelledError):
            await fw.shutdown()
        # the DB still closed (every step ran) and the record carries BOTH
        # the step name AND the provider failure
        self.assertFalse(db.connection.connected)
        self.assertEqual(len(fw.shutdown_failures), 1)
        self.assertIn("otel bridge", fw.shutdown_failures[0])
        self.assertIn("was cancelled", fw.shutdown_failures[0])
        self.assertIn("logger provider close failed", fw.shutdown_failures[0])
        await fw.shutdown()  # idempotent: the retry re-recorded nothing

    async def test_graceful_shutdown_stops_the_task_runner(self) -> None:
        """The teardown audit's finding (2026-12-08): the Task Runtime's
        runner had NO step in Framework.shutdown() - its stop lived only
        in build()'s cleanups (the FAILED-BUILD rollback), so a graceful
        shutdown left the recurrence timers firing over a closed
        database and the persistence writer undrained. The runner step
        now retires the runtime after the plugin drain and before the
        database closes."""
        db = Database(self.dir / "tr.db")
        creds = Credentials.from_values({"PRIMARY_BOT_ID": "1"})
        with mock.patch.dict(os.environ, {"LZ_OTEL_EXPORT": "off"}):
            fw = await build(
                config_dir=str(self._config()),
                plugin_dir=str(FIXTURE_PLUGINS),
                client_factory=lambda n, t: None,
                credentials=creds,
                database=db,
                db_path=str(self.dir / "tr.db"),
                quiet=True,
            )
        runner = fw.plugins._task_runner

        # a RECURRENCE-ENABLED definition (review rounds: the PROBE
        # fixture sets recurrence_allowed=False - schedule() rejected
        # silently and the test never exercised a live occurrence, the
        # dispatch worker, or their teardown)
        from libzentsuite.core.task_runtime.context import TaskContext
        from libzentsuite.core.task_runtime.definitions import (
            TaskDefinition,
            TaskExecutionPolicy,
        )
        from libzentsuite.core.task_runtime.schedules import Recurrence

        occurred = asyncio.Event()

        async def beat(ctx: TaskContext, payload: object) -> object:
            occurred.set()  # the deterministic occurrence seam
            return {"beat": True}

        BEAT = TaskDefinition(
            id="beat",
            name="Beat",
            callable=beat,
            plugin_id="shutdownaudit",
            recurrence_allowed=True,
            execution_policy=TaskExecutionPolicy(requires_account=False),
        )
        runner.register_definition(BEAT)
        submission = await runner.schedule(
            "shutdownaudit", "beat", payload={}, recurrence=Recurrence(every_s=0.05)
        )
        self.assertTrue(submission.accepted, submission.rejection_reason)
        # synchronize on the OCCURRENCE, not a wall-clock sleep (review
        # round: a sleep proves nothing ran; the event proves it did)
        await asyncio.wait_for(occurred.wait(), timeout=5.0)
        self.assertGreater(len(runner._records), 0)

        # ORDER RECORDS (review round: endpoints can pass while the
        # ORDER is wrong): the runner's stopped-state is stamped INTO
        # the database-close entry - the runner must have stopped
        # BEFORE the database closed
        order: list[str] = []
        real_db_close = fw.database.close

        async def recording_db_close() -> None:
            order.append(f"db_close(stopped={runner._stopped})")
            await real_db_close()

        fw.database.close = recording_db_close  # type: ignore[method-assign]

        await fw.shutdown()
        # the runner reached its own terminal state
        self.assertTrue(runner._stopped)
        # ...and STRICTLY BEFORE the database close entered
        self.assertEqual(order, ["db_close(stopped=True)"])
        # and NOTHING dangles: no recurrence timers, no dispatch worker
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        dangling = [t.get_name() for t in pending if "task-schedule-timer" in t.get_name()]
        self.assertEqual(dangling, [])
        # the database closed (the last step) and the teardown was clean
        self.assertFalse(db.connection.connected)
        self.assertEqual(fw.shutdown_failures, [])

    async def test_a_cancelled_caller_does_not_skip_the_runner_teardown_join(self) -> None:
        """The round's Major, at its full depth (verified): a caller
        cancellation landing mid runner-stop used to propagate straight
        through the step - the shutdown loop raced ahead to the database
        close while the runner's writer still drained. The follow-up
        rounds added: the join must survive a SECOND cancellation (the
        first fix's suppress let it break), and the test must park
        INSIDE the real teardown (parking before stop() starts never
        exercises the in-flight join).

        Deterministic throughout: the teardown's ENTRY event is the
        seam (no wall-clock sleeps), the first cancel lands in the
        shield await, and the second in the re-join. Each close records
        the teardown state at entry."""
        from contextlib import suppress as _suppress

        db = Database(self.dir / "tj.db")
        creds = Credentials.from_values({"PRIMARY_BOT_ID": "1"})
        with mock.patch.dict(os.environ, {"LZ_OTEL_EXPORT": "off"}):
            fw = await build(
                config_dir=str(self._config()),
                plugin_dir=str(FIXTURE_PLUGINS),
                client_factory=lambda n, t: None,
                credentials=creds,
                database=db,
                db_path=str(self.dir / "tj.db"),
                quiet=True,
            )
        runner = fw.plugins._task_runner

        # park INSIDE the real teardown: the runner step's stop() call
        # creates the single-flight teardown task, which signals entry
        # and parks - the shutdown is provably IN the runner step
        teardown_entered = asyncio.Event()
        teardown_release = asyncio.Event()
        teardown_completed = asyncio.Event()
        real_teardown = runner._teardown

        async def parking_teardown(timeout: float) -> None:
            teardown_entered.set()
            await teardown_release.wait()
            await real_teardown(timeout)
            teardown_completed.set()

        runner._teardown = parking_teardown  # type: ignore[method-assign]

        # Capture state at entry so a later teardown cannot mask an early close.
        order: list[tuple[str, bool]] = []
        real_plugin_data_close = fw.plugin_data.close

        async def recording_plugin_data() -> None:
            order.append(("plugin_data_close", teardown_release.is_set()))
            await real_plugin_data_close()

        fw.plugin_data.close = recording_plugin_data

        real_db_close = fw.database.close

        async def recording_db_close() -> None:
            order.append(("db_close", teardown_completed.is_set()))
            await real_db_close()

        fw.database.close = recording_db_close  # type: ignore[method-assign]

        task = asyncio.create_task(fw.shutdown())
        try:
            # the shutdown reached the RUNNER step (deterministic): its
            # teardown is in flight and parked
            await asyncio.wait_for(teardown_entered.wait(), timeout=5.0)
            # the FIRST cancellation lands in the step's shield await
            task.cancel()
            await asyncio.sleep(0)  # the catch handler starts the re-join
            # the SECOND cancellation lands in the re-join's await - the
            # join must survive it (the suppress bug let this break)
            task.cancel()
            await asyncio.sleep(0)
            # The runner still needs the database while teardown is parked.
            self.assertTrue(db.connection.connected)
            # the teardown may complete now
            teardown_release.set()
            with _suppress(asyncio.CancelledError):
                await task
        finally:
            # a FAILED assertion must not strand the parked teardown or
            # leave the database open (local review): release and reap
            # the shutdown task on every path
            teardown_release.set()
            await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(runner._stopped)
        self.assertFalse(db.connection.connected)
        self.assertEqual(order, [("plugin_data_close", True), ("db_close", True)])
        self.assertTrue(any("cancelled" in f for f in fw.shutdown_failures))

    async def test_a_dead_teardown_task_exits_the_join_immediately(self) -> None:
        """The discriminator (review round): a shielded teardown task
        that completed AS CANCELLED propagates its result to the join
        without moving OUR cancelling() count - the join must exit
        immediately (never pace the deadline waiting on a task that can
        never finish), the step records the cancellation, and the
        database still closes."""
        db = Database(self.dir / "dt.db")
        creds = Credentials.from_values({"PRIMARY_BOT_ID": "1"})
        with mock.patch.dict(os.environ, {"LZ_OTEL_EXPORT": "off"}):
            fw = await build(
                config_dir=str(self._config()),
                plugin_dir=str(FIXTURE_PLUGINS),
                client_factory=lambda n, t: None,
                credentials=creds,
                database=db,
                db_path=str(self.dir / "dt.db"),
                quiet=True,
            )
        self.addAsyncCleanup(fw.shutdown)
        runner = fw.plugins._task_runner

        teardown_entered = asyncio.Event()
        teardown_release = asyncio.Event()
        real_teardown = runner._teardown

        async def parking_teardown(timeout: float) -> None:
            teardown_entered.set()
            await teardown_release.wait()
            await real_teardown(timeout)

        with mock.patch.object(runner, "_teardown", parking_teardown):
            stop_caller = asyncio.create_task(runner.stop(5.0))
            try:
                await asyncio.wait_for(teardown_entered.wait(), timeout=5.0)
                teardown_task = runner._stop_task
                assert teardown_task is not None
                # stop() shields the shared task, so cancel the teardown directly.
                teardown_task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await stop_caller
                self.assertTrue(teardown_task.cancelled())
            finally:
                teardown_release.set()
                await asyncio.gather(stop_caller, return_exceptions=True)

        started = asyncio.get_event_loop().time()
        with self.assertRaises(asyncio.CancelledError):
            await fw.shutdown()
        elapsed = asyncio.get_event_loop().time() - started
        # the join exited IMMEDIATELY (no multi-second pacing): the
        # generous net is a safety net, not a wait
        self.assertLess(elapsed, 3.0)
        self.assertFalse(db.connection.connected)
        self.assertIn("step 'task runner' was cancelled", fw.shutdown_failures)

    async def test_boot_logs_are_persisted(self) -> None:
        db = Database(self.dir / "l.db")
        creds = Credentials.from_values({"PRIMARY_BOT_ID": "1"})
        fw = await build(
            config_dir=str(self._config()),
            plugin_dir=str(FIXTURE_PLUGINS),
            client_factory=lambda n, t: None,
            credentials=creds,
            database=db,
            db_path=str(self.dir / "l.db"),  # side-cars stay in the tmpdir
            quiet=True,
        )
        await fw.logs.stop_persistence()
        rows = await db.logs.recent(500)
        await fw.shutdown()
        self.assertGreater(len(rows), 0)


class TestConfigValidation(_TmpCase):
    def test_bad_policy_shapes_fail_loud_with_message(self) -> None:
        from libzentsuite.core.config import load_config

        cfg = self.dir / "c"
        cfg.mkdir()
        (cfg / "rate_limits.json").write_text('{"global": [1,2]}')
        with self.assertRaisesRegex(ValueError, "must be JSON objects"):
            load_config(cfg)
        (cfg / "rate_limits.json").write_text('{"lane": {"prefixrate": "x"}}')
        with self.assertRaisesRegex(ValueError, "prefixrate"):
            load_config(cfg)

    def test_bom_json_tolerated(self) -> None:
        from libzentsuite.core.config import load_config

        cfg = self.dir / "c2"
        cfg.mkdir()
        (cfg / "global_settings.json").write_bytes(b'\xef\xbb\xbf{"p": {"a": 1}}')
        self.assertEqual(load_config(cfg).global_settings, {"p": {"a": 1}})


if __name__ == "__main__":
    unittest.main()
