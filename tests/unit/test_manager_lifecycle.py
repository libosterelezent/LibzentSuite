"""PluginManager tier-4 tests: the LIFECYCLE and DISPLAY surfaces.

Contracts under test (libzentsuite/core/plugin_manager/manager.py):

* RELOAD / UNLOAD -- ``reload_plugin`` validates the fresh import
  BEFORE any teardown (a broken file leaves the live runtime AND the
  loader record intact), restores live instances on every assigned
  account, re-activates where the account is running, carries the live
  settings-dict identity over, silently disables a runtime whose
  settings no longer resolve, contains a failing re-activation, skips
  accounts detached mid-reload, quiesces in-flight dispatch before the
  teardown hooks fire, and detaches the stale UI registration;
  ``unload_plugin`` fires both teardown hooks exactly once per account,
  skips accounts that never held the plugin, discovers lazily, detaches
  the UI registration and drops the plugin from the discovered set
  while keeping the inert runtime entries for a later reload.
* UI SURVIVAL -- deactivation never detaches a plugin's UI definition
  (definitions end only at plugin boundaries: unload and reload);
  ``_ui_active_elsewhere`` reports whether any OTHER account still
  holds the plugin active; ``ui_registry`` exposes the registry.
* ACTIVATION EDGES -- ``activate_account`` without an attach raises;
  ``_activate_one`` silently disables on settings-resolution failure
  and resets ``loaded`` on a cancelled or failing ``on_load`` so the
  load stays retry-able.
* TOGGLES / SETTINGS -- ``set_enabled`` on a stopped account moves
  flag + persistence without firing hooks; ``refresh_settings``
  re-resolves live dicts in place (scoped; a failure keeps the previous
  values); ``clear_setting`` unmasks the bound profile layer and pops
  keys when the plugin declares no schema.
* DISPLAY / SUPPORT -- ``manifests``/``names`` lazy discovery,
  ``live_settings`` identity and None paths, ``services_for`` wiring,
  ``close`` reaping pending dispatch, ``_ui_ctx`` cache and rebuild,
  ``host_cog``/``unhost_cog`` against the real cog host,
  ``invoke_handler`` guards, and the ``_ManagerSettingsApi`` surface
  (schema/binding/profiles reads, set/clear delegation, and the
  four-layer ``effective`` merge with its raw-fallback and
  channel-scope rules).

Out of scope, owned by the sibling tiers: dispatch admission and the
flood bound (test_manager_dispatch.py), activation epochs, fences and
identity rechecks (test_manager_activation.py), validation errors
(test_manager_validation.py), and the profile-layer fallbacks of
``_bound_profile_settings`` (test_manager_profiles.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from libzentsuite.core.errors import PluginError, SettingsValidationError
from libzentsuite.core.event_bus import (
    EventBus,
    MessageReceived,
    PluginEnabledChanged,
    PluginUnloaded,
)
from libzentsuite.core.plugin_manager import PluginManager
from libzentsuite.core.plugin_manager.cog_host import PluginCogHost
from libzentsuite.core.plugin_manager.manager import _ManagerSettingsApi
from libzentsuite.core.settings_manager import SettingsManager

if TYPE_CHECKING:
    from collections.abc import Mapping

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "plugins"

#: a plugin file the rescan test drops into a disposable tree
LATE_PLUGIN_SRC = (
    "from libzentsuite.core.plugin_base import PluginBase\n"
    "class LatePlugin(PluginBase):\n"
    "    name = 'late'\n"
)


class FakeRepo:
    """Dict-backed stand-in for the database PluginRepository.

    ``db`` carries the profile/binding back-reference the manager's
    duck-typed reads reach through (``_db``).
    """

    def __init__(self, db: Any | None = None) -> None:
        self._db = db
        self.states: dict[tuple[str, str], bool] = {}
        self.settings_rows: dict[tuple[str, str, str], Any] = {}
        self.deleted_rows: list[tuple[str, str, str]] = []
        self.metadata: dict[str, dict[str, Any]] = {}
        self.fail_state_read = False
        self.state_read_failures = 0

    async def state(self, account: str, plugin: str) -> bool | None:
        if self.fail_state_read:
            self.state_read_failures += 1
            raise RuntimeError("state read exploded")
        return self.states.get((account, plugin))

    async def set_state(self, account: str, plugin: str, enabled: bool) -> None:
        self.states[(account, plugin)] = bool(enabled)

    async def set_setting(self, account: str, plugin: str, key: str, value: Any) -> None:
        self.settings_rows[(account, plugin, key)] = value

    async def delete_setting(self, account: str, plugin: str, key: str) -> None:
        self.deleted_rows.append((account, plugin, key))
        self.settings_rows.pop((account, plugin, key), None)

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
    """Minimal PluginServices stand-in (identity-checked in the tests)."""

    def __init__(self, account: str = "alpha", plugin: str = "spy") -> None:
        self.account = account
        self.plugin = plugin
        self.sent: list[tuple[Any, Any, int]] = []

    async def send_message(self, channel_id: int, content: str, *, priority: int = 1) -> None:
        self.sent.append((channel_id, content, int(priority)))

    def publish(self, event: Any) -> None:
        pass

    def validate_channel(self, channel_id: Any) -> None:
        pass

    def describe_channel(self, channel_id: Any) -> str:
        return f"channel-{channel_id}"

    @property
    def settings(self) -> dict[str, Any]:
        return {}


class UiRegistryDouble:
    """Recording stand-in for the plugin UI registry (the Stage-C seam)."""

    def __init__(self) -> None:
        self.registered: list[str] = []
        self.detached: list[str] = []

    def register(self, plugin: str) -> None:
        self.registered.append(plugin)

    def detach(self, plugin: str) -> None:
        self.detached.append(plugin)


class FakeBot:
    """Library-Bot stand-in for the cog host: add_cog/remove_cog recorded."""

    def __init__(self) -> None:
        self.added: list[Any] = []
        self.removed: list[str] = []

    async def add_cog(self, cog: Any) -> None:
        self.added.append(cog)

    async def remove_cog(self, name: str) -> None:
        self.removed.append(name)


class FakeProfileRepo:
    """plugin_profiles stand-in: get()/list() over stored records."""

    def __init__(self) -> None:
        self.records: dict[tuple[str, str], Any] = {}
        self.listed: dict[str, list[Any]] = {}
        self.fail_get: set[str] = set()
        self.fail_list = False

    async def get(self, plugin: str, profile: str) -> Any:
        if plugin in self.fail_get:
            raise RuntimeError(f"profile read failed for {plugin}")
        return self.records.get((plugin, profile))

    async def list(self, plugin: str) -> list[Any]:
        if self.fail_list:
            raise RuntimeError("profile list failed")
        return list(self.listed.get(plugin, []))


class FakeBindingRepo:
    """account_plugins stand-in: a bindings() reader.

    ``bindings`` is the default mapping served for every account;
    ``per_account`` overrides specific accounts so two accounts can
    hold DIFFERENT bindings -- a same-map-for-everyone double cannot
    tell an account-scoped read from a global one.
    """

    def __init__(
        self,
        bindings: Mapping[str, str | None],
        per_account: Mapping[str, Mapping[str, str | None]] | None = None,
    ) -> None:
        self._bindings = dict(bindings)
        self._per_account = {a: dict(b) for a, b in (per_account or {}).items()}
        self.broken = False

    async def bindings(self, account: str) -> dict[str, str | None]:
        if self.broken:
            raise RuntimeError("binding read failed")
        if account in self._per_account:
            return dict(self._per_account[account])
        return dict(self._bindings)


class FakeDb:
    """The _db back-reference the manager's duck-typed reads reach through."""

    def __init__(self, profiles: Any, bindings: Any) -> None:
        self.plugin_profiles = profiles
        self.account_plugins = bindings


def make_manager(
    repo: FakeRepo | None = None,
    plugin_dir: Path | None = None,
    global_layer: Mapping[str, Any] | None = None,
    ui_registry: Any | None = None,
) -> tuple[PluginManager, EventBus, SettingsManager]:
    """PluginManager over the spy fixture (the house fixture shape).

    ``repo`` feeds BOTH the manager (attach-time state reads) and the
    settings manager (persisted setting rows), so persistence stays
    part of the observable contract.
    """
    bus = EventBus()
    settings = SettingsManager(
        bus, logging.getLogger("t"), plugin_repo=repo, global_layer=global_layer
    )
    manager = PluginManager(
        bus,
        logging.getLogger("t"),
        settings,
        plugin_repo=repo,
        plugin_dir=str(plugin_dir if plugin_dir is not None else FIXTURES),
        ui_registry=ui_registry,
    )
    return manager, bus, settings


def message(account: str, message_id: int, content: str) -> MessageReceived:
    """A minimal MessageReceived for the dispatch-support paths."""
    return MessageReceived(
        account=account,
        message_id=message_id,
        channel_id=5,
        author_id=9,
        content=content,
    )


class _TempPluginDirTestCase(unittest.IsolatedAsyncioTestCase):
    """A disposable copy of the fixture tree.

    Reload/unload tests rewrite plugin source: the shared checked-in
    tree must never be mutated (the CI flake test_plugin_reload
    documents). __pycache__ rides along harmlessly -- the loader skips
    underscore-prefixed entries.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        shutil.copytree(FIXTURES, root, dirs_exist_ok=True)
        self.plugin_dir = root

    def tearDown(self) -> None:
        self._tmp.cleanup()


class TestDiscoverySurfaces(unittest.IsolatedAsyncioTestCase):
    """manifests()/names(): the lazy first-touch discovery."""

    async def test_manifests_and_names_discover_lazily(self) -> None:
        manager, _, _ = make_manager()
        self.assertFalse(manager._discovered)  # nothing scanned yet
        names = manager.names()
        self.assertIn("spy", names)
        self.assertIn("echo", names)
        self.assertEqual(names, sorted(names))
        self.assertTrue(manager._discovered)  # the read itself discovered
        manifests = manager.manifests()
        self.assertEqual([m["name"] for m in manifests], sorted(m["name"] for m in manifests))
        spy = next(m for m in manifests if m["name"] == "spy")
        self.assertEqual(spy["version"], "1.0.0")
        self.assertTrue(any(s["name"] == "count" for s in spy["settings"]))
        self.assertEqual(manager.names(), names)  # stable on re-read


class TestAttachEdgePaths(unittest.IsolatedAsyncioTestCase):
    """The attach-time failure branches: a failing state read defaults
    to enabled; a settings-resolution failure disables THAT plugin."""

    async def test_failing_state_read_defaults_to_enabled(self) -> None:
        repo = FakeRepo()
        repo.fail_state_read = True
        manager, _, _ = make_manager(repo=repo)
        await manager.attach_account("alpha", allowed={"spy"})
        spy = manager._accounts["alpha"]["spy"]
        self.assertTrue(spy.enabled)  # the failed read falls back to enabled
        self.assertIsNone(spy.last_error)  # a repo failure is not a plugin error
        self.assertGreaterEqual(repo.state_read_failures, 1)

    async def test_attach_settings_failure_disables_the_plugin(self) -> None:
        # count is bounded 0..10 in the spy schema: 99 cannot resolve
        manager, _, _ = make_manager(global_layer={"spy": {"count": 99}})
        await manager.attach_account("alpha")
        spy = manager._accounts["alpha"]["spy"]
        self.assertFalse(spy.enabled)
        assert spy.last_error is not None
        self.assertIn("settings:", spy.last_error)
        self.assertEqual(spy.error_count, 1)
        state = {s["name"]: s for s in manager.states("alpha")}
        self.assertFalse(state["spy"]["enabled"])  # the display shows it
        self.assertEqual(state["spy"]["error_count"], 1)
        self.assertTrue(state["echo"]["enabled"])  # the account survives
        # a plugin disabled at attach never runs a hook at activation
        await manager.activate_account("alpha", FakeServices("alpha"))
        self.assertFalse(spy.active)
        self.assertEqual(spy.instance.calls, [])


class TestReloadValidation(_TempPluginDirTestCase):
    """reload_plugin validates the fresh import BEFORE any teardown."""

    async def test_rescan_key_rediscovers_new_files(self) -> None:
        manager, _, _ = make_manager(plugin_dir=self.plugin_dir)
        manager.discover()
        self.assertNotIn("late", manager.names())
        (self.plugin_dir / "late.py").write_text(LATE_PLUGIN_SRC)
        out = await manager.reload_plugin("__rescan__")
        self.assertEqual(out["plugin"], "__rescan__")
        self.assertEqual(out["restored_accounts"], 0)
        self.assertIn("late", out["discovered"])
        self.assertIn("late", manager.names())

    async def test_failed_reimport_preserves_the_working_copy(self) -> None:
        manager, _, _ = make_manager(plugin_dir=self.plugin_dir)
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        rt = manager._accounts["alpha"]["spy"]
        inst = rt.instance
        source = self.plugin_dir / "spy" / "__init__.py"
        good = source.read_text()
        source.write_text("def broken(:\n")
        try:
            with self.assertRaises(PluginError):
                await manager.reload_plugin("spy")  # the broken scan propagates
        finally:
            source.write_text(good)
        # NOTHING was torn down: the live runtime is intact
        self.assertIs(manager._accounts["alpha"]["spy"], rt)
        self.assertTrue(rt.active)
        self.assertEqual(inst.calls, ["on_load", "on_enable"])  # no teardown hooks
        # and the loader record was RESTORED (review finding #6): the
        # plugin is still known and constructable, not "unknown"
        self.assertIn("spy", manager.names())
        fresh = manager._loader.create("spy")
        self.assertIsNot(fresh, inst)

    async def test_failed_rescan_of_unknown_plugin_still_raises(self) -> None:
        manager, _, _ = make_manager(plugin_dir=self.plugin_dir)
        manager.discover()
        source = self.plugin_dir / "spy" / "__init__.py"
        good = source.read_text()
        source.write_text("def broken(:\n")
        # trace the rescan so the test can TELL a scan failure from an
        # unknown-name rejection (the message check below does the rest)
        scans: list[int] = []
        orig_discover = manager._loader.discover

        def traced_discover() -> Any:
            scans.append(1)
            return orig_discover()

        loader_seam: Any = manager._loader
        loader_seam.discover = traced_discover
        try:
            with self.assertRaises(PluginError) as caught:
                await manager.reload_plugin("nope")  # unknown name, broken tree
        finally:
            source.write_text(good)
        # the raise came FROM THE SCAN: the message names the import
        # failure, not the unknown name, and the rescan ran exactly once
        self.assertIn("error importing plugin", str(caught.exception))
        self.assertNotIn("unknown plugin", str(caught.exception))
        self.assertEqual(len(scans), 1)
        self.assertIn("spy", manager.names())  # the loader records survived

    async def test_reload_of_vanished_plugin_restores_record_and_runtime(self) -> None:
        manager, _, _ = make_manager(plugin_dir=self.plugin_dir)
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        rt = manager._accounts["alpha"]["spy"]
        shutil.rmtree(self.plugin_dir / "spy")
        with self.assertRaises(PluginError) as caught:
            await manager.reload_plugin("spy")
        self.assertIn("unknown plugin", str(caught.exception))
        # the record was restored and nothing was torn down
        self.assertIn("spy", manager.names())
        self.assertIs(manager._accounts["alpha"]["spy"], rt)
        self.assertTrue(rt.active)
        self.assertEqual(rt.instance.calls, ["on_load", "on_enable"])


class TestReloadChoreography(_TempPluginDirTestCase):
    """The reload restore loop: teardown once, restore live, re-activate
    only where the account is running, carry the live settings dict."""

    async def test_reload_teardown_and_reactivation_on_two_accounts(self) -> None:
        registry = UiRegistryDouble()
        manager, bus, _ = make_manager(ui_registry=registry, plugin_dir=self.plugin_dir)
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.attach_account("beta", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        await manager.activate_account("beta", FakeServices("beta"))
        old_a = manager._accounts["alpha"]["spy"]
        old_b = manager._accounts["beta"]["spy"]
        carried_settings = old_a.settings

        out = await manager.reload_plugin("spy")

        self.assertEqual(out, {"plugin": "spy", "restored_accounts": 2, "reactivated_accounts": 2})
        self.assertEqual(registry.detached, ["spy"])  # the stale UI unregistered
        # both OLD instances were torn down exactly once, in lifecycle order
        self.assertEqual(old_a.instance.calls, ["on_load", "on_enable", "on_disable", "on_unload"])
        self.assertEqual(old_b.instance.calls, ["on_load", "on_enable", "on_disable", "on_unload"])
        # the replacements are LIVE and re-activated
        new_a = manager._accounts["alpha"]["spy"]
        new_b = manager._accounts["beta"]["spy"]
        self.assertIsNot(new_a, old_a)
        self.assertIsNot(new_b, old_b)
        self.assertIsNot(new_a.instance, old_a.instance)
        self.assertTrue(new_a.active)
        self.assertTrue(new_b.active)
        self.assertEqual(new_a.instance.calls, ["on_load", "on_enable"])
        # the live settings dict IDENTITY carries over: the cached
        # services facade keeps its live view of the replacement
        self.assertIs(new_a.settings, carried_settings)
        self.assertEqual(new_a.settings["greeting"], "hi")
        # and the replacement receives events again (alpha-scoped only)
        bus.publish_nowait(message("alpha", 1, "hi"))
        await bus.drain(timeout=2.0)  # bus delivery is contractual, not a sleep
        self.assertEqual(len(new_a.instance.seen), 1)
        self.assertEqual(new_b.instance.seen, [])

    async def test_reload_restores_but_does_not_reactivate_stopped_account(self) -> None:
        manager, _, _ = make_manager(plugin_dir=self.plugin_dir)
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.attach_account("beta", allowed={"spy"})  # never activated
        await manager.activate_account("alpha", FakeServices("alpha"))

        out = await manager.reload_plugin("spy")

        self.assertEqual(out["restored_accounts"], 2)
        self.assertEqual(out["reactivated_accounts"], 1)
        beta_rt = manager._accounts["beta"]["spy"]
        self.assertIsNotNone(beta_rt.instance)  # restored with a live instance
        self.assertFalse(beta_rt.active)
        self.assertFalse(beta_rt.loaded)
        self.assertEqual(beta_rt.instance.calls, [])  # no hooks on a stopped account
        self.assertTrue(manager._accounts["alpha"]["spy"].active)

    async def test_reload_with_failing_constructor_restores_instanceless(self) -> None:
        manager, _, _ = make_manager(plugin_dir=self.plugin_dir)
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        old = manager._accounts["alpha"]["spy"]
        source = self.plugin_dir / "spy" / "__init__.py"
        good = source.read_text()
        source.write_text(
            "from libzentsuite.core.plugin_base import PluginBase\n"
            "class SpyPlugin(PluginBase):\n"
            "    name = 'spy'\n"
            "    def __init__(self):\n"
            "        raise RuntimeError('constructor explodes')\n"
        )
        try:
            out = await manager.reload_plugin("spy")
        finally:
            source.write_text(good)
        self.assertEqual(out["restored_accounts"], 1)
        self.assertEqual(out["reactivated_accounts"], 0)  # nothing to drive
        # the old instance WAS torn down properly
        self.assertEqual(old.instance.calls, ["on_load", "on_enable", "on_disable", "on_unload"])
        rt = manager._accounts["alpha"]["spy"]
        self.assertIsNone(rt.instance)  # restored inert: constructor failed
        self.assertFalse(rt.active)

    async def test_reload_settings_failure_disables_the_restored_runtime(self) -> None:
        profiles = FakeProfileRepo()
        bindings = FakeBindingRepo({"spy": "default"})
        repo = FakeRepo(db=FakeDb(profiles, bindings))
        manager, _, _ = make_manager(repo=repo, plugin_dir=self.plugin_dir)
        await manager.attach_account("alpha", allowed={"spy"})  # healthy at attach
        # the bound profile turns invalid between attach and reload
        profiles.records[("spy", "default")] = SimpleNamespace(settings={"count": 99})
        out = await manager.reload_plugin("spy")
        self.assertEqual(out["restored_accounts"], 1)
        self.assertEqual(out["reactivated_accounts"], 0)  # the account never ran
        rt = manager._accounts["alpha"]["spy"]
        self.assertFalse(rt.enabled)  # silently disabled, never zombie
        self.assertFalse(rt.active)
        assert rt.last_error is not None
        self.assertIn("settings:", rt.last_error)

    async def test_reload_contains_a_flaky_services_factory(self) -> None:
        manager, _, _ = make_manager(plugin_dir=self.plugin_dir)
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        facade = FakeServices("alpha", "spy")
        calls = {"n": 0}

        def flaky(name: str) -> Any:
            calls["n"] += 1
            if calls["n"] > 1:  # teardown got its facade; the re-activation fails
                raise RuntimeError("factory exploded on re-activation")
            return facade

        manager._services["alpha"] = flaky
        out = await manager.reload_plugin("spy")  # must not raise

        self.assertEqual(out["restored_accounts"], 1)
        self.assertEqual(out["reactivated_accounts"], 0)  # the failure is contained
        rt = manager._accounts["alpha"]["spy"]
        self.assertIsNotNone(rt.instance)  # the replacement itself is intact
        self.assertFalse(rt.active)

    async def test_reload_skips_accounts_detached_midway(self) -> None:
        manager, _, _ = make_manager(plugin_dir=self.plugin_dir)
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.attach_account("beta", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        await manager.activate_account("beta", FakeServices("beta"))
        parked = asyncio.Event()
        release = asyncio.Event()
        first = {"gated": False}
        old_create = manager._loader.create

        def create_gated(name: str) -> Any:
            inst: Any = old_create(name)
            if not first["gated"]:  # only alpha's replacement parks
                first["gated"] = True

                async def slow_enable(ctx: Any) -> None:
                    parked.set()
                    await release.wait()

                inst.on_enable = slow_enable
            return inst

        loader_seam: Any = manager._loader
        loader_seam.create = create_gated
        reloading = asyncio.create_task(manager.reload_plugin("spy"))
        await parked.wait()  # alpha's re-activation is parked mid-hook
        manager.detach_account("beta")  # the account goes away while we work
        release.set()
        out = await reloading
        self.assertEqual(out["restored_accounts"], 1)  # beta was skipped
        self.assertNotIn("beta", manager._accounts)
        self.assertTrue(manager._accounts["alpha"]["spy"].active)

    async def test_reload_quiesces_inflight_handler_before_hooks(self) -> None:
        manager, bus, _ = make_manager(plugin_dir=self.plugin_dir)
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        inst = manager._accounts["alpha"]["spy"].instance
        order: list[str] = []
        started = asyncio.Event()
        release = asyncio.Event()
        orig_disable = inst.on_disable

        async def handler(ctx: Any, event: Any) -> None:
            started.set()
            await release.wait()
            order.append("handler-write")  # the late write

        async def traced_disable(ctx: Any) -> None:
            order.append("on_disable")
            await orig_disable(ctx)

        inst.handle_event = handler
        inst.on_disable = traced_disable
        quiesce_entered = asyncio.Event()
        orig_quiesce = manager._quiesce_dispatch

        async def traced_quiesce(account: str) -> None:
            quiesce_entered.set()
            await orig_quiesce(account)

        manager._quiesce_dispatch = traced_quiesce
        bus.publish_nowait(message("alpha", 1, "x"))
        await started.wait()
        reloading = asyncio.create_task(manager.reload_plugin("spy"))
        # bounded: a reload that finishes WITHOUT quiescing fails here
        # with a diagnostic instead of hanging on quiesce_entered.wait()
        quiesce_task = asyncio.create_task(quiesce_entered.wait())
        done, _ = await asyncio.wait(
            {quiesce_task, reloading}, timeout=10.0, return_when=asyncio.FIRST_COMPLETED
        )
        quiesce_task.cancel()  # the watcher is obsolete now; never leaks
        with contextlib.suppress(asyncio.CancelledError):
            await quiesce_task
        if reloading in done:
            self.fail(
                "reload_plugin finished without quiescing dispatch -- the "
                "in-flight handler was never joined"
            )
        self.assertIn(
            quiesce_task,
            done,
            "neither quiesce nor reload completion within 10s -- the reload is wedged",
        )
        self.assertFalse(reloading.done())  # parked on the in-flight handler
        release.set()
        out = await reloading
        order.append("reload-done")
        # the handler's write landed BEFORE the teardown hooks ran
        self.assertEqual(order, ["handler-write", "on_disable", "reload-done"])
        self.assertEqual(out["restored_accounts"], 1)
        self.assertEqual(out["reactivated_accounts"], 1)
        await asyncio.sleep(0)  # the done-callback reap
        self.assertIsNone(manager._pending_by_account.get("alpha"))


class TestUnloadChoreography(_TempPluginDirTestCase):
    """unload_plugin: teardown on every holding account, UI detach, and
    removal from the discovered set (runtime entries stay inert)."""

    async def test_unload_fires_both_hook_pairs_on_active_accounts(self) -> None:
        registry = UiRegistryDouble()
        manager, bus, _ = make_manager(ui_registry=registry, plugin_dir=self.plugin_dir)
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.attach_account("beta", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        await manager.activate_account("beta", FakeServices("beta"))
        inst_a = manager._accounts["alpha"]["spy"].instance
        inst_b = manager._accounts["beta"]["spy"].instance
        unloaded: list[PluginUnloaded] = []
        bus.subscribe(PluginUnloaded, unloaded.append)

        out = await manager.unload_plugin("spy")

        self.assertEqual(out, {"plugin": "spy", "detached_accounts": 2})
        self.assertEqual(inst_a.calls, ["on_load", "on_enable", "on_disable", "on_unload"])
        self.assertEqual(inst_b.calls, ["on_load", "on_enable", "on_disable", "on_unload"])
        for acct in ("alpha", "beta"):
            rt = manager._accounts[acct]["spy"]
            self.assertFalse(rt.active)
            self.assertFalse(rt.loaded)
            self.assertIsNone(rt.instance)  # entries stay, inert, for reload
        self.assertEqual(registry.detached, ["spy"])  # the UI definition ends here
        await bus.drain()
        self.assertEqual(
            sorted(e.account for e in unloaded if e.plugin == "spy"), ["alpha", "beta"]
        )
        self.assertNotIn("spy", manager.names())  # not re-offered until a rescan

    async def test_unload_skips_accounts_without_the_plugin(self) -> None:
        manager, _, _ = make_manager(plugin_dir=self.plugin_dir)
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.attach_account("beta", allowed={"echo"})  # beta holds no spy
        await manager.activate_account("alpha", FakeServices("alpha"))
        await manager.activate_account("beta", FakeServices("beta"))
        beta_echo = manager._accounts["beta"]["echo"]

        out = await manager.unload_plugin("spy")

        self.assertEqual(out["detached_accounts"], 1)
        self.assertIsNone(manager._accounts["alpha"]["spy"].instance)
        self.assertTrue(beta_echo.active)  # beta untouched
        self.assertIn("echo", manager.names())

    async def test_unload_before_any_discovery_scans_lazily(self) -> None:
        manager, _, _ = make_manager(plugin_dir=self.plugin_dir)
        self.assertFalse(manager._discovered)
        out = await manager.unload_plugin("spy")
        self.assertEqual(out, {"plugin": "spy", "detached_accounts": 0})
        self.assertNotIn("spy", manager.names())  # scanned, then removed


class TestCogHosting(unittest.IsolatedAsyncioTestCase):
    """host_cog/unhost_cog against the real PluginCogHost: the guards
    (no runtime, no COG declared) and the attach/detach round trip."""

    async def test_host_cog_without_a_runtime_returns_none(self) -> None:
        manager, _, _ = make_manager()
        manager.cog_host = PluginCogHost()
        bot = FakeBot()
        await manager.attach_account("alpha", allowed={"spy"})
        # probe is discovered but NOT attached to alpha: no runtime, no cog
        self.assertIsNone(await manager.host_cog("alpha", "probe", bot))
        self.assertEqual(bot.added, [])

    async def test_host_cog_for_a_plugin_without_cog_returns_none(self) -> None:
        manager, _, _ = make_manager()
        manager.cog_host = PluginCogHost()
        bot = FakeBot()
        await manager.attach_account("alpha", allowed={"spy"})  # spy declares no COG
        self.assertIsNone(await manager.host_cog("alpha", "spy", bot))
        self.assertEqual(bot.added, [])

    async def test_host_cog_builds_and_returns_the_cog(self) -> None:
        manager, _, _ = make_manager()
        manager.cog_host = PluginCogHost()
        bot = FakeBot()
        await manager.attach_account("alpha", allowed={"probe"})
        paced = FakeServices("alpha", "probe")

        cog = await manager.host_cog("alpha", "probe", bot, paced=paced)

        self.assertIsNotNone(cog)
        assert cog is not None
        self.assertEqual(bot.added, [cog])  # added to the account's Bot
        self.assertIs(cog.services.paced, paced)  # the facade rides the toolbox
        self.assertEqual(cog.services.account, "alpha")
        self.assertEqual(cog.services.plugin, "probe")

    async def test_unhost_cog_removes_once_and_is_idempotent(self) -> None:
        manager, _, _ = make_manager()
        manager.cog_host = PluginCogHost()
        bot = FakeBot()
        await manager.attach_account("alpha", allowed={"probe"})
        cog = await manager.host_cog("alpha", "probe", bot)
        assert cog is not None

        self.assertTrue(await manager.unhost_cog("alpha", "probe"))
        self.assertEqual(bot.removed, [type(cog).__name__])
        self.assertFalse(await manager.unhost_cog("alpha", "probe"))  # already gone
        self.assertEqual(bot.removed, [type(cog).__name__])


class TestActivateGuards(unittest.IsolatedAsyncioTestCase):
    """activate_account's no-attach guard."""

    async def test_activate_without_attach_raises(self) -> None:
        manager, _, _ = make_manager()
        with self.assertRaises(PluginError) as caught:
            await manager.activate_account("alpha", FakeServices("alpha"))
        self.assertIn("has no attached plugins", str(caught.exception))


class TestActivateOneFailures(unittest.IsolatedAsyncioTestCase):
    """_activate_one's failure isolation: a settings failure silently
    disables; a cancelled or failing on_load stays retry-able."""

    async def test_settings_failure_silently_disables_the_plugin(self) -> None:
        profiles = FakeProfileRepo()
        bindings = FakeBindingRepo({"spy": "default"})
        repo = FakeRepo(db=FakeDb(profiles, bindings))
        manager, _, _ = make_manager(repo=repo)
        await manager.attach_account("alpha")  # healthy at attach time
        spy = manager._accounts["alpha"]["spy"]
        self.assertTrue(spy.enabled)
        # the bound profile turns invalid between attach and activate
        profiles.records[("spy", "default")] = SimpleNamespace(settings={"count": 99})

        await manager.activate_account("alpha", FakeServices("alpha"))

        self.assertFalse(spy.enabled)  # silent disable: no raise
        self.assertFalse(spy.active)
        assert spy.last_error is not None
        self.assertIn("settings:", spy.last_error)
        self.assertEqual(spy.error_count, 1)
        self.assertEqual(spy.instance.calls, [])  # no hook ever ran
        self.assertTrue(manager._accounts["alpha"]["echo"].active)  # isolation

    async def test_cancelled_activation_leaves_the_load_retryable(self) -> None:
        manager, _, _ = make_manager()
        await manager.attach_account("alpha", allowed={"spy"})
        spy = manager._accounts["alpha"]["spy"]
        inst = spy.instance
        entered = asyncio.Event()
        park = asyncio.Event()

        async def slow_on_load(ctx: Any) -> None:
            inst.calls.append("on_load")
            entered.set()
            await park.wait()  # the activation is parked mid-load

        inst.on_load = slow_on_load
        activating = asyncio.create_task(manager.activate_account("alpha", FakeServices("alpha")))
        await entered.wait()
        activating.cancel()  # a bounded stop abandons the activation
        with contextlib.suppress(asyncio.CancelledError):
            await activating

        # the interrupted load is retry-able: no error, no zombie state
        self.assertFalse(spy.loaded)
        self.assertFalse(spy.active)
        self.assertTrue(spy.enabled)
        self.assertIsNone(spy.last_error)

        park.set()  # the retry passes straight through
        await manager.activate_account("alpha", FakeServices("alpha"))
        self.assertTrue(spy.active)
        self.assertEqual(inst.calls, ["on_load", "on_load", "on_enable"])

    async def test_cancelled_mid_enable_keeps_the_completed_load(self) -> None:
        manager, _, _ = make_manager()
        await manager.attach_account("alpha", allowed={"spy"})
        spy = manager._accounts["alpha"]["spy"]
        inst = spy.instance
        entered = asyncio.Event()
        park = asyncio.Event()

        async def slow_on_enable(ctx: Any) -> None:
            inst.calls.append("on_enable")
            entered.set()
            await park.wait()  # the activation is parked mid-enable

        inst.on_enable = slow_on_enable
        activating = asyncio.create_task(manager.activate_account("alpha", FakeServices("alpha")))
        await entered.wait()
        activating.cancel()  # a bounded stop abandons the activation
        with contextlib.suppress(asyncio.CancelledError):
            await activating

        # the load already completed: it is NOT reset (only a cancelled
        # load is retry-able) and no error is recorded
        self.assertTrue(spy.loaded)
        self.assertFalse(spy.active)
        self.assertIsNone(spy.last_error)

        park.set()  # the retry passes straight through
        await manager.activate_account("alpha", FakeServices("alpha"))
        self.assertTrue(spy.active)
        # on_load ran exactly once: the completed load was kept
        self.assertEqual(inst.calls, ["on_load", "on_enable", "on_enable"])

    async def test_failed_load_stays_retryable(self) -> None:
        manager, _, _ = make_manager()
        await manager.attach_account("alpha", allowed={"spy"})
        spy = manager._accounts["alpha"]["spy"]
        inst = spy.instance

        async def bad_on_load(ctx: Any) -> None:
            raise RuntimeError("on_load exploded")

        async def good_on_load(ctx: Any) -> None:
            inst.calls.append("on_load")

        inst.on_load = bad_on_load
        await manager.activate_account("alpha", FakeServices("alpha"))
        self.assertFalse(spy.enabled)  # the failed activation disabled it
        self.assertFalse(spy.active)
        self.assertFalse(spy.loaded)  # the failed load is retry-able
        assert spy.last_error is not None
        self.assertIn("on_load", spy.last_error)
        self.assertIn("RuntimeError", spy.last_error)

        inst.on_load = good_on_load
        await manager.set_enabled("alpha", "spy", True)  # the retry
        self.assertTrue(spy.active)
        self.assertTrue(spy.loaded)
        self.assertEqual(inst.calls, ["on_load", "on_enable"])


class TestServicesAndClose(unittest.IsolatedAsyncioTestCase):
    """services_for, close(), and the quiet deactivate guard."""

    async def test_services_for_reflects_the_wiring(self) -> None:
        manager, _, _ = make_manager()
        await manager.attach_account("alpha", allowed={"spy"})
        self.assertIsNone(manager.services_for("alpha", "spy"))  # never started
        made: dict[str, FakeServices] = {}
        await manager.activate_account(
            "alpha", lambda name: made.setdefault(name, FakeServices("alpha", name))
        )
        self.assertIs(manager.services_for("alpha", "spy"), made["spy"])
        await manager.deactivate_account("alpha")
        self.assertIsNone(manager.services_for("alpha", "spy"))  # popped at stop

    async def test_close_cancels_pending_dispatch_and_stops_routing(self) -> None:
        manager, bus, _ = make_manager()
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        inst = manager._accounts["alpha"]["spy"].instance
        started = asyncio.Event()
        parked = asyncio.Event()

        async def handler(ctx: Any, event: Any) -> None:
            started.set()
            await parked.wait()  # in flight when close() lands

        inst.handle_event = handler
        bus.publish_nowait(message("alpha", 1, "x"))
        await started.wait()
        task = next(iter(manager._pending_by_account["alpha"]))

        manager.close()

        self.assertFalse(task.done())  # cancellation is scheduled, not instant
        await asyncio.sleep(0.05)  # the cancel lands and the reaper runs
        self.assertTrue(task.cancelled())
        self.assertEqual(manager._pending_by_account, {})  # cleared by close
        self.assertNotIn("alpha", manager._dispatch_started)  # reaped anyway
        self.assertEqual(manager._pending, set())
        # the subscriptions are gone: a later event routes nowhere
        bus.publish_nowait(message("alpha", 2, "y"))
        await asyncio.sleep(0.05)
        self.assertEqual(inst.seen, [])
        self.assertEqual(manager._pending, set())
        parked.set()  # hygiene: nothing waits on it anymore

    async def test_deactivate_unknown_account_is_a_quiet_noop(self) -> None:
        manager, _, _ = make_manager()
        await manager.deactivate_account("ghost")  # never attached
        await manager.attach_account("alpha", allowed={"spy"})
        manager.detach_account("alpha")
        await manager.deactivate_account("alpha")  # detached: runtimes gone
        self.assertEqual(manager._accounts, {})


class TestUiSurvival(unittest.IsolatedAsyncioTestCase):
    """The UI lifecycle: definitions survive account deactivation and
    end only at plugin boundaries; the registry property exposes the
    registry; _ui_active_elsewhere answers the survival query."""

    async def test_ui_registry_property_exposes_the_registry(self) -> None:
        registry = UiRegistryDouble()
        manager, _, _ = make_manager(ui_registry=registry)
        self.assertIs(manager.ui_registry, registry)
        bare, _, _ = make_manager()
        self.assertIsNone(bare.ui_registry)

    async def test_deactivation_never_detaches_ui_definitions(self) -> None:
        registry = UiRegistryDouble()
        manager, _, _ = make_manager(ui_registry=registry)
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.attach_account("beta", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        await manager.activate_account("beta", FakeServices("beta"))

        # the merged UI contract (deactivate_account): a stopped account
        # ends its RUNTIME association only -- the plugin-wide UI
        # definition survives ANY deactivation (the page stays usable
        # for restart). Definitions end at plugin boundaries only:
        # unload and reload detach them (their tests above).
        await manager.deactivate_account("alpha")  # one account stops
        self.assertEqual(registry.detached, [])
        await manager.deactivate_account("beta")  # the last one stops too
        self.assertEqual(registry.detached, [])  # definitions still survive
        # and the survival query agrees: no account holds spy active
        self.assertFalse(manager._ui_active_elsewhere("spy", excluding="alpha"))

    async def test_ui_active_elsewhere_tracks_other_active_accounts(self) -> None:
        manager, _, _ = make_manager()
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.attach_account("beta", allowed={"spy"})
        await manager.attach_account("gamma", allowed={"echo"})  # gamma holds no spy
        await manager.activate_account("alpha", FakeServices("alpha"))
        await manager.activate_account("beta", FakeServices("beta"))
        # both hold it: excluding either leaves the other
        self.assertTrue(manager._ui_active_elsewhere("spy", excluding="alpha"))
        self.assertTrue(manager._ui_active_elsewhere("spy", excluding="beta"))
        # gamma's absent runtime is skipped, not an error
        self.assertTrue(manager._ui_active_elsewhere("spy", excluding="gamma"))
        await manager.deactivate_account("beta")
        # beta excluded and inactive: alpha is the only other holder
        self.assertTrue(manager._ui_active_elsewhere("spy", excluding="beta"))
        # alpha excluded: nobody else holds spy active
        self.assertFalse(manager._ui_active_elsewhere("spy", excluding="alpha"))
        # an unloaded runtime (instance torn away) is not a holder either
        await manager.unload_plugin("spy")
        self.assertFalse(manager._ui_active_elsewhere("spy", excluding="alpha"))
        self.assertFalse(manager._ui_active_elsewhere("spy", excluding="beta"))


class TestSetEnabledBranches(unittest.IsolatedAsyncioTestCase):
    """set_enabled's stopped-account branches: flag + persistence move,
    hooks do not."""

    async def test_toggles_on_a_stopped_account_skip_the_hooks(self) -> None:
        repo = FakeRepo()
        manager, bus, _ = make_manager(repo=repo)
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        inst = manager._accounts["alpha"]["spy"].instance
        events: list[PluginEnabledChanged] = []
        bus.subscribe(PluginEnabledChanged, events.append)
        await manager.deactivate_account("alpha")  # the account is down
        teardown_calls = list(inst.calls)

        await manager.set_enabled("alpha", "spy", False)  # inactive: no on_disable
        await manager.set_enabled("alpha", "spy", True)  # stopped: no activation
        self.assertIs(repo.states[("alpha", "spy")], True)  # the enable PERSISTED
        await manager.set_enabled("alpha", "spy", True)  # already enabled: no-op
        await manager.set_enabled("alpha", "spy", False)  # disabled again, still quiet
        await manager.set_enabled("alpha", "spy", False)  # already disabled: no-op

        self.assertEqual(inst.calls, teardown_calls)  # nothing fired
        spy = manager._accounts["alpha"]["spy"]
        self.assertFalse(spy.enabled)
        self.assertFalse(spy.active)
        self.assertIs(repo.states[("alpha", "spy")], False)  # persisted anyway
        await bus.drain()
        self.assertEqual(
            [(e.plugin, e.enabled) for e in events],
            [("spy", False), ("spy", True), ("spy", True), ("spy", False), ("spy", False)],
        )


class TestLiveSettings(unittest.IsolatedAsyncioTestCase):
    """live_settings: the shared live dict, and None for unknown pairs."""

    async def test_live_settings_identity_and_unknown_pairs(self) -> None:
        manager, _, _ = make_manager()
        await manager.attach_account("alpha", allowed={"spy"})
        spy = manager._accounts["alpha"]["spy"]
        live = manager.live_settings("alpha", "spy")
        assert live is not None
        self.assertIs(live, spy.settings)  # THE dict the contexts share
        self.assertIsNone(manager.live_settings("ghost", "spy"))
        self.assertIsNone(manager.live_settings("alpha", "nope"))

    async def test_bound_profile_settings_without_a_profile_getter(self) -> None:
        profiles = SimpleNamespace()  # a profile repo with no get()
        bindings = FakeBindingRepo({"spy": "default"})
        manager, _, _ = make_manager(repo=FakeRepo(db=FakeDb(profiles, bindings)))
        self.assertEqual(await manager._bound_profile_settings("alpha"), {})


class TestRefreshSettings(unittest.IsolatedAsyncioTestCase):
    """refresh_settings: scoped re-resolution in place; a failing merge
    keeps the previous values."""

    async def _attached(self) -> tuple[PluginManager, FakeProfileRepo]:
        profiles = FakeProfileRepo()
        bindings = FakeBindingRepo({"spy": "pro"})
        manager, _, _ = make_manager(repo=FakeRepo(db=FakeDb(profiles, bindings)))
        await manager.attach_account("alpha", allowed={"spy", "echo"})
        await manager.attach_account("beta", allowed={"spy"})
        return manager, profiles

    async def test_refresh_scopes_to_account_and_plugin(self) -> None:
        manager, profiles = await self._attached()
        alpha_rt = manager._accounts["alpha"]["spy"]
        alpha_echo = manager._accounts["alpha"]["echo"]  # the SECOND plugin on alpha
        beta_rt = manager._accounts["beta"]["spy"]
        self.assertEqual(alpha_rt.settings["greeting"], "hi")  # binding dangled
        spy_live = manager.live_settings("alpha", "spy")
        echo_live = manager.live_settings("alpha", "echo")
        echo_before = dict(echo_live)

        # the profile record appears after attach (a profile edit)
        profiles.records[("spy", "pro")] = SimpleNamespace(settings={"greeting": "profile-hi"})

        self.assertEqual(await manager.refresh_settings("alpha", "spy"), 1)
        self.assertEqual(alpha_rt.settings["greeting"], "profile-hi")
        # the SAME dict object, not just equal content: refresh re-resolves
        # IN PLACE, so every context holding the live view keeps it
        self.assertIs(manager.live_settings("alpha", "spy"), spy_live)
        # the un-targeted runtime on the same account is untouched
        self.assertIs(manager.live_settings("alpha", "echo"), echo_live)
        self.assertEqual(echo_live, echo_before)
        self.assertEqual(beta_rt.settings["greeting"], "hi")  # out of scope

        self.assertEqual(await manager.refresh_settings("beta", None), 1)  # alpha skipped
        self.assertEqual(beta_rt.settings["greeting"], "profile-hi")
        self.assertEqual(await manager.refresh_settings(), 3)  # every live runtime
        self.assertEqual(await manager.refresh_settings("alpha", "nope"), 0)  # no targets

    async def test_refresh_failure_keeps_previous_values(self) -> None:
        manager, profiles = await self._attached()
        await manager.activate_account("alpha", FakeServices("alpha"))
        rt = manager._accounts["alpha"]["spy"]
        live = rt.settings
        before = dict(live)
        # the bound profile turns invalid after activation
        profiles.records[("spy", "pro")] = SimpleNamespace(settings={"count": 99})

        self.assertEqual(await manager.refresh_settings("alpha", "spy"), 0)  # not counted
        self.assertIs(rt.settings, live)  # identity kept: in place or not at all
        self.assertEqual(rt.settings, before)  # the previous values stand
        self.assertIsNone(rt.last_error)  # a display refresh is not a plugin error


class TestClearSetting(unittest.IsolatedAsyncioTestCase):
    """clear_setting: unmask the layers below (profile over global);
    pop the key when the plugin declares no schema."""

    async def test_clear_unmasks_the_bound_profile_layer(self) -> None:
        profiles = FakeProfileRepo()
        profiles.records[("spy", "pro")] = SimpleNamespace(settings={"count": 5})
        bindings = FakeBindingRepo({"spy": "pro"})
        repo = FakeRepo(db=FakeDb(profiles, bindings))
        manager, _, _ = make_manager(repo=repo)
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        rt = manager._accounts["alpha"]["spy"]

        await manager.set_setting("alpha", "spy", "count", 9)  # account override
        self.assertEqual(rt.settings["count"], 9)
        self.assertEqual(repo.settings_rows[("alpha", "spy", "count")], 9)

        effective = await manager.clear_setting("alpha", "spy", "count")
        self.assertEqual(effective, 5)  # the profile layer is unmasked
        self.assertEqual(rt.settings["count"], 5)  # the live view follows
        self.assertEqual(repo.deleted_rows, [("alpha", "spy", "count")])
        self.assertNotIn(("alpha", "spy", "count"), repo.settings_rows)

        with self.assertRaises(SettingsValidationError):
            await manager.clear_setting("alpha", "spy", "unknown_key")

    async def test_clear_without_a_schema_pops_the_key(self) -> None:
        manager, _, _ = make_manager()
        await manager.attach_account("alpha", allowed={"echo"})  # no settings
        rt = manager._accounts["alpha"]["echo"]
        # a key left over from an older plugin version (the schema
        # changed): the clear path pops it from the live view
        rt.settings["leftover"] = 1

        effective = await manager.clear_setting("alpha", "echo", "leftover")

        self.assertIsNone(effective)  # no schema: nothing to re-resolve
        self.assertNotIn("leftover", rt.settings)


class TestUiCtx(unittest.IsolatedAsyncioTestCase):
    """_ui_ctx: the cached dispatch context for UI providers, rebuilt
    when the cache is cleared, None when the account has no services."""

    async def test_ui_ctx_uses_and_rebuilds_the_cached_context(self) -> None:
        manager, _, _ = make_manager()
        await manager.attach_account("alpha", allowed={"spy"})
        made: dict[str, FakeServices] = {}
        await manager.activate_account(
            "alpha", lambda name: made.setdefault(name, FakeServices("alpha", name))
        )
        rt = manager._accounts["alpha"]["spy"]
        cached = rt.ctx
        assert cached is not None
        self.assertIs(manager._ui_ctx("alpha", rt), cached)  # the cache serves
        rt.ctx = None  # the documented invalidation (unwire/reset)
        rebuilt = manager._ui_ctx("alpha", rt)
        self.assertIsNotNone(rebuilt)
        assert rebuilt is not None
        self.assertIs(rebuilt.services, made["spy"])  # from the live factory
        self.assertIs(manager._ui_ctx("alpha", rt), rebuilt)  # re-cached
        self.assertIs(rt.ctx, rebuilt)

    async def test_ui_ctx_is_none_without_services(self) -> None:
        manager, _, _ = make_manager()
        await manager.attach_account("alpha", allowed={"spy"})
        rt = manager._accounts["alpha"]["spy"]
        rt.ctx = None  # never activated: no facade can be resolved
        self.assertIsNone(manager._ui_ctx("alpha", rt))  # skip, never feed None


class TestDispatchInternals(unittest.IsolatedAsyncioTestCase):
    """The dispatch-support internals owned by these surfaces: the
    event-type filter, the stale-snapshot guard, the lazy context
    rebuild and the unwired-facade skip. (Admission and the flood
    bound are the dispatch tier's subject, not covered here.)"""

    async def test_non_message_events_are_not_dispatched(self) -> None:
        manager, _, _ = make_manager()
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        spy = manager._accounts["alpha"]["spy"].instance
        # the bus routes only the four message types here; the filter is
        # the handler's own contract, so it is driven directly
        manager._on_message(PluginEnabledChanged(account="alpha", plugin="spy", enabled=True))
        # the call is synchronous: whatever it admitted exists the
        # moment it returned -- checked immediately, not after a sleep
        self.assertEqual(manager._pending_by_account, {})
        self.assertEqual(manager._dispatch_dropped, {})
        await asyncio.sleep(0)  # a loop turn: a wrongly-admitted task would run now
        self.assertEqual(spy.seen, [])
        self.assertEqual(manager._pending_by_account, {})

    async def test_stale_runtimes_snapshot_is_skipped(self) -> None:
        manager, _, _ = make_manager()
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        spy = manager._accounts["alpha"]["spy"]
        inst = spy.instance
        # enqueue the event synchronously, then swap the account map
        # BEFORE the dispatch task is ever scheduled
        manager._on_message(message("alpha", 1, "x"))
        # the task exists NOW (created synchronously) but has not run yet
        task = next(iter(manager._pending_by_account["alpha"]))
        manager._accounts["alpha"] = {}  # the swap: the snapshot goes stale
        await task  # the task RUNS on the stale snapshot and skips, deterministically
        await asyncio.sleep(0)  # the done-callback reap
        self.assertEqual(inst.seen, [])
        self.assertEqual(spy.error_count, 0)  # skipped, not blamed
        self.assertIsNone(manager._pending_by_account.get("alpha"))
        self.assertNotIn("alpha", manager._dispatch_started)

    async def test_context_is_rebuilt_lazily_after_invalidation(self) -> None:
        manager, bus, _ = make_manager()
        await manager.attach_account("alpha", allowed={"spy"})
        made: dict[str, FakeServices] = {}
        await manager.activate_account(
            "alpha", lambda name: made.setdefault(name, FakeServices("alpha", name))
        )
        spy = manager._accounts["alpha"]["spy"]
        spy.ctx = None  # the documented invalidation
        bus.publish_nowait(message("alpha", 1, "hi"))
        await bus.drain(timeout=2.0)  # delivery is contractual, not a sleep
        self.assertEqual(len(spy.instance.seen), 1)  # delivered anyway
        assert spy.ctx is not None
        self.assertIs(spy.ctx.services, made["spy"])  # rebuilt from the factory

    async def test_dispatch_skips_when_the_facade_is_unwired(self) -> None:
        manager, _, _ = make_manager()
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        spy = manager._accounts["alpha"]["spy"]
        spy.ctx = None
        manager._services["alpha"] = lambda _name: None  # the account is going down
        manager._on_message(message("alpha", 1, "x"))  # synchronous admission
        task = next(iter(manager._pending_by_account["alpha"]))  # the task exists NOW
        await task  # the dispatch RAN -- and skipped, gracefully
        self.assertEqual(spy.instance.seen, [])
        self.assertEqual(spy.error_count, 0)  # skipped, never fed services=None
        self.assertIsNone(spy.last_error)

    async def test_reap_after_detach_clears_all_bookkeeping(self) -> None:
        manager, bus, _ = make_manager()
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        inst = manager._accounts["alpha"]["spy"].instance
        started = asyncio.Event()
        release = asyncio.Event()

        async def handler(ctx: Any, event: Any) -> None:
            started.set()
            await release.wait()  # in flight when the detach lands

        inst.handle_event = handler
        bus.publish_nowait(message("alpha", 1, "x"))
        await started.wait()
        task = next(iter(manager._pending_by_account["alpha"]))

        manager.detach_account("alpha")  # the removal cascade pops the maps
        release.set()  # the handler completes; the reaper runs bare

        await asyncio.sleep(0.05)
        self.assertTrue(task.done())
        self.assertEqual(manager._pending, set())  # reaped from the strong refs
        self.assertNotIn("alpha", manager._pending_by_account)
        self.assertNotIn("alpha", manager._dispatch_started)


class TestInvokeHandler(unittest.IsolatedAsyncioTestCase):
    """invoke_handler: the W4 chain invoker's guards and live context."""

    async def test_invoke_handler_runs_with_the_live_context(self) -> None:
        manager, _, _ = make_manager()
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        rt = manager._accounts["alpha"]["spy"]
        received: list[tuple[Any, Any]] = []

        async def handle(ctx: Any, payload: dict[str, Any]) -> dict[str, Any]:
            received.append((ctx, payload))
            return {"account": ctx.account, "live": ctx.settings is rt.settings}

        rt.instance.handle = handle
        out = await manager.invoke_handler("alpha", "spy", "handle", {"x": 1})
        self.assertEqual(out, {"account": "alpha", "live": True})
        self.assertEqual(len(received), 1)
        ctx, payload = received[0]
        self.assertEqual(payload, {"x": 1})
        self.assertEqual(ctx.plugin, "spy")

    async def test_invoke_handler_guards(self) -> None:
        manager, _, _ = make_manager()
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        await manager.attach_account("beta", allowed={"spy"})  # never activated
        with self.assertRaises(PluginError) as unknown:
            await manager.invoke_handler("alpha", "nope", "handle", {})
        self.assertIn("has no plugin", str(unknown.exception))
        with self.assertRaises(PluginError) as inactive:
            await manager.invoke_handler("beta", "spy", "handle", {})
        self.assertIn("not active", str(inactive.exception))
        with self.assertRaises(PluginError) as missing:
            await manager.invoke_handler("alpha", "spy", "no_such_handler", {})
        self.assertIn("no callable handler", str(missing.exception))


class _NoViewSettings:
    """Settings stand-in with no layers_view (a stripped-down stack)."""

    def resolve(
        self, plugin_name: str, schema: Any, account: str | None = None, *, profile: Any = None
    ) -> dict[str, Any]:
        return {s.name: s.default for s in schema}


class _BrokenViewSettings(_NoViewSettings):
    """Settings stand-in whose layers_view raises."""

    def layers_view(self) -> dict[str, Any]:
        raise RuntimeError("layers view exploded")


class TestExplicitSettingsFallback(unittest.IsolatedAsyncioTestCase):
    """_explicit_keys degrades to None when the settings stack exposes
    no (or a broken) layer view -- the contexts carry explicit=None."""

    async def test_missing_or_broken_layer_views_degrade_to_none(self) -> None:
        for settings in (_NoViewSettings(), _BrokenViewSettings()):
            bus = EventBus()
            manager = PluginManager(bus, logging.getLogger("t"), settings, plugin_dir=str(FIXTURES))
            await manager.attach_account("alpha", allowed={"spy"})
            await manager.activate_account("alpha", FakeServices("alpha"))
            rt = manager._accounts["alpha"]["spy"]
            assert rt.ctx is not None
            self.assertIsNone(rt.ctx.explicit_settings)


class TestManagerSettingsApi(unittest.IsolatedAsyncioTestCase):
    """The _ManagerSettingsApi surface: schema/binding/profiles reads,
    the four-layer effective() merge, and set/clear delegation."""

    def _api(
        self,
        profiles: Any | None = None,
        bindings: FakeBindingRepo | None = None,
        global_layer: Mapping[str, Any] | None = None,
        account: str = "alpha",
    ) -> tuple[PluginManager, _ManagerSettingsApi]:
        if profiles is None:
            profiles = FakeProfileRepo()
        if bindings is None:
            bindings = FakeBindingRepo({})
        repo = FakeRepo(db=FakeDb(profiles, bindings))
        manager, _, _ = make_manager(repo=repo, global_layer=global_layer)
        return manager, _ManagerSettingsApi(manager, account, "spy")

    async def test_schema_matches_the_loader_record(self) -> None:
        _manager, api = self._api()
        self.assertEqual({s.name for s in api.schema()}, {"greeting", "count", "enabled_flag"})

    async def test_binding_reads_the_bound_profile_name(self) -> None:
        bindings = FakeBindingRepo(
            {"spy": "default"},
            per_account={"alpha": {"spy": "pro"}, "beta": {"spy": "other"}},
        )
        manager, api = self._api(bindings=bindings)
        self.assertEqual(await api.binding(), "pro")  # alpha's OWN binding
        beta_api = _ManagerSettingsApi(manager, "beta", "spy")
        self.assertEqual(await beta_api.binding(), "other")  # per-account, not global
        bindings.broken = True  # the reader fails: degrade, never raise
        self.assertIsNone(await api.binding())
        _manager2, api2 = self._api()  # no binding for the plugin
        self.assertIsNone(await api2.binding())
        bare, _, _ = make_manager()  # no repository at all: no reader
        self.assertIsNone(await _ManagerSettingsApi(bare, "alpha", "spy").binding())

    async def test_profiles_lists_the_profile_records(self) -> None:
        profiles = FakeProfileRepo()
        profiles.listed["spy"] = [SimpleNamespace(name="pro", description="the working profile")]
        _manager, api = self._api(profiles=profiles)
        self.assertEqual(
            await api.profiles(), [{"name": "pro", "description": "the working profile"}]
        )
        profiles.fail_list = True  # the lister fails: degrade
        self.assertEqual(await api.profiles(), [])
        _manager2, api2 = self._api(profiles=SimpleNamespace())  # no lister
        self.assertEqual(await api2.profiles(), [])

    async def test_effective_merges_the_four_layers_with_scope(self) -> None:
        profiles = FakeProfileRepo()
        profiles.records[("spy", "pro")] = SimpleNamespace(
            settings={
                "greeting": "profile-hi",
                "count": 5,
                "bogus": 1,  # unknown keys are skipped
                "channels": {"channels": ["7"]},
            }
        )
        # beta has a DIFFERENT binding with its own profile: the effective
        # path does its OWN binding lookup (separate from binding()) and
        # must read the ACCOUNT-SCOPED one
        profiles.records[("spy", "beta-profile")] = SimpleNamespace(
            settings={"greeting": "beta-hi", "count": 1}
        )
        bindings = FakeBindingRepo(
            {"spy": "pro"},
            per_account={"alpha": {"spy": "pro"}, "beta": {"spy": "beta-profile"}},
        )
        manager, api = self._api(
            profiles=profiles,
            bindings=bindings,
            global_layer={"spy": {"greeting": "global-hi", "count": 99, "enabled_flag": False}},
        )
        # the account layer (highest): a validated override
        await manager._settings.set_plugin_setting(
            "alpha", "spy", "count", 9, manager._schema_for("spy")
        )
        _beta_manager, beta_api = self._api(
            profiles=profiles, bindings=bindings, global_layer={"spy": {"enabled_flag": False}},
            account="beta",
        )
        out = await api.effective()

        # enabled_flag carries a GLOBAL-ONLY value: neither the profile
        # nor the account overrides it, so removing the global layer
        # would change the result -- and greeting proves the profile
        # layer beats a global value that WOULD otherwise apply
        self.assertEqual(
            out,
            {
                "greeting": "profile-hi",  # profile beats the global "global-hi"
                "count": 9,  # account beats everything
                "enabled_flag": False,  # the global layer's own, unopposed value
                "channels": {"channels": ["7"]},  # the scope rides along
            },
        )
        # the effective path did its OWN binding lookup and got the
        # account-scoped one: beta reads beta-profile, not alpha's pro
        beta_out = await beta_api.effective()
        self.assertEqual(beta_out["greeting"], "beta-hi")
        self.assertEqual(beta_out["count"], 1)

    async def test_effective_applies_raw_when_validation_fails(self) -> None:
        profiles = FakeProfileRepo()
        # count=99 exceeds the schema max; the scope is malformed
        profiles.records[("spy", "pro")] = SimpleNamespace(
            settings={"count": 99, "channels": "not-a-scope"}
        )
        bindings = FakeBindingRepo({"spy": "pro"})
        _manager, api = self._api(profiles=profiles, bindings=bindings)

        out = await api.effective()

        self.assertEqual(
            out,
            {
                "greeting": "hi",
                "count": 99,  # display fallback: the raw stored value
                "enabled_flag": True,
                "channels": None,  # an invalid scope degrades to None
            },
        )

    async def test_effective_skips_dangling_and_broken_bindings(self) -> None:
        profiles = FakeProfileRepo()  # no records: the binding dangles
        bindings = FakeBindingRepo({"spy": "ghost"})
        _manager, api = self._api(profiles=profiles, bindings=bindings)
        defaults = {"greeting": "hi", "count": 3, "enabled_flag": True, "channels": None}
        self.assertEqual(await api.effective(), defaults)
        bindings.broken = True  # the reader itself fails: same degradation
        self.assertEqual(await api.effective(), defaults)
        bindings.broken = False
        profiles.fail_get.add("spy")  # the profile getter fails: skip the layer
        self.assertEqual(await api.effective(), defaults)

    async def test_effective_without_profile_storage_degrades(self) -> None:
        profiles = SimpleNamespace()  # a profile repo with no get()
        bindings = FakeBindingRepo({"spy": "pro"})
        _manager, api = self._api(profiles=profiles, bindings=bindings)
        self.assertEqual(
            await api.effective(),
            {"greeting": "hi", "count": 3, "enabled_flag": True, "channels": None},
        )

    async def test_effective_degrades_when_layer_views_break(self) -> None:
        bus = EventBus()
        manager = PluginManager(
            bus, logging.getLogger("t"), _BrokenViewSettings(), plugin_dir=str(FIXTURES)
        )
        api = _ManagerSettingsApi(manager, "alpha", "spy")
        out = await api.effective()
        self.assertEqual(
            out, {"greeting": "hi", "count": 3, "enabled_flag": True, "channels": None}
        )

    async def test_set_and_clear_delegate_to_the_manager(self) -> None:
        manager, api = self._api()
        await manager.attach_account("alpha", allowed={"spy"})
        await manager.activate_account("alpha", FakeServices("alpha"))
        repo = manager._repo
        rt = manager._accounts["alpha"]["spy"]
        assert isinstance(repo, FakeRepo)

        self.assertEqual(await api.set("count", 4), 4)
        self.assertEqual(rt.settings["count"], 4)  # live view refreshed
        self.assertEqual(repo.settings_rows[("alpha", "spy", "count")], 4)

        self.assertEqual(await api.clear("count"), 3)  # default unmasked
        self.assertEqual(rt.settings["count"], 3)
        self.assertEqual(repo.deleted_rows, [("alpha", "spy", "count")])


if __name__ == "__main__":
    unittest.main()
