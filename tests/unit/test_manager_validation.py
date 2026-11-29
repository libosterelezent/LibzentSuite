"""Tier-1 manager contracts: validation errors, duck-typing fallbacks,
cog-host guards — the plain-fixture paths with no timing and no clock
seam (the quirks map's cheapest ~80 statements)."""

from __future__ import annotations

import logging
import unittest
from pathlib import Path
from typing import Any

from libzentsuite.core.errors import PluginError
from libzentsuite.core.event_bus import EventBus
from libzentsuite.core.plugin_manager import PluginManager
from libzentsuite.core.settings_manager import SettingsManager

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "plugins"


class FakeRepo:
    """Dict-backed stand-in for database PluginRepository."""

    def __init__(self) -> None:
        self.states: dict[tuple[str, str], bool] = {}
        self.metadata: dict[str, dict[str, Any]] = {}
        self.upsert_failures: set[str] = set()

    async def state(self, account: str, plugin: str) -> bool | None:
        return self.states.get((account, plugin))

    async def set_state(self, account: str, plugin: str, enabled: bool) -> None:
        self.states[(account, plugin)] = bool(enabled)

    async def upsert_metadata(
        self, name: str, version: str, description: str, settings_manifest: Any
    ) -> None:
        if name in self.upsert_failures:
            raise RuntimeError(f"persist failed for {name}")
        self.metadata[name] = {
            "name": name,
            "version": version,
            "description": description,
            "settings": settings_manifest,
        }


class FakeServices:
    """Minimal PluginServices stand-in."""

    def __init__(self, account: str = "alpha", plugin: str = "spy") -> None:
        self.account = account
        self.plugin = plugin

    async def send_message(self, channel_id: int, content: str, *, priority: int = 1) -> None:
        return None

    async def send_dm(self, user_id: int, content: str, *, priority: int = 1) -> None:
        return None

    def publish(self, event: Any) -> None:
        pass

    def validate_channel(self, channel_id: Any) -> None:
        pass

    def describe_channel(self, channel_id: Any) -> str:
        return f"channel-{channel_id}"

    @property
    def settings(self) -> dict[str, Any]:
        return {}


def make_manager(
    repo: FakeRepo | None = None,
) -> tuple[PluginManager, EventBus]:
    bus = EventBus()
    settings = SettingsManager(bus, logging.getLogger("t"))
    manager = PluginManager(
        bus,
        logging.getLogger("t"),
        settings,
        plugin_repo=repo,
        plugin_dir=str(FIXTURES),
    )
    return manager, bus


class ActiveInstanceForTests(unittest.IsolatedAsyncioTestCase):
    """The dashboard's validation path: four distinct errors, the happy
    path, and the account=None first-active scan."""

    async def asyncSetUp(self) -> None:
        self.manager, _ = make_manager()
        await self.manager.attach_account("alpha")
        await self.manager.activate_account("alpha", FakeServices("alpha"))

    async def test_unknown_account_raises(self) -> None:
        with self.assertRaises(PluginError) as ctx:
            self.manager.active_instance_for("spy", "no-such-account")
        self.assertIn("unknown account", str(ctx.exception))

    async def test_unassigned_plugin_raises(self) -> None:
        # attach with an allowlist that excludes spy's sibling
        await self.manager.attach_account("beta", allowed=set())
        with self.assertRaises(PluginError) as ctx:
            self.manager.active_instance_for("echo", "beta")
        self.assertIn("not assigned", str(ctx.exception))

    async def test_disabled_plugin_raises(self) -> None:
        await self.manager.set_enabled("alpha", "spy", False)
        with self.assertRaises(PluginError) as ctx:
            self.manager.active_instance_for("spy", "alpha")
        self.assertIn("disabled", str(ctx.exception))

    async def test_not_active_raises(self) -> None:
        # attach a second account but do not activate it
        await self.manager.attach_account("beta")
        with self.assertRaises(PluginError) as ctx:
            self.manager.active_instance_for("spy", "beta")
        self.assertIn("no active", str(ctx.exception))

    async def test_active_returns_the_instance(self) -> None:
        instance = self.manager.active_instance_for("spy", "alpha")
        self.assertIsNotNone(instance)

    async def test_account_none_scans_first_active(self) -> None:
        instance = self.manager.active_instance_for("spy")
        self.assertIsNotNone(instance)

    async def test_account_none_returns_none_when_nothing_active(self) -> None:
        manager, _ = make_manager()
        await manager.attach_account("alpha")  # attached, never activated
        self.assertIsNone(manager.active_instance_for("spy"))


class PersistMetadataFallbackTests(unittest.IsolatedAsyncioTestCase):
    """The duck-typing armor: a failing per-plugin write must not break
    the count for the others."""

    async def test_failing_write_swallows_and_counts_the_rest(self) -> None:
        repo = FakeRepo()
        repo.upsert_failures.add("spy")  # one plugin's persist breaks
        manager, _ = make_manager(repo=repo)
        count = await manager.persist_metadata(repo)
        # spy failed; every other discovered plugin persisted
        self.assertNotIn("spy", repo.metadata)
        self.assertGreater(count, 0)
        self.assertEqual(count, len(repo.metadata))


class CogHostGuardTests(unittest.IsolatedAsyncioTestCase):
    """The None/False guards: no host wired, no COG declared."""

    async def test_host_cog_without_host_returns_none(self) -> None:
        manager, _ = make_manager()
        await manager.attach_account("alpha")
        self.assertIsNone(manager.cog_host)
        result = await manager.host_cog("alpha", "spy", bot=object())
        self.assertIsNone(result)

    async def test_host_cog_without_bot_returns_none(self) -> None:
        manager, _ = make_manager()
        await manager.attach_account("alpha")
        result = await manager.host_cog("alpha", "spy", bot=None)
        self.assertIsNone(result)

    async def test_unhost_cog_without_host_returns_false(self) -> None:
        manager, _ = make_manager()
        await manager.attach_account("alpha")
        self.assertFalse(await manager.unhost_cog("alpha", "spy"))


if __name__ == "__main__":
    unittest.main()
