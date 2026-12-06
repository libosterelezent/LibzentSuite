"""Shared pytest configuration: the Hypothesis profiles.

The ``ci`` profile (selected by ``HYPOTHESIS_PROFILE=ci`` on the
workflow legs) derandomizes example generation and lifts the
per-example deadline — property tests stay deterministic and
noise-free on the runner while local runs keep full random
exploration.
"""

from __future__ import annotations

import os

from hypothesis import settings

settings.register_profile("ci", derandomize=True, deadline=None)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "default"))
