"""The Task Runtime's health surface (the addendum's section 14).

TaskRunnerHealth is the read-only snapshot the Overseer's evaluator
consumes through its ``task_runtime`` binding — the division of labor
is the contract's: the RUNNER is the source (facts, cheap, in-memory,
never a repository call), the OVERSEER is the assessor (the
degraded/critical verdicts over these metrics live in its adapter;
the assessment vocabulary is the Overseer's, the facts are the
runtime's).

The ``state`` field is the runner's lifecycle truth — ``running``,
``stopping``, ``stopped``: the INTENTIONAL states. A bootstrap
``starting`` phase (13.1) extends the vocabulary without changing the
shape; the adapter maps it to UNAVAILABLE, never a fault. The
``last_*_at`` stamps are wall-clock diagnostics: an idle runner is
legitimately quiet, so ``last_event_at`` alone never establishes
health (14's explicit rule) — staleness is judged against dispatch
progress and queued age, never against quietness.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

__all__ = ["TaskRunnerHealth"]


@dataclass(frozen=True, slots=True)
class TaskRunnerHealth:
    """One point-in-time snapshot of the Task Runtime (section 14).

    The counts are live in-memory tallies: queued and running
    executions, live and BLOCKED schedules, the consecutive rejected
    admissions (the streak resets on any acceptance).
    ``persistence_*`` mirror the writer's fail-closed latch and queue
    depth — 0/True when the runner runs without persistence (the
    in-memory posture has nothing to stall). The ``last_*_at`` stamps
    and ``oldest_*_age_s`` durations are the stall diagnostics the
    Overseer's derivation consumes.
    """

    state: str
    queue_depth: int
    running_count: int
    scheduled_count: int
    blocked_schedule_count: int
    consecutive_dispatch_rejections: int
    persistence_queue_depth: int
    persistence_healthy: bool
    last_event_at: datetime | None
    last_dispatch_at: datetime | None
    last_completion_at: datetime | None
    oldest_queued_age_s: float | None
    oldest_running_age_s: float | None
    observed_at: datetime
