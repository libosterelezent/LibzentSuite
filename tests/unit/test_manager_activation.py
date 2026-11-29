"""Tier-3 tests: PluginManager ACTIVATION race hardening.

Contracts under test (libzentsuite/core/plugin_manager/manager.py):

1. THE ACTIVATION EPOCH FENCE (activate_account): each activation captures
   the account's epoch; a teardown that proceeds past an unsettled
   activation bumps it, and the still-running activation -- a hook cannot
   be cancelled, it runs in the caller's task -- must UNDO its
   just-committed runtime (teardown) and STOP, so the remaining runtimes
   never run their hooks on a down account.
2. THE SNAPSHOT + IDENTITY RECHECK (activate_account): iteration walks a
   snapshot of the account's runtime map. A runtime replaced or removed
   while hooks were parked is skipped; a runtime replaced AFTER its hook
   committed gets a scoped teardown of the OLD instance (the reload race),
   so whatever on_enable started cannot leak.
3. THE SETTLE TIMEOUT (_await_activation_settled): when an activation
   does not settle within the timeout, a FENCING waiter (deactivation)
   bumps the epoch, logs the warning with the fence flag and proceeds; a
   non-fencing waiter (re-activation) waits without bumping -- its timing
   out must never unload plugins on an account that is still running.

Every interleaving is driven by per-instance asyncio.Event gates on the
fixture plugins: ``entered`` fires when on_enable starts, ``park`` holds
it until the test releases it. No timing race and no wall-clock sleep
triggers the fence; the two settle-timeout tests shrink the injectable
timeout instead (the timer is the mechanism under test, and the parked
hook makes its outcome deterministic: the waiter can only proceed
through the timeout, never around it).
"""

import asyncio
import logging
import tempfile
import unittest
from pathlib import Path
from typing import Any

from libzentsuite.core.event_bus import EventBus
from libzentsuite.core.plugin_manager import PluginManager, PluginRuntime
from libzentsuite.core.settings_manager import SettingsManager

#: Source of the gated fixture plugins. Written into a disposable dir as
#: "apark" (package layout, activates FIRST -- loader names sort) and
#: "bplain" (single-file layout, activates second): the loop order every
#: fence/identity test below relies on. Both park in on_enable on
#: per-instance gates; a test pre-sets ``park`` to let the hook pass
#: straight through, and leaves it unset to park the activation there.
GATED_PLUGIN_SRC = '''\
"""Gated fixture plugin ({name}): records lifecycle calls, parks in on_enable."""

import asyncio

from libzentsuite.core.plugin_base import PluginBase, PluginContext


class GatedPlugin(PluginBase):
    name = "{name}"
    version = "1.0.0"
    description = "parks its on_enable on a test-held gate"

    def __init__(self) -> None:
        self.calls: list[str] = []
        # set when on_enable STARTS (tests park on this)
        self.entered: asyncio.Event = asyncio.Event()
        # on_enable blocks here until the test releases it
        self.park: asyncio.Event = asyncio.Event()

    async def on_load(self, ctx: PluginContext) -> None:
        self.calls.append("on_load")

    async def on_enable(self, ctx: PluginContext) -> None:
        self.calls.append("on_enable")
        self.entered.set()
        await self.park.wait()

    async def on_disable(self, ctx: PluginContext) -> None:
        self.calls.append("on_disable")

    async def on_unload(self, ctx: PluginContext) -> None:
        self.calls.append("on_unload")
'''


class FakeServices:
    """Minimal PluginServices stand-in (object form, never a factory).

    Activation only needs the duck-check surface (non-callable, has
    ``send_message``) plus an object the contexts can carry; nothing here
    is invoked on the paths under test.
    """

    def __init__(self, account: str = "alpha") -> None:
        self.account = account

    async def send_message(self, channel_id: int, content: str, *, priority: int = 1) -> None:
        return None


class _SettleWarningHandler(logging.Handler):
    """Turn the settle-timeout warning into an awaitable gate.

    The timeout's only side effect visible to a test that must NOT
    release the parked hook yet is the log record; ``seen`` is set the
    moment the manager logs it, so the test can await the waiter's
    passage without sleeping on the timer.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.records: list[str] = []
        self.seen: asyncio.Event = asyncio.Event()

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        self.records.append(message)
        if "did not settle" in message:
            self.seen.set()


def make_manager(plugin_dir: Path) -> tuple[PluginManager, EventBus, SettingsManager]:
    """PluginManager over a disposable plugin dir (the house fixture shape)."""
    bus = EventBus()
    settings = SettingsManager(bus, logging.getLogger("t"))
    manager = PluginManager(
        bus,
        logging.getLogger("t"),
        settings,
        plugin_repo=None,
        plugin_dir=str(plugin_dir),
    )
    return manager, bus, settings


async def start_parked_activation(
    manager: PluginManager, account: str = "alpha"
) -> tuple[asyncio.Task[None], Any]:
    """Start activate_account and park it inside apark's on_enable.

    Returns (task, parker) once the hook is provably parked: it set
    ``entered`` after the account's activation event was cleared, so any
    later settle wait on this account can only end through its timeout.
    """
    parker = manager._accounts[account]["apark"].instance
    task = asyncio.create_task(manager.activate_account(account, FakeServices(account)))
    await parker.entered.wait()
    return task, parker


class _GatedPluginDirTestCase(unittest.IsolatedAsyncioTestCase):
    """Shared scaffolding: a disposable dir with the two gated plugins."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        apark = root / "apark"
        apark.mkdir()
        (apark / "__init__.py").write_text(GATED_PLUGIN_SRC.format(name="apark"))
        (root / "bplain.py").write_text(GATED_PLUGIN_SRC.format(name="bplain"))
        self.plugin_dir = root

    def tearDown(self) -> None:
        self._tmp.cleanup()


class TestActivationUndisturbed(_GatedPluginDirTestCase):
    """The baseline: nothing interferes, the activation settles cleanly."""

    async def test_activation_completes_without_interference(self) -> None:
        manager, _bus, _settings = make_manager(self.plugin_dir)
        await manager.attach_account("alpha")
        apark = manager._accounts["alpha"]["apark"].instance
        bplain = manager._accounts["alpha"]["bplain"].instance
        apark.park.set()  # gates open: nothing parks, nothing races
        bplain.park.set()
        await manager.activate_account("alpha", FakeServices("alpha"))
        for runtime in manager._accounts["alpha"].values():
            self.assertTrue(runtime.active)
            self.assertTrue(runtime.loaded)
        # both plugins ran their hook pair, in lifecycle order
        self.assertEqual(apark.calls, ["on_load", "on_enable"])
        self.assertEqual(bplain.calls, ["on_load", "on_enable"])
        # no fence was ever armed: the epoch never left its default
        self.assertEqual(manager._activation_epoch.get("alpha", 0), 0)
        # and the activation settled: the in-flight marker is idle again
        self.assertTrue(manager._activation_events["alpha"].is_set())


class TestActivationSettleWait(_GatedPluginDirTestCase):
    """Contract 3, the non-fencing side: a second activation serializes
    behind an in-flight one, and its settle wait times out WITHOUT
    bumping the epoch or unloading anything on the running account."""

    async def test_second_activation_waits_for_parked_first(self) -> None:
        manager, _bus, _settings = make_manager(self.plugin_dir)
        await manager.attach_account("alpha")
        apark = manager._accounts["alpha"]["apark"].instance
        bplain = manager._accounts["alpha"]["bplain"].instance
        bplain.park.set()  # bplain passes through once the loop reaches it
        task, parker = await start_parked_activation(manager)

        second = asyncio.create_task(manager.activate_account("alpha", FakeServices("alpha")))
        for _ in range(2):
            await asyncio.sleep(0)  # let `second` reach its settle wait
        # the first activation is parked mid-hook: the second must sit in
        # its settle wait, not run a single hook underneath it
        self.assertFalse(second.done())
        self.assertEqual(apark.calls, ["on_load", "on_enable"])
        self.assertEqual(bplain.calls, [])

        parker.park.set()  # the first settles, releasing the second's wait
        await task
        await second
        # the first ran the full load; the second re-enabled each plugin
        self.assertEqual(apark.calls, ["on_load", "on_enable", "on_enable"])
        self.assertEqual(bplain.calls, ["on_load", "on_enable", "on_enable"])
        for runtime in manager._accounts["alpha"].values():
            self.assertTrue(runtime.active)
        self.assertEqual(manager._activation_epoch.get("alpha", 0), 0)

    async def test_reactivation_settle_timeout_does_not_fence(self) -> None:
        manager, _bus, _settings = make_manager(self.plugin_dir)
        await manager.attach_account("alpha")
        apark = manager._accounts["alpha"]["apark"].instance
        apark.park.set()  # apark commits first; the PARK is in bplain
        bplain = manager._accounts["alpha"]["bplain"].instance
        manager._activation_settle_timeout_s = 0.05

        task = asyncio.create_task(manager.activate_account("alpha", FakeServices("alpha")))
        await bplain.entered.wait()  # apark committed; bplain is parked
        self.assertTrue(manager._accounts["alpha"]["apark"].active)

        # the re-activation's settle wait can ONLY end via its timeout
        # (the first activation stays parked) -- await the warning it logs
        handler = _SettleWarningHandler()
        logger = logging.getLogger("t")
        second = asyncio.create_task(manager.activate_account("alpha", FakeServices("alpha")))
        logger.addHandler(handler)
        try:
            await handler.seen.wait()
        finally:
            logger.removeHandler(handler)

        # waiting without fencing: no epoch bump, no fence flag in the
        # warning, and the RUNNING plugin was not torn down
        self.assertEqual(manager._activation_epoch.get("alpha", 0), 0)
        settle = [m for m in handler.records if "did not settle" in m]
        self.assertEqual(len(settle), 1)
        self.assertNotIn("will be fenced", settle[0])
        self.assertNotIn("on_disable", apark.calls)
        self.assertNotIn("on_unload", apark.calls)

        bplain.park.set()  # both activations finish
        await task
        await second
        for runtime in manager._accounts["alpha"].values():
            self.assertTrue(runtime.active)
        self.assertEqual(manager._activation_epoch.get("alpha", 0), 0)


class TestActivationEpochFence(_GatedPluginDirTestCase):
    """Contract 1: a fenced late activation undoes its commit and stops."""

    async def test_epoch_bump_fences_parked_activation(self) -> None:
        manager, _bus, _settings = make_manager(self.plugin_dir)
        await manager.attach_account("alpha")
        bplain = manager._accounts["alpha"]["bplain"].instance
        bplain.park.set()  # fail fast if the fence fails to stop the loop
        task, parker = await start_parked_activation(manager)

        # bump the epoch exactly as the settle-timeout fence does
        # (manager.py:784): a teardown proceeded past this unsettled
        # activation while its hook was parked
        manager._activation_epoch["alpha"] = manager._activation_epoch.get("alpha", 0) + 1

        parker.park.set()  # the parked hook finally returns
        await task

        # the hook committed active=True, but the fence UNDID it: the
        # fenced runtime is torn down, nothing of it stays running
        apark_runtime = manager._accounts["alpha"]["apark"]
        self.assertFalse(apark_runtime.active)
        self.assertFalse(apark_runtime.loaded)
        self.assertEqual(parker.calls, ["on_load", "on_enable", "on_disable", "on_unload"])
        # the loop STOPPED: the remaining runtime never ran its hooks
        self.assertEqual(bplain.calls, [])
        self.assertFalse(manager._accounts["alpha"]["bplain"].active)
        # the fence marker stays bumped for any straggler still in flight
        self.assertEqual(manager._activation_epoch["alpha"], 1)

    async def test_deactivate_settle_timeout_fences_late_activation(self) -> None:
        manager, _bus, _settings = make_manager(self.plugin_dir)
        await manager.attach_account("alpha")
        bplain = manager._accounts["alpha"]["bplain"].instance
        bplain.park.set()
        # shrink the injectable settle timeout: the timer IS the mechanism
        # under test, and the parked hook makes its outcome deterministic
        manager._activation_settle_timeout_s = 0.05
        task, parker = await start_parked_activation(manager)

        with self.assertLogs("t", level="WARNING") as logs:
            await manager.deactivate_account("alpha")

        # the WAITER side: the settle wait timed out, the epoch was
        # bumped, the warning carries the fence flag, and the teardown
        # proceeded without hanging on the parked hook
        self.assertEqual(manager._activation_epoch["alpha"], 1)
        settle = [line for line in logs.output if "did not settle" in line]
        self.assertEqual(len(settle), 1)
        self.assertIn("the late activation will be fenced", settle[0])
        # teardown ran WITHOUT the hook: on_unload fired while it was parked
        self.assertEqual(parker.calls, ["on_load", "on_enable", "on_unload"])

        # the STRAGGLER side: release the hook -- its commit must not
        # resurrect the runtime the deactivation already tore down
        parker.park.set()
        await task
        apark_runtime = manager._accounts["alpha"]["apark"]
        self.assertFalse(apark_runtime.active)
        self.assertFalse(apark_runtime.loaded)
        # on_disable is the fence's compensation; on_unload already ran
        self.assertEqual(parker.calls, ["on_load", "on_enable", "on_unload", "on_disable"])
        # the loop never reached the second runtime
        self.assertEqual(bplain.calls, [])
        self.assertFalse(manager._accounts["alpha"]["bplain"].active)


class TestActivationIdentityRecheck(_GatedPluginDirTestCase):
    """Contract 2: the snapshot + identity recheck around parked hooks."""

    async def test_replaced_after_commit_gets_scoped_teardown(self) -> None:
        manager, _bus, _settings = make_manager(self.plugin_dir)
        await manager.attach_account("alpha")
        bplain = manager._accounts["alpha"]["bplain"].instance
        bplain.park.set()
        task, parker = await start_parked_activation(manager)

        # simulate the reload race: apark's entry is replaced while its
        # activation hook is parked (reload_plugin installs a fresh runtime)
        old_runtime = manager._accounts["alpha"]["apark"]
        new_instance = manager._loader.create("apark")
        replacement = PluginRuntime(name="apark", instance=new_instance)
        manager._accounts["alpha"]["apark"] = replacement

        parker.park.set()  # the old instance's hook commits; the identity
        await task  # recheck then notices the replacement

        # the OLD instance committed active=True on a runtime nobody can
        # reach anymore: it got its scoped teardown, hooks and all
        self.assertEqual(parker.calls, ["on_load", "on_enable", "on_disable", "on_unload"])
        self.assertFalse(old_runtime.active)
        self.assertFalse(old_runtime.loaded)
        # the replacement is untouched: no hooks fired on it
        self.assertIs(manager._accounts["alpha"]["apark"], replacement)
        self.assertFalse(replacement.active)
        self.assertEqual(new_instance.calls, [])
        # no account-wide fence: the epoch never moved, and the remaining
        # runtime activated normally
        self.assertEqual(manager._activation_epoch.get("alpha", 0), 0)
        self.assertTrue(manager._accounts["alpha"]["bplain"].active)
        self.assertEqual(bplain.calls, ["on_load", "on_enable"])

    async def test_replaced_while_parked_is_skipped(self) -> None:
        manager, _bus, _settings = make_manager(self.plugin_dir)
        await manager.attach_account("alpha")
        old_bplain = manager._accounts["alpha"]["bplain"]
        old_bplain.instance.park.set()  # fail fast if the loop wrongly runs it
        task, parker = await start_parked_activation(manager)

        # bplain is replaced while apark's hook is parked: the snapshot
        # entry is stale by the time the loop reaches it
        new_instance = manager._loader.create("bplain")
        replacement = PluginRuntime(name="bplain", instance=new_instance)
        manager._accounts["alpha"]["bplain"] = replacement

        parker.park.set()
        await task

        # apark activated normally ...
        self.assertTrue(manager._accounts["alpha"]["apark"].active)
        self.assertEqual(parker.calls, ["on_load", "on_enable"])
        # ... but the replaced runtime was SKIPPED: neither the old
        # instance nor the replacement ran any activation hooks
        self.assertEqual(old_bplain.instance.calls, [])
        self.assertFalse(old_bplain.active)
        self.assertIs(manager._accounts["alpha"]["bplain"], replacement)
        self.assertEqual(new_instance.calls, [])
        self.assertFalse(replacement.active)
        self.assertEqual(manager._activation_epoch.get("alpha", 0), 0)

    async def test_removed_while_parked_is_skipped(self) -> None:
        manager, _bus, _settings = make_manager(self.plugin_dir)
        await manager.attach_account("alpha")
        old_bplain = manager._accounts["alpha"]["bplain"]
        old_bplain.instance.park.set()  # fail fast if the loop wrongly runs it
        task, parker = await start_parked_activation(manager)

        # unload/reload pops the entry while apark's hook is parked
        manager._accounts["alpha"].pop("bplain")

        parker.park.set()
        await task

        self.assertTrue(manager._accounts["alpha"]["apark"].active)
        self.assertEqual(parker.calls, ["on_load", "on_enable"])
        # the removed runtime was skipped, not activated
        self.assertEqual(old_bplain.instance.calls, [])
        self.assertFalse(old_bplain.active)
        self.assertNotIn("bplain", manager._accounts["alpha"])
        self.assertEqual(manager._activation_epoch.get("alpha", 0), 0)
