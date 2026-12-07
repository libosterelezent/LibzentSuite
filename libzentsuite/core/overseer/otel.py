"""OpenTelemetry export — the Overseer's observability bridge (opt-in).

Two gates keep it inert: the ``[otel]`` extra (the SDK imports happen
only after the gate opens — without the extra, the bridge reports the
fix and the stack runs untouched) and ``LZ_OTEL_EXPORT`` (``off`` by
default; ``console`` for debug records on stderr, ``otlp`` for the
OTLP/HTTP exporter reading the standard ``OTEL_EXPORTER_OTLP_*``
endpoint variables).

What exports is deliberately narrow: component health (an observable
gauge per registered component) and health-transition log records
carrying the correlation id.

THE RED LINE: the event-to-record conversion goes through one
allow-list, built field by field — component_id, from_state,
to_state, and the correlation id when set. Nothing else enters:
``reason`` (free-form adapter prose that may name accounts) is
dropped, the bridge subscribes to ComponentHealthChanged ONLY (no
message-content event is ever an input), and no credential surface is
imported. Pinned by tests: a synthetic event carrying account-shaped
extra fields must produce exactly the allow-listed attributes.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time
from contextvars import copy_context
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from opentelemetry.metrics import Observation

    from libzentsuite.core.event_bus import ComponentHealthChanged, EventBus
    from libzentsuite.core.overseer.service import Overseer

__all__ = [
    "ALLOWED_ATTRIBUTES",
    "OTEL_EXPORT_ENV",
    "OverseerOtelBridge",
    "build_bridge",
    "export_mode",
    "record_attributes",
]

#: the env knob: ``off`` (default) | ``console`` | ``otlp``
OTEL_EXPORT_ENV = "LZ_OTEL_EXPORT"

#: every attribute an exported record may carry — the red line
ALLOWED_ATTRIBUTES = frozenset({"component_id", "from_state", "to_state", "correlation_id"})


async def wait_shielded(close_task: asyncio.Task[None]) -> None:
    """Await a close task to COMPLETION, surviving repeated
    CALLER-SIDE cancellations: each cancels only the awaiting coroutine
    (the close task itself runs shielded), so the loop repeats while -
    and only while - the close task is PENDING (a terminal task is
    never re-awaited: the retry cannot spin on it, review round 4).

    Terminal states, defined and documented:
    * the close completed, or raised - its outcome (or exception)
      propagates to the caller;
    * the close task itself completed AS CANCELLED - an external force
      (a loop teardown cancels every task) - its CancelledError
      PROPAGATES: the close did not run to its end. Nothing here can
      wait on the off-thread worker past its task, by design; the
      worker is a non-daemon thread the interpreter joins at exit, so
      an interrupted flush still finishes before the process dies.
    """
    current = asyncio.current_task()
    while not close_task.done():
        try:
            await asyncio.shield(close_task)
            return
        except asyncio.CancelledError:
            if close_task.done():
                break  # finished (or was force-cancelled) in flight
            if current is not None:
                current.uncancel()
            continue
    # the task's true terminal outcome surfaces here: its result, its
    # exception, or its own task-level cancellation
    await close_task


#: the export modes, as accepted by :func:`export_mode`
_MODES = frozenset({"off", "console", "otlp"})

#: HealthState severity -> OTel severity number (the log signal)
_SEVERITY = {
    0: "INFO",
    1: "WARN",
    2: "ERROR",
    3: "FATAL",
}


def export_mode(env: Mapping[str, str] | None = None) -> str:
    """``LZ_OTEL_EXPORT`` resolved to a known mode; unknown -> off."""
    raw = (os.environ if env is None else env).get(OTEL_EXPORT_ENV, "off")
    mode = raw.strip().lower()
    return mode if mode in _MODES else "off"


def record_attributes(event: Any) -> dict[str, str]:
    """The allow-listed view of one health-transition event.

    Built field by field — never by iterating the event — so nothing
    outside :data:`ALLOWED_ATTRIBUTES` can reach a record. The
    correlation id rides only when set (the Event base defaults it to
    the empty string).
    """
    attributes = {
        "component_id": str(getattr(event, "component_id", "") or ""),
        "from_state": str(getattr(event, "from_state", "") or ""),
        "to_state": str(getattr(event, "to_state", "") or ""),
    }
    correlation_id = str(getattr(event, "correlation_id", "") or "")
    if correlation_id:
        attributes["correlation_id"] = correlation_id
    return attributes


def build_bridge(
    overseer: Overseer,
    bus: EventBus,
    *,
    env: Mapping[str, str] | None = None,
) -> OverseerOtelBridge | None:
    """The composition root's gate: ``None`` unless a real mode is on.

    The availability probe imports the SDK the mode needs — the OFF
    path (the default) imports nothing at all.
    """
    mode = export_mode(env)
    if mode == "off":
        return None
    import importlib.util

    modules = (
        "opentelemetry.sdk.logs",
        "opentelemetry.sdk.metrics",
    )
    if mode == "otlp":
        modules += (
            "opentelemetry.exporter.otlp.proto.http.log_exporter",
            "opentelemetry.exporter.otlp.proto.http.metric_exporter",
        )
    try:
        # find_spec: availability without importing (a missing parent
        # raises, a missing leaf returns None — both land here)
        for module in modules:
            if importlib.util.find_spec(module) is None:
                raise ImportError(module)
    except ImportError:
        print(
            "warning: LZ_OTEL_EXPORT is set but the [otel] extra is not "
            "installed (uv sync --extra otel); exporting stays off",
            file=sys.stderr,
        )
        return None
    return OverseerOtelBridge(overseer, bus, mode=mode)


class OverseerOtelBridge:
    """The wired bridge: bus subscription in, gauge + log records out."""

    def __init__(self, overseer: Overseer, bus: EventBus, *, mode: str) -> None:
        self._overseer = overseer
        self._bus = bus
        self._mode = mode
        self._unsubscribe: Callable[[], None] | None = None
        self._logger_provider: Any = None
        self._meter_provider: Any = None
        self._logger: Any = None

    async def start(self) -> None:
        """Set up the providers and subscribe (the SDK imports happen here)."""
        from libzentsuite.core.overseer.states import HEALTH_SEVERITY, HealthState

        log_exporter = self._log_exporter()
        metric_reader = self._metric_reader()

        from opentelemetry.sdk.logs import LoggerProvider
        from opentelemetry.sdk.logs.export import (
            BatchLogRecordProcessor,
            SimpleLogRecordProcessor,
        )
        from opentelemetry.sdk.metrics import MeterProvider

        # the otlp processor BATCHES off-thread: the bus invokes handlers on
        # the event loop, and a Simple processor exports synchronously — a
        # slow collector must never stall the loop (the console mode prints
        # to stderr, fast enough to stay simple and immediate)
        processor_cls = (
            SimpleLogRecordProcessor if self._mode == "console" else BatchLogRecordProcessor
        )
        # the providers stay LOCAL fields (the SDK allows one global
        # assignment per process; a second bridge would otherwise log into
        # a stopped provider) — assigned only on SUCCESS: a raise inside
        # the block below (processor/provider construction, env-var
        # validation) must close every resource created so far — bootstrap
        # registers the cleanup only after start() succeeds (review round)
        logger_provider: Any = None
        meter_provider: Any = None
        try:
            logger_provider = LoggerProvider(shutdown_on_exit=False)
            logger_provider.add_log_record_processor(processor_cls(log_exporter))
            meter_provider = MeterProvider(metric_readers=[metric_reader])
            logger = logger_provider.get_logger("libzentsuite.overseer")
            meter = meter_provider.get_meter("libzentsuite.overseer")

            def gauge_observations(options: object) -> list[Observation]:
                from opentelemetry.metrics import Observation

                return [
                    Observation(
                        float(HEALTH_SEVERITY.get(HealthState(status.health), 0)),
                        {
                            "component_id": status.component_id,
                            "state": str(status.health),
                            "kind": status.kind,
                        },
                    )
                    for status in self._overseer.registry.statuses()
                ]

            meter.create_observable_gauge(
                "libzentsuite_overseer_component_health",
                callbacks=[gauge_observations],
                description="Per-component health severity (0 healthy .. 3 failed)",
                unit="{severity}",
            )
            from libzentsuite.core.event_bus import ComponentHealthChanged

            self._unsubscribe = self._bus.subscribe(ComponentHealthChanged, self._on_health_changed)
        except BaseException:
            # partial initialization: close what was created, in reverse
            # order, OFF the loop (aclose()'s precedent - a blocking
            # shutdown must not stall other coroutines), before the
            # original error propagates. A cancellation arriving during
            # the cleanup is absorbed (uncancel) so EVERY resource still
            # gets its close; the ORIGINAL error re-raises at the end
            for resource in (meter_provider, logger_provider, metric_reader, log_exporter):
                closer = getattr(resource, "shutdown", None)
                if closer is None:
                    continue
                close_task = asyncio.ensure_future(asyncio.to_thread(closer))
                try:
                    await asyncio.shield(close_task)
                except asyncio.CancelledError:
                    # the shield handed control back while the close keeps
                    # running: uncancel, then WAIT for THIS close to finish
                    # - to COMPLETION, surviving repeated cancellations -
                    # before touching the next resource (closing a reader
                    # while its provider still shuts down races the SDK's
                    # own teardown; review rounds 2 and 3)
                    task = asyncio.current_task()
                    if task is not None:
                        task.uncancel()
                    # suppress the close's own failure AND its
                    # force-cancellation alike: the initialization error
                    # is the one that must propagate
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await wait_shielded(close_task)
                except Exception:
                    pass
            raise
        self._logger_provider = logger_provider
        self._meter_provider = meter_provider
        self._logger = logger

    async def _close_one(self, provider: Any, name: str) -> tuple[str | None, bool]:
        """Close ONE provider to completion, off-thread, fault-tolerant
        (review round 7: a failing LOGGER close used to escape the loop
        and skip the METER provider entirely - the SDK's shutdown chain
        raises through, and nothing caught it).

        Returns ``(failure, was_cancelled)``: the failure is a recorded
        message, NEVER a mid-loop raise - the remaining providers still
        close, aclose's every-step-runs contract. A caller-side
        cancellation mid-close is absorbed and the close awaited to
        completion; a close task that raises or completes as
        force-cancelled is a recorded failure."""
        loop = asyncio.get_running_loop()
        try:
            worker = loop.run_in_executor(None, copy_context().run, provider.shutdown)
        except RuntimeError as exc:
            return f"{name} close failed: {exc}", False

        async def close() -> None:
            # Cancelling this task must leave the executor future intact.
            await asyncio.wait((worker,))

        close_task = asyncio.create_task(close())
        caller_cancelled = False
        caller = asyncio.current_task()
        # asyncio.wait does not relay the awaited task's cancellation.
        # After a force-cancel, the worker may still be flushing.
        for pending in (close_task, worker):
            while not pending.done():
                try:
                    await asyncio.wait((pending,))
                except asyncio.CancelledError:
                    caller_cancelled = True
                    if caller is not None:
                        caller.uncancel()

        failures: list[str] = []
        if close_task.cancelled():
            failures.append(f"{name} close was force-cancelled")
        try:
            worker.result()
        except (Exception, asyncio.CancelledError) as exc:
            failures.append(f"{name} close failed: {exc}")
        return "; ".join(failures) or None, caller_cancelled

    async def aclose(self) -> None:
        """Detach, then flush (shutdown blocks — it runs off the loop).

        Fault-tolerant and cancellation-safe (review rounds 2-7): EVERY
        provider closes no matter what the previous close did - a
        failing close (an exception, or a force-cancelled close task)
        is recorded and raised AFTER both closes (the framework's own
        every-step-runs model); a caller-side cancellation mid-close
        is absorbed so the remaining provider still closes, re-raising
        at the end; each close is awaited to COMPLETION before the next
        starts, and the references clear only once both finished. When
        a failure AND a pending caller cancellation coexist, the
        CANCELLATION propagates (never dropped by the failure) with the
        failures carried in its message.
        """
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        cancelled = False
        failures: list[str] = []
        for provider, name in (
            (self._logger_provider, "logger provider"),
            (self._meter_provider, "meter provider"),
        ):
            if provider is None:
                continue
            failure, was_cancelled = await self._close_one(provider, name)
            if failure is not None:
                failures.append(failure)
            cancelled = cancelled or was_cancelled
        self._logger_provider = None
        self._meter_provider = None
        if failures:
            if cancelled:
                # coexistence (review round 8): a pending caller
                # cancellation still PROPAGATES - it must never be
                # dropped by a failing close - and the failures ride in
                # its message so the step recorder loses nothing
                raise asyncio.CancelledError("; ".join(failures))
            raise RuntimeError("; ".join(failures))
        if cancelled:
            raise asyncio.CancelledError

    def _on_health_changed(self, event: ComponentHealthChanged) -> None:
        """One transition -> one allow-listed log record."""
        from libzentsuite.core.overseer.states import HEALTH_SEVERITY, HealthState

        attributes = record_attributes(event)
        severity = _SEVERITY.get(HEALTH_SEVERITY.get(HealthState(event.to_state), 0), "INFO")
        if self._logger is None:  # pragma: no cover - defensive, pre-start
            return
        # the numeric severity rides WITH the text (review round): the
        # SDK does not derive it, and numeric error/fatal filters cannot
        # classify records that carry only severity_text
        from opentelemetry._logs import SeverityNumber

        severity_number = {
            "INFO": SeverityNumber.INFO,
            "WARN": SeverityNumber.WARN,
            "ERROR": SeverityNumber.ERROR,
            "FATAL": SeverityNumber.FATAL,
        }.get(severity, SeverityNumber.INFO)
        self._logger.emit(
            timestamp=time.time_ns(),
            severity_text=severity,
            severity_number=severity_number,
            body=f"component health {attributes['from_state']} -> {attributes['to_state']}",
            attributes=attributes,
        )

    def _log_exporter(self) -> Any:
        if self._mode == "console":
            from opentelemetry.sdk.logs.export import ConsoleLogRecordExporter

            return ConsoleLogRecordExporter(out=sys.stderr)
        from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter

        return OTLPLogExporter()

    def _metric_reader(self) -> Any:
        if self._mode == "console":
            from opentelemetry.sdk.metrics.export import (
                ConsoleMetricExporter,
                PeriodicExportingMetricReader,
            )

            return PeriodicExportingMetricReader(ConsoleMetricExporter(out=sys.stderr))
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
            OTLPMetricExporter,
        )
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        return PeriodicExportingMetricReader(OTLPMetricExporter())
