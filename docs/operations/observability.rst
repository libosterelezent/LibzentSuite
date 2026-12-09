Observability
=============

How to watch, profile, and inspect a running suite — and how to keep
what you export deliberately narrow.

Profiling the benchmark
-----------------------

The benchmark subsystem (``python -m libzentsuite --bench``; see
``libzentsuite/benchmark/README.md`` for the scenario registry, the
metrics, and the compare/baseline discipline) carries the in-process
profiling modes: ``--profile`` (cProfile per scenario, ``.pstats``
under ``state/benchmarks/profiles/``) and ``--tracemalloc``
(allocation sites per scenario boundary). Both are value-free by
construction and excluded from compare verdicts — profiled numbers
are for finding hot spots, not for comparing runs.

Two external profilers complement them against the same scenarios:

**py-spy** — a sampling profiler that attaches to a LIVE process
(any platform; near-zero overhead; flamegraphs):

.. code-block:: bash

   uv tool install py-spy                        # once
   py-spy top --pid <PID>                        # live function table
   py-spy record -o profile.svg --pid <PID> --duration 60

Start a bench run, note its pid, attach, and let the scenario drive
the workload — the profile shows the framework's real hot paths
under bench load.

**memray** — allocation tracking. **Non-Windows only:** memray does
not run on native Windows; use it on the Linux/macOS side (the
capability marker, not the platform name, decides — the same rule
the test suite's probes follow):

.. code-block:: bash

   uv tool install memray                        # once, on Linux/macOS
   memray run -o memray-log_burst.bin -m libzentsuite -- \
       --bench log_burst --records 20000
   memray flamegraph memray-log_burst.bin        # allocation flamegraph

Remember the benchmark's own rule: baselines are per platform
(Windows timer granularity moves loop-lag figures), and profiler
outputs compare in shape, never in wall numbers.

aiomonitor
----------

``--aiomonitor`` attaches the aiomonitor debug console to the running
event loop — a live task census, per-task stacks, and an interactive
console:

.. code-block:: bash

   python -m libzentsuite --aiomonitor --start-all

The console binds **127.0.0.1 only** (termui :20101, web UI :20102,
embedded console :20103). The flag is opt-in and off by default; the
dev group carries the package. The attach probes the SO_REUSEPORT
socket capability (aiomonitor 0.7 hardcodes it for its web UI before
starting the console): where the capability is missing — native
Windows today — the flag reports why and the app runs on. The
console is a debug surface: live task stacks are visible to anyone
who can reach the port, which is why it never leaves localhost.

OpenTelemetry
-------------

The ``[otel]`` extra arms an exporter; the ``LZ_OTEL_EXPORT``
environment variable gates it:

.. code-block:: bash

   uv sync --extra otel
   export LZ_OTEL_EXPORT=otlp
   export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
   python -m libzentsuite --start-all

``LZ_OTEL_EXPORT=console`` prints the records to stderr (debug
mode); the default is ``off`` — without the extra or the flag,
nothing imports and nothing emits. What exports: the component
health gauge (``libzentsuite_overseer_component_health``, severity 0
healthy .. 3 failed, per component) and health-transition log records
carrying the correlation id WHEN the transition's producer supplies
one (the field is omitted from records whose producer left it unset).

**The export contract:** records carry an allow-list —
``component_id``, ``from_state``, ``to_state``, ``correlation_id`` —
and nothing else. Account identifiers, message content, and
credentials have no path into the exporter (the transition ``reason``
prose is dropped by design; no message event is ever an input); the
allow-list is pinned by tests in ``tests/unit/test_overseer_otel.py``.

Datasette (read-only database exploration)
------------------------------------------

Datasette_ browses a SQLite database through a read-only web UI.
Never point it at the live ``state/libzent.db``: work on a **copy**
with the credential table removed.

.. code-block:: bash

   # with the suite stopped (or use sqlite3's online backup while it runs)
   cp state/libzent.db /tmp/inspect.db
   sqlite3 /tmp/inspect.db "DROP TABLE credentials;"
   uv tool run datasette /tmp/inspect.db

The ``credentials`` table holds the encrypted account tokens; even
encrypted, it never leaves the live tree. The rest of the schema
(accounts, logs, audit, incidents, task history) is browsable — it
names accounts and carries message-adjacent telemetry, so treat the
copy as private and delete it when done.

.. _Datasette: https://datasette.io
