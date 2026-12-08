"""The OTel bridge's contract: the two gates, the allow-list red line,
and the wiring (bus subscription in, gauge + records out).

The SDK pieces are STUBBED here — the CI environment syncs without
extras, so these tests stay extra-neutral; the real-SDK path is
smoke-verified on machines that carry the [otel] extra.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import threading
import types
import unittest
from types import SimpleNamespace as NS
from typing import Any
from unittest import mock

from libzentsuite.core.event_bus import ComponentHealthChanged, EventBus
from libzentsuite.core.overseer.otel import (
    ALLOWED_ATTRIBUTES,
    build_bridge,
    export_mode,
    record_attributes,
)


def _event(**fields: Any) -> ComponentHealthChanged:
    """A health transition, with account-shaped bait on the side."""
    return ComponentHealthChanged(
        component_id=fields.get("component_id", "database"),
        from_state=fields.get("from_state", "healthy"),
        to_state=fields.get("to_state", "failed"),
        reason=fields.get("reason", "account alpha exploded"),
        correlation_id=fields.get("correlation_id", "corr-1"),
    )


class ExportModeTests(unittest.TestCase):
    def test_off_by_default(self) -> None:
        self.assertEqual(export_mode({}), "off")

    def test_unknown_mode_falls_back_to_off(self) -> None:
        self.assertEqual(export_mode({"LZ_OTEL_EXPORT": "otel"}), "off")
        self.assertEqual(export_mode({"LZ_OTEL_EXPORT": "nonsense"}), "off")

    def test_known_modes_pass_case_insensitively(self) -> None:
        self.assertEqual(export_mode({"LZ_OTEL_EXPORT": "Console"}), "console")
        self.assertEqual(export_mode({"LZ_OTEL_EXPORT": "otlp"}), "otlp")


class RecordAttributesTests(unittest.TestCase):
    """THE RED LINE: only the allow-list rides, whatever the event carries."""

    def test_exactly_the_allow_listed_keys(self) -> None:
        attributes = record_attributes(_event())
        self.assertEqual(
            set(attributes), {"component_id", "from_state", "to_state", "correlation_id"}
        )
        self.assertEqual(attributes["component_id"], "database")
        self.assertEqual(attributes["to_state"], "failed")

    def test_account_shaped_content_never_rides(self) -> None:
        event = _event()
        # bait: fields an attacker-influenced event might carry
        event.__dict__["account"] = "alpha"
        event.__dict__["content"] = "hello world"
        attributes = record_attributes(event)
        blob = json.dumps(attributes)
        self.assertNotIn("alpha", blob)
        self.assertNotIn("hello", blob)
        self.assertNotIn("exploded", blob)  # the reason prose is dropped
        self.assertTrue(set(attributes) <= ALLOWED_ATTRIBUTES)

    def test_empty_correlation_id_omitted(self) -> None:
        attributes = record_attributes(_event(correlation_id=""))
        self.assertNotIn("correlation_id", attributes)
        self.assertEqual(set(attributes), {"component_id", "from_state", "to_state"})


class _FakeLogger:
    def __init__(self, sink: list[dict[str, Any]]) -> None:
        self._sink = sink

    def emit(self, **kwargs: Any) -> None:
        self._sink.append(kwargs)


class _FakeLoggerProvider:
    def __init__(self, **kwargs: Any) -> None:
        self.shutdown_called = False
        self.processor: Any = None

    def add_log_record_processor(self, processor: Any) -> None:
        self.processor = processor

    def shutdown(self) -> None:
        self.shutdown_called = True


class _FakeMeterProvider:
    def __init__(self, **kwargs: Any) -> None:
        self.shutdown_called = False
        self.gauges: list[dict[str, Any]] = []

    def get_meter(self, name: str) -> _FakeMeter:
        return _FakeMeter(self)

    def shutdown(self) -> None:
        self.shutdown_called = True


class _FakeMeter:
    def __init__(self, provider: _FakeMeterProvider) -> None:
        self._provider = provider

    def create_observable_gauge(self, name: str, callbacks: Any = None, **kwargs: Any) -> None:
        self._provider.gauges.append({"name": name, "callbacks": callbacks})


class _FakeSeverityNumber(enum.IntEnum):
    """The SDK's numeric log severities the bridge maps to."""

    INFO = 9
    WARN = 13
    ERROR = 17
    FATAL = 21


class _FakeObservation:
    def __init__(self, value: float, attributes: Any = None) -> None:
        self.value = value
        self.attributes = attributes


def _install_otel_stubs() -> dict[str, Any]:
    """A stub opentelemetry tree (the console-mode pieces the bridge imports)."""
    emitted: list[dict[str, Any]] = []
    logger_provider = _FakeLoggerProvider()
    meter_provider = _FakeMeterProvider()

    def _module(name: str, **attrs: Any) -> types.ModuleType:
        module = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(module, key, value)
        module.__spec__ = importlib.machinery.ModuleSpec(name, None)
        sys.modules[name] = module
        return module

    logger_provider.get_logger = lambda name: _FakeLogger(emitted)
    _module("opentelemetry._logs", SeverityNumber=_FakeSeverityNumber)
    _module("opentelemetry.sdk.logs", LoggerProvider=lambda **kw: logger_provider)
    _module(
        "opentelemetry.sdk.logs.export",
        SimpleLogRecordProcessor=lambda exporter: ("processor", exporter),
        BatchLogRecordProcessor=lambda exporter: ("processor", exporter),
        ConsoleLogRecordExporter=lambda **kw: ("log exporter",),
    )
    _module(
        "opentelemetry.logs",
        set_logger_provider=lambda provider: None,
        get_logger=lambda name: _FakeLogger(emitted),
    )
    _module("opentelemetry.sdk.metrics", MeterProvider=lambda **kw: meter_provider)
    _module(
        "opentelemetry.sdk.metrics.export",
        PeriodicExportingMetricReader=lambda exporter: ("reader", exporter),
        ConsoleMetricExporter=lambda **kw: ("metric exporter",),
    )
    _module("opentelemetry.metrics", Observation=_FakeObservation)
    return {
        "emitted": emitted,
        "logger_provider": logger_provider,
        "meter_provider": meter_provider,
    }


_OTEL_STUB_NAMES = (
    "opentelemetry._logs",
    "opentelemetry.sdk.logs",
    "opentelemetry.sdk.logs.export",
    "opentelemetry.logs",
    "opentelemetry.sdk.metrics",
    "opentelemetry.sdk.metrics.export",
    "opentelemetry.metrics",
)


class BuildBridgeTests(unittest.TestCase):
    def test_off_builds_nothing(self) -> None:
        fake = NS(registry=NS(statuses=lambda: ()))
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(build_bridge(fake, EventBus()))  # type: ignore[arg-type]

    def test_missing_extra_degrades_to_a_reported_no_op(self) -> None:
        try:
            installed = importlib.util.find_spec("opentelemetry.sdk.logs") is not None
        except ModuleNotFoundError:  # an absent parent raises before returning None
            installed = False
        if installed:
            self.skipTest("the [otel] extra is installed on this machine")
        fake = NS(registry=NS(statuses=lambda: ()))
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"LZ_OTEL_EXPORT": "console"}),
            contextlib.redirect_stderr(stderr),
        ):
            self.assertIsNone(build_bridge(fake, EventBus()))  # type: ignore[arg-type]
        self.assertIn("[otel]", stderr.getvalue())


class BridgeWiringTests(unittest.IsolatedAsyncioTestCase):
    """Subscription in, gauge + allow-listed records out, clean teardown."""

    def setUp(self) -> None:
        self._saved = {name: sys.modules.get(name) for name in _OTEL_STUB_NAMES}
        self.stubs = _install_otel_stubs()
        self.bus = EventBus()
        statuses = (
            NS(component_id="database", kind="store", health="healthy"),
            NS(component_id="bus", kind="plane", health="degraded"),
        )
        self.overseer = NS(registry=NS(statuses=lambda: statuses))

    def tearDown(self) -> None:
        for name, module in self._saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    async def test_the_pipeline_emits_allow_listed_records(self) -> None:
        with mock.patch.dict(os.environ, {"LZ_OTEL_EXPORT": "console"}):
            bridge = build_bridge(self.overseer, self.bus)  # type: ignore[arg-type]
        self.assertIsNotNone(bridge)
        assert bridge is not None
        await bridge.start()
        await self.bus.publish(_event())
        emitted = self.stubs["emitted"]
        self.assertEqual(len(emitted), 1)
        record = emitted[0]
        self.assertEqual(
            set(record["attributes"]),
            {"component_id", "from_state", "to_state", "correlation_id"},
        )
        self.assertNotIn("account alpha", json.dumps(record))
        self.assertEqual(record["severity_text"], "FATAL")
        self.assertEqual(record["severity_number"], _FakeSeverityNumber.FATAL)
        await bridge.aclose()
        self.assertTrue(self.stubs["logger_provider"].shutdown_called)
        self.assertTrue(self.stubs["meter_provider"].shutdown_called)

    async def test_aclose_survives_a_mid_close_cancellation(self) -> None:
        """A cancellation arriving during one provider's close must not
        skip the rest (review round: the metric reader used to stay
        active - the framework absorbs the cancellation and its
        idempotence guard prevented any retry). The entry signal is a
        LOOP-THREADSAFE asyncio.Event awaited with a bounded wait_for -
        no polling, no wall-clock sleeps - the release rides a finally
        (a failed entry check must not strand the parked worker for its
        full fallback), and completion is asserted separately from the
        call: aclose returning means CLOSED, not still-flushing."""
        import threading

        from libzentsuite.core.overseer.otel import OverseerOtelBridge

        loop = asyncio.get_running_loop()

        class _ParkedProvider:
            """Shutdown signals entry (threadsafe asyncio.Event), parks
            on release, records done."""

            def __init__(self) -> None:
                self.entered = asyncio.Event()
                self.release = threading.Event()
                self.shutdown_called = False
                self.shutdown_done = False

            def shutdown(self) -> None:
                self.shutdown_called = True
                loop.call_soon_threadsafe(self.entered.set)
                self.release.wait(timeout=10)
                self.shutdown_done = True

        class _InstantProvider:
            def __init__(self) -> None:
                self.shutdown_called = False
                self.shutdown_done = False

            def shutdown(self) -> None:
                self.shutdown_called = True
                self.shutdown_done = True

        logger_provider = _ParkedProvider()
        meter_provider = _InstantProvider()
        bridge = OverseerOtelBridge(
            NS(registry=NS(statuses=lambda: ())), EventBus(), mode="console"
        )
        bridge._logger_provider = logger_provider
        bridge._meter_provider = meter_provider

        task = asyncio.ensure_future(bridge.aclose())
        try:
            # the logger close IS in flight - pinned by its entry event,
            # awaited (never polled)
            await asyncio.wait_for(logger_provider.entered.wait(), timeout=2.0)
            task.cancel()
            await asyncio.sleep(0)  # aclose absorbs + parks on the close task
            logger_provider.release.set()  # the parked close may complete
            with self.assertRaises(asyncio.CancelledError):
                await task
            # BOTH providers closed - and the logger's close COMPLETED
            # before aclose advanced (the retained-task ordering)
            self.assertTrue(logger_provider.shutdown_called)
            self.assertTrue(logger_provider.shutdown_done)
            self.assertTrue(meter_provider.shutdown_called)
            self.assertTrue(meter_provider.shutdown_done)
            self.assertIsNone(bridge._logger_provider)
            self.assertIsNone(bridge._meter_provider)
        finally:
            # every failure path frees the parked worker
            logger_provider.release.set()

    async def test_aclose_survives_REPEATED_mid_close_cancellations(self) -> None:
        """Two cancellations landing while the logger close parks: both
        are absorbed (each cancels only the await - the close task stays
        shielded), the close still runs to completion before the meter
        provider closes, and exactly one cancellation surfaces at the
        end (review round 4: the single-cancellation test was the only
        coverage)."""
        import threading

        from libzentsuite.core.overseer.otel import OverseerOtelBridge

        loop = asyncio.get_running_loop()

        class _ParkedProvider:
            def __init__(self) -> None:
                self.entered = asyncio.Event()
                self.release = threading.Event()
                self.shutdown_called = False
                self.shutdown_done = False

            def shutdown(self) -> None:
                self.shutdown_called = True
                loop.call_soon_threadsafe(self.entered.set)
                self.release.wait(timeout=10)
                self.shutdown_done = True

        class _InstantProvider:
            def __init__(self) -> None:
                self.shutdown_called = False
                self.shutdown_done = False

            def shutdown(self) -> None:
                self.shutdown_called = True
                self.shutdown_done = True

        meter_entered = asyncio.Event()

        class _MeterStartRecorder(_InstantProvider):
            """Records when the meter close STARTS (the ordering probe:
            the logger must FINISH before this fires)."""

            def shutdown(self) -> None:
                loop.call_soon_threadsafe(meter_entered.set)
                super().shutdown()

        logger_provider = _ParkedProvider()
        meter_provider = _MeterStartRecorder()
        bridge = OverseerOtelBridge(
            NS(registry=NS(statuses=lambda: ())), EventBus(), mode="console"
        )
        bridge._logger_provider = logger_provider
        bridge._meter_provider = meter_provider

        task = asyncio.ensure_future(bridge.aclose())
        try:
            await asyncio.wait_for(logger_provider.entered.wait(), timeout=2.0)
            task.cancel()
            await asyncio.sleep(0)  # absorbed; parked on the close task
            task.cancel()  # the SECOND cancellation, still mid-close
            await asyncio.sleep(0)
            # THE ORDERING (review round 7): the logger's close is still
            # parked - the meter's close must NOT have started; a
            # wait_shielded that returned early on the second
            # cancellation would have launched it
            self.assertFalse(meter_entered.is_set())
            self.assertFalse(logger_provider.shutdown_done)
            logger_provider.release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(logger_provider.shutdown_done)
            # and only NOW the meter's close ran - the logger finished
            # strictly first
            self.assertTrue(meter_entered.is_set())
            self.assertTrue(meter_provider.shutdown_called)
            self.assertTrue(meter_provider.shutdown_done)
            self.assertIsNone(bridge._logger_provider)
            self.assertIsNone(bridge._meter_provider)
        finally:
            logger_provider.release.set()

    async def test_the_rollback_closes_created_resources_under_repeated_cancellation(self) -> None:
        """The startup failure path (review round 4's missing coverage):
        LoggerProvider construction raises AFTER the exporter and reader
        were created - the rollback closes them; TWO cancellations
        landing mid-close are absorbed; the ORIGINAL initialization
        error is the one that propagates."""
        import types as types_mod

        from libzentsuite.core.overseer.otel import OverseerOtelBridge

        loop = asyncio.get_running_loop()

        class _ParkedCloser:
            def __init__(self) -> None:
                self.entered = asyncio.Event()
                self.release = threading.Event()
                self.shutdown_called = False
                self.shutdown_done = False

            def shutdown(self) -> None:
                self.shutdown_called = True
                loop.call_soon_threadsafe(self.entered.set)
                self.release.wait(timeout=10)
                self.shutdown_done = True

        reader_closed: list[str] = []

        class _ClosableReader:
            """A reader with a real shutdown (review round 7: the old
            fake was a bare tuple - never closed, never provable)."""

            def shutdown(self) -> None:
                reader_closed.append("metric_reader")

        exporter = _ParkedCloser()

        def _module(name: str, **attrs: object) -> types_mod.ModuleType:
            module = types_mod.ModuleType(name)
            for key, value in attrs.items():
                setattr(module, key, value)
            module.__spec__ = importlib.machinery.ModuleSpec(name, None)
            sys.modules[name] = module
            return module

        def _raising_provider(**kwargs: object) -> object:
            raise RuntimeError("provider construction failed")

        saved = {
            name: sys.modules.get(name)
            for name in (
                "opentelemetry.sdk.logs",
                "opentelemetry.sdk.logs.export",
                "opentelemetry.sdk.metrics",
                "opentelemetry.sdk.metrics.export",
            )
        }
        try:
            _module(
                "opentelemetry.sdk.logs",
                LoggerProvider=_raising_provider,
            )
            _module(
                "opentelemetry.sdk.logs.export",
                SimpleLogRecordProcessor=lambda exporter_: ("processor", exporter_),
                BatchLogRecordProcessor=lambda exporter_: ("processor", exporter_),
                ConsoleLogRecordExporter=lambda **kw: exporter,
            )
            _module("opentelemetry.sdk.metrics", MeterProvider=lambda **kw: object())
            _module(
                "opentelemetry.sdk.metrics.export",
                PeriodicExportingMetricReader=lambda exporter_: _ClosableReader(),
                ConsoleMetricExporter=lambda **kw: ("metric exporter",),
            )
            bridge = OverseerOtelBridge(
                NS(registry=NS(statuses=lambda: ())), EventBus(), mode="console"
            )
            task = asyncio.ensure_future(bridge.start())
            try:
                # the rollback reached the exporter's close: it parked
                await asyncio.wait_for(exporter.entered.wait(), timeout=2.0)
                task.cancel()
                await asyncio.sleep(0)  # absorbed, parked on the close
                task.cancel()  # the SECOND cancellation, still mid-close
                await asyncio.sleep(0)
                # the rollback is STILL WAITING for the exporter (review
                # round 7): a second cancellation that let start() give
                # up would finish the task here - and the assertions
                # below would pass vacuously after the release
                self.assertFalse(task.done())
                exporter.release.set()
                # the ORIGINAL initialization error propagates - not the
                # cancellations, not the closer's outcome
                with self.assertRaises(RuntimeError) as ctx:
                    await task
                self.assertIn("provider construction failed", str(ctx.exception))
                self.assertTrue(exporter.shutdown_called)
                self.assertTrue(exporter.shutdown_done)
                # the reader (closable now, review round 7) closed too
                self.assertEqual(reader_closed, ["metric_reader"])
                self.assertIsNone(bridge._logger_provider)
                self.assertIsNone(bridge._meter_provider)
            finally:
                exporter.release.set()
        finally:
            for name, module in saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module

    async def test_the_rollback_preserves_the_original_error_when_a_cancelled_close_raises(
        self,
    ) -> None:
        """A closer that RAISES after a cancellation (review round 4's
        third case): the close task completes with the exception, the
        rollback suppresses it, and the initialization error is still
        the one that propagates."""
        import types as types_mod

        from libzentsuite.core.overseer.otel import OverseerOtelBridge

        loop = asyncio.get_running_loop()

        class _ParkedRaisingCloser:
            def __init__(self) -> None:
                self.entered = asyncio.Event()
                self.release = threading.Event()
                self.shutdown_called = False
                self.raised = False

            def shutdown(self) -> None:
                self.shutdown_called = True
                loop.call_soon_threadsafe(self.entered.set)
                self.release.wait(timeout=10)
                self.raised = True
                raise RuntimeError("close failed")

        exporter = _ParkedRaisingCloser()

        def _module(name: str, **attrs: object) -> types_mod.ModuleType:
            module = types_mod.ModuleType(name)
            for key, value in attrs.items():
                setattr(module, key, value)
            module.__spec__ = importlib.machinery.ModuleSpec(name, None)
            sys.modules[name] = module
            return module

        def _raising_provider(**kwargs: object) -> object:
            raise RuntimeError("provider construction failed")

        saved = {
            name: sys.modules.get(name)
            for name in (
                "opentelemetry.sdk.logs",
                "opentelemetry.sdk.logs.export",
                "opentelemetry.sdk.metrics",
                "opentelemetry.sdk.metrics.export",
            )
        }
        try:
            _module("opentelemetry.sdk.logs", LoggerProvider=_raising_provider)
            _module(
                "opentelemetry.sdk.logs.export",
                SimpleLogRecordProcessor=lambda exporter_: ("processor", exporter_),
                BatchLogRecordProcessor=lambda exporter_: ("processor", exporter_),
                ConsoleLogRecordExporter=lambda **kw: exporter,
            )
            _module("opentelemetry.sdk.metrics", MeterProvider=lambda **kw: object())
            _module(
                "opentelemetry.sdk.metrics.export",
                PeriodicExportingMetricReader=lambda exporter_: ("reader", exporter_),
                ConsoleMetricExporter=lambda **kw: ("metric exporter",),
            )
            bridge = OverseerOtelBridge(
                NS(registry=NS(statuses=lambda: ())), EventBus(), mode="console"
            )
            task = asyncio.ensure_future(bridge.start())
            try:
                await asyncio.wait_for(exporter.entered.wait(), timeout=2.0)
                task.cancel()
                await asyncio.sleep(0)  # absorbed, parked on the close
                exporter.release.set()  # the closer now RAISES
                with self.assertRaises(RuntimeError) as ctx:
                    await task
                # the ORIGINAL error, not the closer's
                self.assertIn("provider construction failed", str(ctx.exception))
                self.assertNotIn("close failed", str(ctx.exception))
                self.assertTrue(exporter.raised)
            finally:
                exporter.release.set()
        finally:
            for name, module in saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module

    def _install_failing_gauge_stubs(
        self, meter: object, logger_provider: object, reader: object, exporter: object
    ) -> dict[str, object]:
        """A stub SDK tree whose resources ALL exist and whose gauge
        registration raises: start() fails with every resource created,
        so the rollback runs over the full four-resource chain."""
        import types as types_mod

        def _module(name: str, **attrs: object) -> types_mod.ModuleType:
            module = types_mod.ModuleType(name)
            for key, value in attrs.items():
                setattr(module, key, value)
            module.__spec__ = importlib.machinery.ModuleSpec(name, None)
            sys.modules[name] = module
            return module

        class _Meter:
            def create_observable_gauge(self, *args: object, **kwargs: object) -> None:
                raise RuntimeError("gauge registration failed")

        saved = {
            name: sys.modules.get(name)
            for name in (
                "opentelemetry.sdk.logs",
                "opentelemetry.sdk.logs.export",
                "opentelemetry.sdk.metrics",
                "opentelemetry.sdk.metrics.export",
            )
        }
        _module("opentelemetry.sdk.logs", LoggerProvider=lambda **kw: logger_provider)
        _module(
            "opentelemetry.sdk.logs.export",
            SimpleLogRecordProcessor=lambda exporter_: ("processor", exporter_),
            BatchLogRecordProcessor=lambda exporter_: ("processor", exporter_),
            ConsoleLogRecordExporter=lambda **kw: exporter,
        )
        _module("opentelemetry.sdk.metrics", MeterProvider=lambda **kw: meter)
        _module(
            "opentelemetry.sdk.metrics.export",
            PeriodicExportingMetricReader=lambda exporter_: reader,
            ConsoleMetricExporter=lambda **kw: ("metric exporter",),
        )
        return saved

    @staticmethod
    def _restore_stubs(saved: dict[str, object]) -> None:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module  # type: ignore[index]

    async def test_the_rollback_closes_the_full_chain_in_reverse_order(self) -> None:
        """The rollback guidance, finally ORDER-verified (review round 5):
        all four resources closable, the metric READER parks mid-close -
        at its entry the meter provider AND the logger provider have
        already closed (the meter provider strictly before its reader),
        the exporter has NOT - and after the release the chain completes
        in reverse-declaration order with the original error
        propagating."""
        import threading
        import types as types_mod

        from libzentsuite.core.overseer.otel import OverseerOtelBridge

        loop = asyncio.get_running_loop()
        closed: list[str] = []
        reader_entered = asyncio.Event()
        reader_release = threading.Event()

        class _Closable:
            def __init__(self, name: str) -> None:
                self.name = name

            def shutdown(self) -> None:
                closed.append(self.name)

        class _ParkedReader(_Closable):
            def __init__(self) -> None:
                super().__init__("metric_reader")

            def shutdown(self) -> None:
                closed.append(self.name)
                loop.call_soon_threadsafe(reader_entered.set)
                reader_release.wait(timeout=10)

        def _logger_provider_stub() -> types_mod.SimpleNamespace:
            closer = _Closable("logger_provider")
            return types_mod.SimpleNamespace(
                add_log_record_processor=lambda processor: None,
                get_logger=lambda name: object(),
                shutdown=closer.shutdown,
            )

        gauge_meter = types_mod.SimpleNamespace(
            create_observable_gauge=lambda *a, **k: (_ for _ in ()).throw(
                RuntimeError("gauge registration failed")
            )
        )

        def _meter_provider_stub() -> types_mod.SimpleNamespace:
            closer = _Closable("meter_provider")
            return types_mod.SimpleNamespace(
                get_meter=lambda name: gauge_meter,
                shutdown=closer.shutdown,
            )

        logger_provider = _logger_provider_stub()
        meter_provider = _meter_provider_stub()
        reader = _ParkedReader()
        exporter = _Closable("log_exporter")

        saved = self._install_failing_gauge_stubs(meter_provider, logger_provider, reader, exporter)
        try:
            bridge = OverseerOtelBridge(
                NS(registry=NS(statuses=lambda: ())), EventBus(), mode="console"
            )
            task = asyncio.ensure_future(bridge.start())
            try:
                # the rollback reached the READER's close: it parked. At
                # this instant the order so far is pinned: the meter
                # provider and the logger provider closed (the meter
                # provider STRICTLY BEFORE its reader), the exporter did
                # not - all checked BEFORE the release
                await asyncio.wait_for(reader_entered.wait(), timeout=2.0)
                self.assertEqual(closed, ["meter_provider", "logger_provider", "metric_reader"])
                reader_release.set()
                with self.assertRaises(RuntimeError) as ctx:
                    await task
                self.assertIn("gauge registration failed", str(ctx.exception))
                self.assertEqual(
                    closed,
                    ["meter_provider", "logger_provider", "metric_reader", "log_exporter"],
                )
                self.assertIsNone(bridge._logger_provider)
                self.assertIsNone(bridge._meter_provider)
            finally:
                reader_release.set()
        finally:
            self._restore_stubs(saved)

    async def test_the_rollback_continues_past_a_raising_shutdown(self) -> None:
        """A shutdown that RAISES mid-chain (review round 5's second ask):
        the LOGGER provider's close raises - the LATER resources (the
        reader, the exporter) still close, in order, and the ORIGINAL
        initialization error is the one that propagates."""
        import types as types_mod

        from libzentsuite.core.overseer.otel import OverseerOtelBridge

        closed: list[str] = []

        class _Closable:
            def __init__(self, name: str) -> None:
                self.name = name

            def shutdown(self) -> None:
                closed.append(self.name)

        class _RaisingLoggerCloser(_Closable):
            def __init__(self) -> None:
                super().__init__("logger_provider")

            def shutdown(self) -> None:
                closed.append(self.name)
                raise RuntimeError("logger provider close failed")

        gauge_meter = types_mod.SimpleNamespace(
            create_observable_gauge=lambda *a, **k: (_ for _ in ()).throw(
                RuntimeError("gauge registration failed")
            )
        )
        meter_closer = _Closable("meter_provider")
        meter_provider = types_mod.SimpleNamespace(
            get_meter=lambda name: gauge_meter, shutdown=meter_closer.shutdown
        )
        logger_closer = _RaisingLoggerCloser()
        logger_provider = types_mod.SimpleNamespace(
            add_log_record_processor=lambda processor: None,
            get_logger=lambda name: object(),
            shutdown=logger_closer.shutdown,
        )
        reader = _Closable("metric_reader")
        exporter = _Closable("log_exporter")

        saved = self._install_failing_gauge_stubs(meter_provider, logger_provider, reader, exporter)
        try:
            bridge = OverseerOtelBridge(
                NS(registry=NS(statuses=lambda: ())), EventBus(), mode="console"
            )
            task = asyncio.ensure_future(bridge.start())
            with self.assertRaises(RuntimeError) as ctx:
                await task
            # the ORIGINAL error, not the closer's
            self.assertIn("gauge registration failed", str(ctx.exception))
            self.assertNotIn("close failed", str(ctx.exception))
            # the chain CONTINUED past the raising close: reader and
            # exporter both closed, in reverse-declaration order
            self.assertEqual(
                closed, ["meter_provider", "logger_provider", "metric_reader", "log_exporter"]
            )
        finally:
            self._restore_stubs(saved)

    async def test_the_rollback_cancellation_does_not_overtake_the_provider(self) -> None:
        """The cancellation-ORDER case (review round 6, the thread's
        remaining ask): the METER PROVIDER - the FIRST resource in the
        rollback chain - parks mid-close. A cancellation lands while it
        parks: the READER must not close during the absorption window
        (the cleanup must not advance past an unfinished provider);
        only after the provider's close actually completes do the
        logger provider, the reader, and the exporter close, in order,
        and the original initialization error propagates."""
        import threading
        import types as types_mod

        from libzentsuite.core.overseer.otel import OverseerOtelBridge

        loop = asyncio.get_running_loop()
        closed: list[str] = []
        meter_entered = asyncio.Event()
        meter_release = threading.Event()

        class _Closable:
            def __init__(self, name: str) -> None:
                self.name = name

            def shutdown(self) -> None:
                closed.append(self.name)

        gauge_meter = types_mod.SimpleNamespace(
            create_observable_gauge=lambda *a, **k: (_ for _ in ()).throw(
                RuntimeError("gauge registration failed")
            )
        )

        meter_completed = asyncio.Event()

        def _meter_provider_stub() -> types_mod.SimpleNamespace:
            def shutdown() -> None:
                loop.call_soon_threadsafe(meter_entered.set)
                meter_release.wait(timeout=10)
                # the COMPLETION stamp (review round 7: the old fake
                # recorded the START - a premature advance could hide
                # behind it): the name lands in `closed` only once the
                # shutdown actually finished
                closed.append("meter_provider")
                loop.call_soon_threadsafe(meter_completed.set)

            return types_mod.SimpleNamespace(get_meter=lambda name: gauge_meter, shutdown=shutdown)

        logger_closer = _Closable("logger_provider")
        logger_provider = types_mod.SimpleNamespace(
            add_log_record_processor=lambda processor: None,
            get_logger=lambda name: object(),
            shutdown=logger_closer.shutdown,
        )
        reader = _Closable("metric_reader")
        exporter = _Closable("log_exporter")
        meter_provider = _meter_provider_stub()

        saved = self._install_failing_gauge_stubs(meter_provider, logger_provider, reader, exporter)
        try:
            bridge = OverseerOtelBridge(
                NS(registry=NS(statuses=lambda: ())), EventBus(), mode="console"
            )
            task = asyncio.ensure_future(bridge.start())
            try:
                # the rollback reached the METER PROVIDER's close: it
                # parked (the first resource in the chain)
                await asyncio.wait_for(meter_entered.wait(), timeout=2.0)
                # TWO cancellations (review round 7: the requested case
                # used two): both land while the provider's close is
                # parked - both absorbed, the cleanup does NOT advance
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                await asyncio.sleep(0)
                # THE ORDERING UNDER REPEATED CANCELLATION: the meter's
                # close has NOT completed - `closed` is empty, the
                # completion event unset - the reader is closed nowhere
                # (nothing overtook the unfinished provider; the START
                # stamp that used to sit here could mask exactly that)
                self.assertEqual(closed, [])
                self.assertFalse(meter_completed.is_set())
                self.assertFalse(task.done())
                # the provider's close now completes; only then does the
                # rest of the chain close, in order
                meter_release.set()
                await asyncio.wait_for(meter_completed.wait(), timeout=2.0)
                with self.assertRaises(RuntimeError) as ctx:
                    await task
                self.assertIn("gauge registration failed", str(ctx.exception))
                self.assertEqual(
                    closed,
                    ["meter_provider", "logger_provider", "metric_reader", "log_exporter"],
                )
                # the meter's COMPLETION is the first stamp: the reader
                # closed strictly after the provider finished, under two
                # cancellations
                self.assertEqual(closed[0], "meter_provider")
            finally:
                meter_release.set()
        finally:
            self._restore_stubs(saved)

    async def test_a_failing_logger_close_never_skips_the_meter_provider(self) -> None:
        """The production bug of round 7 (verified before fixing): a
        logger-provider shutdown that RAISES - the SDK's processor chain
        does - used to escape aclose's loop and leave the meter provider
        (and its metric reader) alive forever. Now: the meter provider
        still closes, and the failure surfaces AFTER both closes."""
        import types as types_mod

        from libzentsuite.core.overseer.otel import OverseerOtelBridge

        closed: list[str] = []

        class _RaisingLogger:
            def shutdown(self) -> None:
                closed.append("logger_provider")
                raise RuntimeError("logger processor chain failed")

        class _Plain:
            def __init__(self, name: str) -> None:
                self.name = name

            def shutdown(self) -> None:
                closed.append(self.name)

        meter_provider = _Plain("meter_provider")
        bridge = OverseerOtelBridge(
            NS(registry=NS(statuses=lambda: ())), EventBus(), mode="console"
        )
        bridge._logger_provider = _RaisingLogger()
        bridge._meter_provider = meter_provider

        with self.assertRaises(RuntimeError) as ctx:
            await bridge.aclose()
        # the failure surfaces - naming the logger close - AFTER both
        self.assertIn("logger provider close failed", str(ctx.exception))
        self.assertIn("logger processor chain failed", str(ctx.exception))
        # and the METER PROVIDER STILL CLOSED (the bug: it never did)
        self.assertEqual(closed, ["logger_provider", "meter_provider"])
        self.assertIsNone(bridge._logger_provider)
        self.assertIsNone(bridge._meter_provider)
        _ = types_mod

    async def test_provider_task_cancellation_is_distinct_from_caller_cancellation(self) -> None:
        from libzentsuite.core.overseer.otel import OverseerOtelBridge

        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()

        async def check_shutdown(*, cancel_caller: bool) -> None:
            logger_entered = asyncio.Event()
            logger_release = threading.Event()
            calls: list[tuple[str, int]] = []
            # SUBMISSION order, observed on the loop thread (review
            # round): the final `calls` order cannot distinguish an
            # early meter submission from a correct one - the worker
            # thread's appends interleave arbitrarily. The submission
            # count pins the real invariant: _close_one never submits
            # the NEXT close while the previous close is pending. (The
            # seam is run_in_executor - _close_one dispatches the
            # worker through it, on the loop thread)
            submissions: list[int] = []
            real_run_in_executor = loop.run_in_executor

            def recording_run_in_executor(executor, func, /, *args, **kwargs):
                submissions.append(len(submissions))
                return real_run_in_executor(executor, func, *args, **kwargs)

            def close_logger() -> None:
                loop.call_soon_threadsafe(logger_entered.set)
                logger_release.wait(timeout=10)
                calls.append(("logger", threading.get_ident()))

            def close_meter() -> None:
                calls.append(("meter", threading.get_ident()))
                raise RuntimeError("meter shutdown failed")

            bridge = OverseerOtelBridge(self.overseer, self.bus, mode="console")
            bridge._logger_provider = NS(shutdown=close_logger)
            bridge._meter_provider = NS(shutdown=close_meter)
            existing_tasks = asyncio.all_tasks()
            with mock.patch.object(loop, "run_in_executor", recording_run_in_executor):
                caller = asyncio.create_task(bridge.aclose())
                try:
                    await asyncio.wait_for(logger_entered.wait(), timeout=2.0)
                    # the logger's close is pending: ONLY ONE submission
                    # so far (the logger's) - an early meter submission
                    # here is exactly the hazard the round names
                    self.assertEqual(len(submissions), 1)
                    (close_task,) = asyncio.all_tasks() - existing_tasks - {caller}
                    if cancel_caller:
                        # Cancel the caller as the provider task becomes terminal.
                        close_task.add_done_callback(lambda _: caller.cancel())
                    close_task.cancel()
                    await asyncio.wait((close_task,))
                    # the wrapper is terminal and the owner has processed
                    # it: the submission count is checked AFTER the
                    # cancellation and BEFORE the release (review round:
                    # the pre-cancellation check alone guards nothing).
                    # The current _close_one waits for the WORKER (the
                    # logger is still parked) - the meter is not
                    # submitted yet
                    # synchronize on the owner PROCESSING the wrapper
                    # cancellation (review round: a single tick does not
                    # order the owner's wakeup against ours - both derive
                    # from the same done-callback; a bounded spin of
                    # loop ticks guarantees the owner ran its
                    # continuation and parked on the WORKER wait)
                    for _ in range(8):
                        await asyncio.sleep(0)
                    self.assertEqual(len(submissions), 1)
                    logger_release.set()
                    expected = asyncio.CancelledError if cancel_caller else RuntimeError
                    with self.assertRaisesRegex(
                        expected,
                        "logger provider close was force-cancelled; "
                        "meter provider close failed: meter shutdown failed",
                    ):
                        await caller
                    self.assertEqual(caller.cancelling(), int(cancel_caller))
                finally:
                    logger_release.set()
                    await asyncio.gather(caller, return_exceptions=True)
                # both closes were submitted, the logger strictly first
                self.assertEqual(len(submissions), 2)
            self.assertEqual([name for name, _ in calls], ["logger", "meter"])
            self.assertTrue(all(thread != loop_thread for _, thread in calls))
            self.assertIsNone(bridge._logger_provider)
            self.assertIsNone(bridge._meter_provider)

        for cancel_caller in (False, True):
            with self.subTest(cancel_caller=cancel_caller):
                await check_shutdown(cancel_caller=cancel_caller)

    async def test_a_pending_cancellation_survives_a_failing_close(self) -> None:
        """A logger failure after caller cancellation survives teardown."""
        import threading

        from libzentsuite.core.overseer.otel import OverseerOtelBridge

        loop = asyncio.get_running_loop()
        logger_entered = asyncio.Event()
        logger_release = threading.Event()
        meter_closed = threading.Event()

        class _RaisingLogger:
            def shutdown(self) -> None:
                loop.call_soon_threadsafe(logger_entered.set)
                logger_release.wait(timeout=10)
                raise RuntimeError("logger processor chain failed")

        bridge = OverseerOtelBridge(
            NS(registry=NS(statuses=lambda: ())), EventBus(), mode="console"
        )
        bridge._logger_provider = _RaisingLogger()
        bridge._meter_provider = NS(shutdown=meter_closed.set)

        # submission observation (review round: the meter_closed event
        # proves the WORKER ran, never when it was SUBMITTED - the
        # executor seam on the loop thread is the submission truth)
        submissions: list[int] = []
        real_run_in_executor = loop.run_in_executor

        def recording_run_in_executor(executor, func, /, *args, **kwargs):
            submissions.append(len(submissions))
            return real_run_in_executor(executor, func, *args, **kwargs)

        with mock.patch.object(loop, "run_in_executor", recording_run_in_executor):
            task = asyncio.ensure_future(bridge.aclose())
            try:
                await asyncio.wait_for(logger_entered.wait(), timeout=2.0)
                # only the LOGGER's close is submitted while its worker
                # is parked (the current _close_one waits for the WORKER
                # before the next submission - the ordering the
                # invariant protects): an early meter submission here
                # is exactly the hazard the round names
                self.assertEqual(len(submissions), 1)
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(meter_closed.is_set())
                logger_release.set()
                with self.assertRaises(asyncio.CancelledError) as ctx:
                    await task
                # and only NOW the meter's close was submitted - the
                # logger's worker finished strictly first
                self.assertEqual(len(submissions), 2)
                self.assertIn("logger processor chain failed", str(ctx.exception))
                self.assertTrue(meter_closed.is_set())
                self.assertIsNone(bridge._logger_provider)
                self.assertIsNone(bridge._meter_provider)
            finally:
                logger_release.set()

    async def test_a_force_cancelled_close_waits_for_the_worker_and_reports_failure(self) -> None:
        import threading

        from libzentsuite.core.overseer.otel import OverseerOtelBridge

        loop = asyncio.get_running_loop()
        logger_entered = asyncio.Event()
        logger_release = threading.Event()
        closed: list[str] = []

        def close_logger() -> None:
            loop.call_soon_threadsafe(logger_entered.set)
            logger_release.wait(timeout=10)
            closed.append("logger")

        bridge = OverseerOtelBridge(
            NS(registry=NS(statuses=lambda: ())), EventBus(), mode="console"
        )
        bridge._logger_provider = NS(shutdown=close_logger)
        bridge._meter_provider = NS(shutdown=lambda: closed.append("meter"))

        existing_tasks = asyncio.all_tasks()
        task = asyncio.create_task(bridge.aclose())
        try:
            await asyncio.wait_for(logger_entered.wait(), timeout=2.0)
            (close_task,) = asyncio.all_tasks() - existing_tasks - {task}
            close_task.cancel()
            await asyncio.wait({close_task})
            await asyncio.sleep(0)
            self.assertEqual(closed, [])
            self.assertFalse(task.done())
            logger_release.set()
            with self.assertRaisesRegex(RuntimeError, "logger provider close was force-cancelled"):
                await task
            self.assertEqual(closed, ["logger", "meter"])
        finally:
            logger_release.set()
            await asyncio.gather(task, return_exceptions=True)

    async def test_the_gauge_reads_the_registry(self) -> None:
        with mock.patch.dict(os.environ, {"LZ_OTEL_EXPORT": "console"}):
            bridge = build_bridge(self.overseer, self.bus)  # type: ignore[arg-type]
        assert bridge is not None
        await bridge.start()
        gauges = self.stubs["meter_provider"].gauges
        self.assertEqual(len(gauges), 1)
        self.assertEqual(gauges[0]["name"], "libzentsuite_overseer_component_health")
        observations = gauges[0]["callbacks"][0](None)
        by_component = {o.attributes["component_id"]: o for o in observations}
        self.assertEqual(by_component["database"].value, 0.0)
        self.assertEqual(by_component["bus"].value, 1.0)
        self.assertEqual(by_component["database"].attributes["kind"], "store")
        await bridge.aclose()

    async def test_aclose_detaches_the_subscription(self) -> None:
        with mock.patch.dict(os.environ, {"LZ_OTEL_EXPORT": "console"}):
            bridge = build_bridge(self.overseer, self.bus)  # type: ignore[arg-type]
        assert bridge is not None
        await bridge.start()
        await bridge.aclose()
        await self.bus.publish(_event())
        self.assertEqual(self.stubs["emitted"], [])


if __name__ == "__main__":
    unittest.main()
