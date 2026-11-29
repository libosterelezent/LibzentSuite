"""PluginManager dispatch-path tests: the flood bound and the quiesce stragglers.

Contracts under test (libzentsuite/core/plugin_manager/manager.py):

* FLOOD BOUND -- ``_on_message``'s two-tier drop-newest admission, per
  account: tier 1 drops the NEW event while STARTED-and-unfinished
  dispatch tasks are at ``dispatch_inflight_limit`` (the slow-handler
  pileup); tier 2 drops it while the unfinished backlog is at 4x the
  limit (the zero-yield drain slice: created-but-unscheduled tasks).
  The drop warning is rate-limited to the first drop and every 50th.
* QUIESCE STRAGGLERS -- ``_quiesce_dispatch``'s bounded join: it waits
  up to ``dispatch_grace_s`` for every running handler, then cancels
  and reaps the stragglers; it abandons a handler that survives the
  cancel and returns immediately when nothing is in flight.

Assertions are state-based (drop counters, the per-account task
bookkeeping, task outcomes); the exceptions are the warning gate (a
logger double) and the quiesce join (a traced asyncio.wait -- a clock
gap cannot prove a join never happened) -- no log capture anywhere.
"""

from __future__ import annotations

import asyncio
import logging
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from libzentsuite.core.event_bus import EventBus, MessageReceived
from libzentsuite.core.plugin_manager import PluginManager
from libzentsuite.core.settings_manager import SettingsManager

if TYPE_CHECKING:
    from collections.abc import Iterable

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "plugins"


class _LoggerSpy:
    """Logger double for the flood-bound warning gate: records every
    ``warning`` call as a raw ``(msg, *args)`` tuple so a test can assert
    WHICH drops warned (the first and every 50th) without log capture."""

    def __init__(self) -> None:
        self.warnings: list[tuple[Any, ...]] = []

    def warning(self, msg: Any, *args: Any) -> None:
        self.warnings.append((msg, *args))

    def info(self, msg: Any, *args: Any) -> None:
        pass

    def exception(self, msg: Any, *args: Any) -> None:
        pass

    def error(self, msg: Any, *args: Any) -> None:
        pass


class FakeRepo:
    """Dict-backed stand-in for database PluginRepository."""

    def __init__(self) -> None:
        self.states: dict[tuple[str, str], bool] = {}
        self.settings_rows: dict[tuple[str, str, str], Any] = {}
        self.metadata: dict[str, dict[str, Any]] = {}

    async def state(self, account: str, plugin: str) -> bool | None:
        return self.states.get((account, plugin))

    async def set_state(self, account: str, plugin: str, enabled: bool) -> None:
        self.states[(account, plugin)] = bool(enabled)

    async def set_setting(self, account: str, plugin: str, key: str, value: Any) -> None:
        self.settings_rows[(account, plugin, key)] = value

    async def all_account_settings(self) -> dict[str, dict[str, dict[str, Any]]]:
        out: dict[str, dict[str, dict[str, Any]]] = {}
        for (acct, plug, key), value in self.settings_rows.items():
            out.setdefault(acct, {}).setdefault(plug, {})[key] = value
        return out

    async def upsert_metadata(
        self, name: str, version: str, description: str, settings_manifest: Any
    ) -> None:
        self.metadata[name] = {
            "name": name,
            "version": version,
            "description": description,
            "settings": settings_manifest,
        }


class FakeServices:
    """Minimal PluginServices stand-in (records sends)."""

    def __init__(self, account: str = "alpha", plugin: str = "spy") -> None:
        self.account = account
        self.plugin = plugin
        self.sent: list[tuple[Any, Any, int]] = []

    async def send_message(self, channel_id: int, content: str, *, priority: int = 1) -> None:
        self.sent.append((channel_id, content, int(priority)))
        return None

    async def send_dm(self, user_id: int, content: str, *, priority: int = 1) -> None:
        self.sent.append((f"dm:{user_id}", content, int(priority)))
        return None

    async def open_dm(self, user_id: int) -> int:
        return 1_000_000 + user_id

    async def wait_for_message(self, check: Any, timeout: float) -> None:
        return None

    async def collect_messages(self, check: Any, idle_timeout: float) -> list[Any]:
        return []

    def publish(self, event: Any) -> None:
        pass

    def validate_channel(self, channel_id: Any) -> None:
        pass

    def describe_channel(self, channel_id: Any) -> str:
        return f"channel-{channel_id}"

    @property
    def credentials(self) -> Any:
        raise NotImplementedError

    @property
    def settings(self) -> dict[str, Any]:
        return {}


def make_manager(
    dispatch_grace_s: float = 1.0,
    dispatch_inflight_limit: int = 100,
    logger: Any = None,
) -> tuple[PluginManager, EventBus, SettingsManager]:
    """PluginManager over the spy fixture with injectable dispatch bounds.

    The in-flight limit controls the flood bound; ``logger`` takes the
    warning-gate double.
    """
    bus = EventBus()
    settings = SettingsManager(bus, logging.getLogger("t"))
    manager = PluginManager(
        bus,
        logger if logger is not None else logging.getLogger("t"),
        settings,
        plugin_repo=FakeRepo(),
        plugin_dir=str(FIXTURES),
        dispatch_grace_s=dispatch_grace_s,
        dispatch_inflight_limit=dispatch_inflight_limit,
    )
    return manager, bus, settings


def message(account: str, message_id: int, content: str) -> MessageReceived:
    """A minimal MessageReceived for the dispatch path."""
    return MessageReceived(
        account=account,
        message_id=message_id,
        channel_id=5,
        author_id=9,
        content=content,
    )


async def await_handler_start(gate: asyncio.Event, which: str, timeout: float = 10.0) -> None:
    """Bounded handler-start wait.

    A plain ``gate.wait()`` hangs the whole test when admission drops
    the event; the bound turns that hang into a failure that names
    what never started. 10s is a failure guard, far above any
    legitimate dispatch start -- not a timing constraint.
    """
    try:
        await asyncio.wait_for(gate.wait(), timeout=timeout)
    except TimeoutError:
        raise AssertionError(
            f"{which} never started within {timeout}s -- admission "
            "dropped the event or the dispatch path is wedged"
        ) from None


async def quiesce_with_traced_joins(
    manager: PluginManager, account: str
) -> list[tuple[frozenset[asyncio.Task[None]], float | None]]:
    """Await ``_quiesce_dispatch`` with ``asyncio.wait`` traced: every
    join the bounded wait performs is recorded as ``(task set,
    timeout)``.

    The empty-in-flight paths assert the trace is EMPTY -- the fast
    path returns without ever joining, which a clock-read gap cannot
    prove.
    """
    joins: list[tuple[frozenset[asyncio.Task[None]], float | None]] = []
    original_wait = asyncio.wait

    async def traced_wait(fs: Any, *args: Any, **kwargs: Any) -> Any:
        joins.append((frozenset(fs), kwargs.get("timeout")))
        return await original_wait(fs, *args, **kwargs)

    asyncio.wait = traced_wait
    try:
        await manager._quiesce_dispatch(account)
    finally:
        asyncio.wait = original_wait
    return joins


class TestFloodBound(unittest.IsolatedAsyncioTestCase):
    """``_on_message``'s two-tier drop-newest admission."""

    async def _one_parked_running(
        self, *, limit: int = 2, logger: Any = None
    ) -> tuple[
        PluginManager,
        EventBus,
        list[asyncio.Event],
        asyncio.Event,
        list[str],
        list[int],
    ]:
        """Attach + activate alpha with the spy's handler replaced by a
        parking one, then publish ONE event and wait until its handler
        has parked. Returns ``(manager, bus, start gates, release gate,
        delivered contents, finished message ids)``; the account holds
        exactly one STARTED-and-unfinished dispatch task on return."""
        manager, bus, _ = make_manager(
            dispatch_grace_s=0.1, dispatch_inflight_limit=limit, logger=logger
        )
        await manager.attach_account("alpha")
        await manager.activate_account("alpha", FakeServices("alpha"))
        inst = manager._accounts["alpha"]["spy"].instance
        gates = [asyncio.Event() for _ in range(2)]
        release = asyncio.Event()
        delivered: list[str] = []
        finished: list[int] = []
        order = 0

        async def handler(ctx: Any, event: Any) -> None:
            nonlocal order
            gates[order].set()
            order += 1
            delivered.append(event.content)
            await release.wait()
            finished.append(event.message_id)

        inst.handle_event = handler
        bus.publish_nowait(message("alpha", 1, "one"))
        await await_handler_start(gates[0], "the parked handler (message one)")
        return manager, bus, gates, release, delivered, finished

    async def test_under_limit_dispatch_proceeds(self) -> None:
        """Below the bound nothing is dropped: with one handler running
        the second event is still admitted and dispatched, and the drop
        counter never even gains the account's key."""
        manager, bus, gates, release, delivered, finished = await self._one_parked_running()
        # one STARTED-and-unfinished task: headroom under the limit (2)
        self.assertEqual(
            manager.dispatch_stats("alpha"), {"in_flight": 1, "running": 1, "dropped": 0}
        )
        bus.publish_nowait(message("alpha", 2, "two"))
        await await_handler_start(gates[1], "the second parked handler (message two)")
        self.assertEqual(
            manager.dispatch_stats("alpha"), {"in_flight": 2, "running": 2, "dropped": 0}
        )
        self.assertNotIn("alpha", manager._dispatch_dropped)
        self.assertEqual(delivered, ["one", "two"])
        tasks = set(manager._pending_by_account["alpha"])  # the two admitted tasks
        release.set()
        await asyncio.gather(*tasks)  # completion is awaited, never slept for
        self.assertEqual(sorted(finished), [1, 2])
        self.assertEqual(
            manager.dispatch_stats("alpha"), {"in_flight": 0, "running": 0, "dropped": 0}
        )
        self.assertIsNone(manager._pending_by_account.get("alpha"))
        self.assertNotIn("alpha", manager._dispatch_started)

    async def test_tier1_running_pileup_drops_new_event(self) -> None:
        """Tier 1: with STARTED-and-unfinished tasks at the limit (the
        backlog still far below 4x it), the NEW event is dropped and no
        task is created for it -- drop-newest never kills in-flight work."""
        manager, bus, gates, release, delivered, finished = await self._one_parked_running()
        bus.publish_nowait(message("alpha", 2, "two"))
        await await_handler_start(gates[1], "the second parked handler (message two)")
        # at the limit: 2 running, backlog 2 (tier 2 needs 8) -- only
        # tier 1 can trip in this state
        self.assertEqual(
            manager.dispatch_stats("alpha"), {"in_flight": 2, "running": 2, "dropped": 0}
        )
        bus.publish_nowait(message("alpha", 3, "three"))
        await bus.drain(timeout=2.0)  # bus delivery is contractual, not a sleep
        self.assertEqual(manager._dispatch_dropped["alpha"], 1)
        self.assertEqual(
            manager.dispatch_stats("alpha"), {"in_flight": 2, "running": 2, "dropped": 1}
        )
        # the dropped event never became a task and never reached a handler
        self.assertEqual(len(manager._pending_by_account["alpha"]), 2)
        self.assertEqual(delivered, ["one", "two"])
        tasks = set(manager._pending_by_account["alpha"])  # the two admitted tasks
        release.set()
        await asyncio.gather(*tasks)  # completion is awaited, never slept for
        self.assertEqual(sorted(finished), [1, 2])
        self.assertIsNone(manager._pending_by_account.get("alpha"))

    async def test_tier2_backlog_burst_dropped(self) -> None:
        """Tier 2: a same-slice burst grows the unfinished backlog to 4x
        the limit while NOTHING has started (created-but-unscheduled
        tasks, the zero-yield drain slice), and the event that meets the
        bound is dropped."""
        manager, bus, _ = make_manager(dispatch_grace_s=0.1, dispatch_inflight_limit=2)
        await manager.attach_account("alpha")
        await manager.activate_account("alpha", FakeServices("alpha"))
        spy = manager._accounts["alpha"]["spy"].instance  # instant handle_event
        await bus.drain(timeout=2.0)  # settle activation's own bus traffic, bounded
        # The burst is submitted DIRECTLY to _on_message with no yield
        # between calls: the created tasks stay unscheduled for the whole
        # burst, so the tier-2 window (backlog at 4x the limit, running
        # == 0) is an explicit synchronous boundary -- no slice budget
        # to pin and no loop turn to hope for.
        for i in range(1, 10):  # 9 events, no awaits in between
            manager._on_message(message("alpha", i, f"burst-{i}"))
        self.assertEqual(manager._dispatch_dropped["alpha"], 1)  # immediate, before any yield
        # nothing STARTED (running 0: tier 1 cannot have tripped) yet the
        # backlog hit 4x the limit: this is the tier-2 drop
        self.assertEqual(
            manager.dispatch_stats("alpha"), {"in_flight": 8, "running": 0, "dropped": 1}
        )
        self.assertNotIn("alpha", manager._dispatch_started)
        # the 8 admitted tasks run (instant handlers) and reap; the 9th
        # event was never delivered
        tasks = set(manager._pending_by_account["alpha"])
        await asyncio.gather(*tasks)  # the admitted tasks complete, deterministically
        self.assertEqual(
            manager.dispatch_stats("alpha"), {"in_flight": 0, "running": 0, "dropped": 1}
        )
        self.assertEqual(len(spy.seen), 8)
        self.assertNotIn("burst-9", {e.content for e in spy.seen})

    async def test_warning_gate_first_drop_and_every_50th(self) -> None:
        """The drop warning fires on the first drop and every 50th after
        it; drop COUNTING itself is never throttled -- every excess event
        is counted even when no warning is emitted."""
        log = _LoggerSpy()
        manager, bus, gates, release, delivered, finished = await self._one_parked_running(
            logger=log
        )
        bus.publish_nowait(message("alpha", 2, "two"))
        await await_handler_start(gates[1], "the second parked handler (message two)")
        for i in range(101, 152):  # 51 more events against the full bound
            bus.publish_nowait(message("alpha", i, f"flood-{i}"))
        await bus.drain(timeout=2.0)  # the whole burst is delivered, contractually
        self.assertEqual(manager._dispatch_dropped["alpha"], 51)
        self.assertEqual(len(delivered), 2)  # only the two pre-flood events were delivered
        flood = [w for w in log.warnings if str(w[0]).startswith("dispatch queue full")]
        self.assertEqual([w[-1] for w in flood], [1, 50])
        tasks = set(manager._pending_by_account["alpha"])  # the two admitted tasks
        release.set()
        await asyncio.gather(*tasks)  # completion is awaited, never slept for
        self.assertEqual(sorted(finished), [1, 2])
        self.assertEqual(
            manager.dispatch_stats("alpha"), {"in_flight": 0, "running": 0, "dropped": 51}
        )


class TestQuiesceDispatch(unittest.IsolatedAsyncioTestCase):
    """``_quiesce_dispatch``: the bounded join over in-flight dispatch.

    Called directly on the manager: deactivation wraps this join with
    activation-fence machinery that is out of scope here -- the dispatch
    contract is the join itself."""

    async def test_no_tasks_returns_immediately(self) -> None:
        """Nothing in flight: the join returns without waiting out the
        grace. The grace is left at 1.0s for this path (nothing has to
        trigger): a waited join would cost a full second, and the traced
        asyncio.wait proves no join EVER ran -- a clock gap alone can
        false-pass."""
        manager, _, _ = make_manager(dispatch_grace_s=1.0, dispatch_inflight_limit=2)
        await manager.attach_account("alpha")
        await manager.activate_account("alpha", FakeServices("alpha"))
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        joins = await quiesce_with_traced_joins(manager, "alpha")
        self.assertLess(loop.time() - t0, 0.5)  # half the grace: no wait happened
        self.assertEqual(joins, [])  # the fast path returns WITHOUT joining
        self.assertNotIn("alpha", manager._pending_by_account)
        self.assertEqual(
            manager.dispatch_stats("alpha"), {"in_flight": 0, "running": 0, "dropped": 0}
        )

    async def test_all_tasks_done_returns_immediately(self) -> None:
        """A done task still in the bookkeeping short-circuits the join
        the same way. The production flow reaps finished tasks before
        any observer can see them (the done callback pops the set), so
        this transient state is constructed directly: a completed task
        added to the account's set. The traced asyncio.wait proves the
        join never ran at all."""
        manager, _, _ = make_manager(dispatch_grace_s=1.0, dispatch_inflight_limit=2)
        await manager.attach_account("alpha")
        await manager.activate_account("alpha", FakeServices("alpha"))
        loop = asyncio.get_running_loop()
        finished = loop.create_task(asyncio.sleep(0))
        await finished
        manager._pending_by_account.setdefault("alpha", set()).add(finished)
        t0 = loop.time()
        joins = await quiesce_with_traced_joins(manager, "alpha")
        self.assertLess(loop.time() - t0, 0.5)  # did not wait out the grace
        self.assertEqual(joins, [])  # a done task never triggers the join either
        # quiesce leaves done-task bookkeeping to the reaper: untouched
        self.assertEqual(manager._pending_by_account["alpha"], {finished})

    async def test_fast_path_joins_handlers_within_grace(self) -> None:
        """Quiesce joins both handlers without cancelling either one."""
        grace = 0.1
        manager, bus, _ = make_manager(dispatch_grace_s=grace, dispatch_inflight_limit=2)
        await manager.attach_account("alpha")
        await manager.activate_account("alpha", FakeServices("alpha"))
        inst = manager._accounts["alpha"]["spy"].instance
        gates = {1: asyncio.Event(), 2: asyncio.Event()}
        releases = {1: asyncio.Event(), 2: asyncio.Event()}
        landed: list[int] = []

        async def handler(ctx: Any, event: MessageReceived) -> None:
            gates[event.message_id].set()
            await releases[event.message_id].wait()
            landed.append(event.message_id)

        inst.handle_event = handler
        bus.publish_nowait(message("alpha", 1, "one"))
        await await_handler_start(gates[1], "the first parked handler (message one)")
        (first,) = manager._pending_by_account["alpha"]
        bus.publish_nowait(message("alpha", 2, "two"))
        await await_handler_start(gates[2], "the second parked handler (message two)")
        tasks = set(manager._pending_by_account["alpha"])
        (second,) = tasks - {first}

        join_started = asyncio.Event()
        original_wait = asyncio.wait

        async def join(
            waiting: Iterable[asyncio.Task[None]],
            *,
            timeout: float | None = None,
            return_when: str = asyncio.ALL_COMPLETED,
        ) -> tuple[set[asyncio.Task[None]], set[asyncio.Task[None]]]:
            waiting = set(waiting)
            join_started.set()
            self.assertEqual(waiting, tasks)
            self.assertEqual(timeout, grace)
            self.assertEqual(return_when, asyncio.ALL_COMPLETED)
            # Keep the real all-completed join, with the test controlling completion.
            return await original_wait(waiting, return_when=return_when)

        with patch.object(asyncio, "wait", join):
            quiescing = asyncio.create_task(manager._quiesce_dispatch("alpha"))
            try:
                async with asyncio.timeout(10):
                    await join_started.wait()
                    releases[1].set()
                    await first
                    self.assertFalse(second.done())
                    self.assertFalse(quiescing.done())
                    releases[2].set()
                    await quiescing

                self.assertEqual(landed, [1, 2])
                for task in tasks:
                    self.assertTrue(task.done())
                    self.assertFalse(task.cancelled())
                self.assertNotIn("alpha", manager._pending_by_account)
                self.assertNotIn("alpha", manager._dispatch_started)
            finally:
                for task in (*tasks, quiescing):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, quiescing, return_exceptions=True)

    async def test_straggler_cancelled_and_reaped_after_grace(self) -> None:
        """Grace expires before cancellation, and quiesce reaps the straggler."""
        grace = 0.1
        manager, bus, _ = make_manager(dispatch_grace_s=grace, dispatch_inflight_limit=2)
        await manager.attach_account("alpha")
        await manager.activate_account("alpha", FakeServices("alpha"))
        inst = manager._accounts["alpha"]["spy"].instance
        started = asyncio.Event()
        parked = asyncio.Event()
        ghost_writes: list[str] = []

        async def handler(ctx: Any, event: Any) -> None:
            started.set()
            await parked.wait()
            ghost_writes.append("ghost-row")

        inst.handle_event = handler
        bus.publish_nowait(message("alpha", 1, "one"))
        await await_handler_start(started, "the straggler handler (message one)")
        (task,) = manager._pending_by_account["alpha"]
        waits = 0

        async def wait_for_grace(
            waiting: Iterable[asyncio.Task[None]], *, timeout: float
        ) -> tuple[set[asyncio.Task[None]], set[asyncio.Task[None]]]:
            nonlocal waits
            waits += 1
            self.assertEqual(set(waiting), {task})
            self.assertEqual(timeout, grace)
            if waits == 1:
                self.assertFalse(task.done())
                self.assertEqual(task.cancelling(), 0)
                return set(), {task}  # The initial grace expires.
            self.assertEqual(waits, 2)
            self.assertGreater(task.cancelling(), 0)
            await asyncio.gather(task, return_exceptions=True)
            return {task}, set()

        try:
            with patch.object(asyncio, "wait", wait_for_grace):
                async with asyncio.timeout(10):
                    await manager._quiesce_dispatch("alpha")

            self.assertEqual(waits, 2)
            self.assertTrue(task.cancelled())
            self.assertEqual(ghost_writes, [])
            self.assertNotIn("alpha", manager._pending_by_account)
            self.assertNotIn("alpha", manager._dispatch_started)
            self.assertEqual(
                manager.dispatch_stats("alpha"), {"in_flight": 0, "running": 0, "dropped": 0}
            )
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_surviving_cancel_is_abandoned_bounded(self) -> None:
        """Quiesce abandons a still-pending survivor after a second bounded wait."""
        grace = 0.1
        manager, bus, _ = make_manager(dispatch_grace_s=grace, dispatch_inflight_limit=2)
        await manager.attach_account("alpha")
        await manager.activate_account("alpha", FakeServices("alpha"))
        inst = manager._accounts["alpha"]["spy"].instance
        started = asyncio.Event()
        parked = asyncio.Event()
        cancellation_seen = asyncio.Event()
        release_survivor = asyncio.Event()

        async def handler(ctx: Any, event: Any) -> None:
            started.set()
            try:
                await parked.wait()
            except asyncio.CancelledError:
                cancellation_seen.set()
                await release_survivor.wait()

        inst.handle_event = handler
        bus.publish_nowait(message("alpha", 1, "one"))
        await await_handler_start(started, "the surviving handler (message one)")
        (task,) = manager._pending_by_account["alpha"]
        waits = 0

        async def wait_for_grace(
            waiting: Iterable[asyncio.Task[None]], *, timeout: float
        ) -> tuple[set[asyncio.Task[None]], set[asyncio.Task[None]]]:
            nonlocal waits
            waits += 1
            self.assertEqual(set(waiting), {task})
            self.assertEqual(timeout, grace)
            if waits == 1:
                self.assertEqual(task.cancelling(), 0)
            else:
                self.assertEqual(waits, 2)
                self.assertGreater(task.cancelling(), 0)
                await cancellation_seen.wait()
            self.assertFalse(task.done())
            return set(), {task}  # The task outlives each simulated grace period.

        try:
            with patch.object(asyncio, "wait", wait_for_grace):
                async with asyncio.timeout(10):
                    await manager._quiesce_dispatch("alpha")

            self.assertEqual(waits, 2)
            self.assertFalse(task.done())
            self.assertEqual(manager._pending_by_account["alpha"], {task})
            self.assertEqual(manager.dispatch_stats("alpha")["in_flight"], 1)
        finally:
            if not task.done():
                task.cancel()
            # If quiesce failed before cancelling, cleanup's cancel is the one swallowed.
            release_survivor.set()
            await asyncio.gather(task, return_exceptions=True)

        self.assertTrue(task.cancelled())
        self.assertNotIn("alpha", manager._pending_by_account)


if __name__ == "__main__":
    unittest.main()
