"""LibzentSuite framework benchmark subsystem (opt-in, isolated).

Public surface: ``BENCH_SCENARIOS``, ``run_suite`` (async) and
``run_bench_cli``. Routed from ``python -m libzentsuite --bench``;
never imported by production paths, so normal runtime
carries zero benchmark overhead. See the README beside this module.
"""

from libzentsuite.benchmark.cli import run_bench_cli
from libzentsuite.benchmark.report import SCHEMA
from libzentsuite.benchmark.scenarios import BENCH_SCENARIOS, BenchScenario

__all__ = ["BENCH_SCENARIOS", "SCHEMA", "BenchScenario", "run_bench_cli"]
