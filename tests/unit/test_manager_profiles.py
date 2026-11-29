"""Profile-binding fallback contracts: the duck-typed paths through
_ManagerSettingsApi._repos — the broken reader, the raising getter, the
dangling binding, and the channels-strip on a healthy read."""

from __future__ import annotations

import logging
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from libzentsuite.core.event_bus import EventBus
from libzentsuite.core.plugin_manager import PluginManager
from libzentsuite.core.settings_manager import SettingsManager
from libzentsuite.core import plugin_scopes

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "plugins"

RESERVED = plugin_scopes.CHANNELS_KEY


class FakeProfileRepo:
    """plugin_profiles stand-in: a get() over stored records."""

    def __init__(self) -> None:
        self.records: dict[tuple[str, str], Any] = {}
        self.fail_for: set[str] = set()

    async def get(self, plugin: str, profile: str) -> Any:
        if plugin in self.fail_for:
            raise RuntimeError(f"profile read failed for {plugin}")
        return self.records.get((plugin, profile))


class FakeBindingRepo:
    """account_plugins stand-in: a bindings() reader."""

    def __init__(self, bindings: dict[str, str | None]) -> None:
        self._bindings = bindings
        self.broken = False

    async def bindings(self, account: str) -> dict[str, str | None]:
        if self.broken:
            raise RuntimeError("binding read failed")
        return dict(self._bindings)


class FakeDb:
    """The _db back-reference the manager reaches through."""

    def __init__(self, profiles: Any, bindings: Any) -> None:
        self.plugin_profiles = profiles
        self.account_plugins = bindings


def make_manager(db: Any) -> PluginManager:
    bus = EventBus()
    settings = SettingsManager(bus, logging.getLogger("t"))
    repo = SimpleNamespace(_db=db)
    return PluginManager(
        bus,
        logging.getLogger("t"),
        settings,
        plugin_repo=repo,
        plugin_dir=str(FIXTURES),
    )


class BoundProfileSettingsTests(unittest.IsolatedAsyncioTestCase):
    """_bound_profile_settings: the four duck-typing fallbacks + the
    healthy read with the reserved channels key stripped."""

    async def test_broken_bindings_reader_returns_empty(self) -> None:
        profiles = FakeProfileRepo()
        bindings = FakeBindingRepo({"spy": "default"})
        bindings.broken = True
        manager = make_manager(FakeDb(profiles, bindings))
        result = await manager._bound_profile_settings("alpha")
        self.assertEqual(result, {})

    async def test_dangling_binding_skips_the_plugin(self) -> None:
        profiles = FakeProfileRepo()  # no record for (spy, default)
        bindings = FakeBindingRepo({"spy": "default"})
        manager = make_manager(FakeDb(profiles, bindings))
        result = await manager._bound_profile_settings("alpha")
        self.assertEqual(result, {})

    async def test_raising_getter_skips_the_plugin(self) -> None:
        profiles = FakeProfileRepo()
        profiles.fail_for.add("spy")
        bindings = FakeBindingRepo({"spy": "default"})
        manager = make_manager(FakeDb(profiles, bindings))
        result = await manager._bound_profile_settings("alpha")
        self.assertEqual(result, {})

    async def test_none_profile_name_skips(self) -> None:
        profiles = FakeProfileRepo()
        bindings = FakeBindingRepo({"spy": None})
        manager = make_manager(FakeDb(profiles, bindings))
        result = await manager._bound_profile_settings("alpha")
        self.assertEqual(result, {})

    async def test_healthy_read_strips_the_reserved_key(self) -> None:
        profiles = FakeProfileRepo()
        profiles.records[("spy", "default")] = SimpleNamespace(
            settings={"greeting": "hello", RESERVED: {"dm": [123]}}
        )
        bindings = FakeBindingRepo({"spy": "default"})
        manager = make_manager(FakeDb(profiles, bindings))
        result = await manager._bound_profile_settings("alpha")
        self.assertEqual(result, {"spy": {"greeting": "hello"}})
        self.assertNotIn(RESERVED, result["spy"])

    async def test_empty_settings_layer_is_omitted(self) -> None:
        profiles = FakeProfileRepo()
        profiles.records[("spy", "default")] = SimpleNamespace(settings={})
        bindings = FakeBindingRepo({"spy": "default"})
        manager = make_manager(FakeDb(profiles, bindings))
        result = await manager._bound_profile_settings("alpha")
        self.assertEqual(result, {})

    async def test_no_db_degrades_to_empty(self) -> None:
        bus = EventBus()
        settings = SettingsManager(bus, logging.getLogger("t"))
        manager = PluginManager(
            bus,
            logging.getLogger("t"),
            settings,
            plugin_repo=None,
            plugin_dir=str(FIXTURES),
        )
        result = await manager._bound_profile_settings("alpha")
        self.assertEqual(result, {})


if __name__ == "__main__":
    unittest.main()
