"""The --aiomonitor flag's contract: opt-in, localhost-bound, cleanly
torn down, inert when off, capability-gated (SO_REUSEPORT), bounded
at attach (a wedged UI thread cannot hang the app), and never
boot-blocking when missing."""

from __future__ import annotations

import asyncio
import contextlib
import io
import sys
import threading
import time
import types
import unittest
from typing import Any
from unittest import mock

from libzentsuite.interfaces.cli.monitor import attach_aiomonitor, detach_aiomonitor

#: the module under test, for patching the capability probe
_MONITOR = "libzentsuite.interfaces.cli.monitor"


class _FakeMonitor:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _install_fake_aiomonitor() -> tuple[types.ModuleType, list[dict[str, Any]]]:
    """A stub aiomonitor module recording start_monitor calls."""
    calls: list[dict[str, Any]] = []
    module = types.ModuleType("aiomonitor")

    def start_monitor(loop: Any, *, host: str = "127.0.0.1", **kwargs: Any) -> _FakeMonitor:
        calls.append({"loop": loop, "host": host, "kwargs": kwargs})
        return _FakeMonitor()

    module.start_monitor = start_monitor  # type: ignore[attr-defined]
    sys.modules["aiomonitor"] = module
    return module, calls


class AttachAiomonitorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = sys.modules.get("aiomonitor")
        self.module, self.calls = _install_fake_aiomonitor()

    def tearDown(self) -> None:
        if self._saved is None:
            sys.modules.pop("aiomonitor", None)
        else:
            sys.modules["aiomonitor"] = self._saved

    def test_off_by_default_attaches_nothing(self) -> None:
        async def scenario() -> None:
            self.assertIsNone(await attach_aiomonitor(False))
            self.assertEqual(self.calls, [])

        asyncio.run(scenario())

    def test_the_flag_binds_localhost_on_the_running_loop(self) -> None:
        async def scenario() -> tuple[Any, Any]:
            loop = asyncio.get_running_loop()
            return await attach_aiomonitor(True), loop

        with mock.patch(f"{_MONITOR}.reuse_port_supported", return_value=True):
            monitor, loop = asyncio.run(scenario())
        self.assertIsInstance(monitor, _FakeMonitor)
        self.assertEqual(self.calls, [{"loop": loop, "host": "127.0.0.1", "kwargs": {}}])
        detach_aiomonitor(monitor)
        self.assertTrue(monitor.closed)

    def test_without_reuse_port_the_flag_is_a_clean_no_op(self) -> None:
        # aiomonitor 0.7 deadlocks at attach where SO_REUSEPORT is
        # unavailable: the probe turns that into a reported no-op
        stderr = io.StringIO()

        async def scenario() -> Any:
            with contextlib.redirect_stderr(stderr):
                return await attach_aiomonitor(True)

        with mock.patch(f"{_MONITOR}.reuse_port_supported", return_value=False):
            self.assertIsNone(asyncio.run(scenario()))
        self.assertIn("SO_REUSEPORT", stderr.getvalue())
        self.assertEqual(self.calls, [])

    def test_a_wedged_attach_is_bounded_not_hanging(self) -> None:
        # the web-UI thread can die before signaling readiness (a port
        # another process owns) — start_monitor then blocks forever; the
        # bounded wait must turn that into a reported no-op.
        #
        # determinism (review rounds): the 50ms attach budget INCLUDES
        # the executor dispatch, so the worker's ENTRY may trail the
        # attach's return on a slow runner - asserting entry AT return
        # was a CI timing dependency. The worker stays blocked until the
        # scenario's finally releases it (AFTER attach returned), and
        # the entry is awaited afterwards, bounded, on a loop-threadsafe
        # event: the wedge's reality is the parked shutdown itself,
        # never the sampling instant.
        release = threading.Event()
        stderr = io.StringIO()

        async def scenario() -> Any:
            loop = asyncio.get_running_loop()
            entered = asyncio.Event()

            def start_monitor(loop_: Any, *, host: str = "127.0.0.1", **kwargs: Any) -> Any:
                loop.call_soon_threadsafe(entered.set)  # the worker is IN
                release.wait(timeout=10)  # a wedged attach
                return _FakeMonitor()

            self.module.start_monitor = start_monitor  # type: ignore[attr-defined]
            started = time.monotonic()
            try:
                with contextlib.redirect_stderr(stderr):
                    result = await attach_aiomonitor(True, timeout_s=0.05)
            finally:
                # release BEFORE asyncio.run() joins the executor: the
                # worker parks on release for up to 10s and the join
                # used to eat that whole window
                release.set()
            # the worker entered the wedge (a bounded await - the
            # dispatch may trail the attach's return; the release above
            # already freed it, entry is the latch that proves it ran)
            entered_ok = await asyncio.wait_for(entered.wait(), timeout=2.0)
            return result, time.monotonic() - started, entered_ok

        with mock.patch(f"{_MONITOR}.reuse_port_supported", return_value=True):
            result, elapsed, entered_ok = asyncio.run(scenario())
        self.assertIsNone(result)
        self.assertTrue(entered_ok)  # start_monitor ran and hit the wedge
        self.assertIn("could not start", stderr.getvalue())
        # the bound is real: an attach timeout substantially longer than
        # the requested 0.05s is a hang, not a bounded no-op
        self.assertLess(elapsed, 1.0)

    def test_detach_is_inert_for_none(self) -> None:
        detach_aiomonitor(None)  # the flag-off path: no raise, no effect

    def test_missing_package_reports_and_continues(self) -> None:
        # a None entry makes `import aiomonitor` raise ImportError
        sys.modules["aiomonitor"] = None
        stderr = io.StringIO()

        async def scenario() -> Any:
            with contextlib.redirect_stderr(stderr):
                return await attach_aiomonitor(True)

        with mock.patch(f"{_MONITOR}.reuse_port_supported", return_value=True):
            self.assertIsNone(asyncio.run(scenario()))
        self.assertIn("aiomonitor", stderr.getvalue())
        self.assertEqual(self.calls, [])

    def test_a_failed_bind_never_blocks_the_app(self) -> None:
        def start_monitor(loop: Any, *, host: str = "127.0.0.1", **kwargs: Any) -> Any:
            raise OSError("port in use")

        self.module.start_monitor = start_monitor  # type: ignore[attr-defined]
        stderr = io.StringIO()

        async def scenario() -> Any:
            with contextlib.redirect_stderr(stderr):
                return await attach_aiomonitor(True)

        with mock.patch(f"{_MONITOR}.reuse_port_supported", return_value=True):
            self.assertIsNone(asyncio.run(scenario()))
        self.assertIn("could not start", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
