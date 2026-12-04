"""Read-only health adapters — the Overseer's observation layer.

Every adapter reads an EXISTING health surface and returns an
:class:`Assessment` (a HealthState + a reason + machine-readable
details). Three binding rules, all contract-level:

* READ ONLY. An adapter never mutates what it observes (the
  LifecycleGovernor read-must-not-poison precedent, lifecycle.py): no
  token consumption, no counter writes, no state changes — a poll can
  never fabricate the degradation it reports.
* DUCK-TYPED at runtime. Managers appear only under TYPE_CHECKING
  (the ControlAPI seam discipline): the Overseer never imports a
  manager module at runtime, so monitoring can never import-order-lock
  the boot.
* COUNTERS ARE DELTA-ASSESSED. Cumulative counters (bus drops, DB
  failures) would latch a component degraded forever after one bad
  minute; sources that need a baseline take one (the evaluator keeps
  the previous pass's snapshot) and judge the DELTA since then. A
  ``None`` baseline means "first pass": counters establish the floor,
  they never fire a transition.

The classification ladder (documented, deliberately simple):
supervisor death -> FAILED (the manager lost a supervisor task — the
account is unmanaged until intervention); any account failure ->
DEGRADED; scheduler pressure CRITICAL / dangerous limiter policies /
bus event losses / DB write failures -> DEGRADED; otherwise HEALTHY.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .states import HealthState

if TYPE_CHECKING:
    from collections.abc import Callable

    from libzentsuite.core.account_manager import AccountManager
    from libzentsuite.core.event_bus import EventBus
    from libzentsuite.core.plugin_manager import PluginManager
    from libzentsuite.core.rate_limit_manager import RateLimitManager
    from libzentsuite.core.task_runtime.health import TaskRunnerHealth
    from libzentsuite.core.task_scheduler import TaskScheduler
    from libzentsuite.database.repositories.signals import SignalsRepository
    from libzentsuite.database.repositories.workspaces import WorkspaceRepository

__all__ = [
    "SUPERVISOR_DEATH_MARKER",
    "Assessment",
    "assess_accounts",
    "assess_bus",
    "assess_database",
    "assess_limiter",
    "assess_plugins",
    "assess_scheduler",
    "assess_task_runtime",
    "assess_workspace_signals",
    "stalled_runs",
]

#: manager.py formats supervisor-death errors as "supervisor died: ..."
#: (the done-callback at manager.py) — matched by PREFIX, never re-derived
SUPERVISOR_DEATH_MARKER = "supervisor died"

#: statuses that mean "this account is not working"
_ACCOUNT_FAILED_STATUSES = frozenset({"failed", "invalid_credential"})


@dataclass(frozen=True)
class Assessment:
    """One component's assessment: the verdict, the why, the numbers."""

    health: HealthState
    reason: str
    #: machine-readable observations for the evaluator (stalled-op
    #: detection, baselines, telemetry payloads) — never re-derived
    details: dict[str, Any] = field(default_factory=dict)


async def assess_accounts(manager: AccountManager) -> Assessment:
    """The account manager's health, from its own status snapshots.

    ``manager.accounts()`` is the memory-first surface (no DB reads);
    the classification consumes the manager's OWN status values —
    ``invalid_credential`` is the manager's auth classification, so the
    Overseer never re-runs its text heuristics.
    """
    statuses: list[dict[str, Any]] = await manager.accounts()
    failed = [
        str(row["name"]) for row in statuses if str(row.get("status")) in _ACCOUNT_FAILED_STATUSES
    ]
    dead_supervisors = [
        str(row["name"])
        for row in statuses
        if str(row.get("status")) == "failed"
        and str(row.get("last_error") or "").startswith(SUPERVISOR_DEATH_MARKER)
    ]
    details = {
        "accounts_total": len(statuses),
        "failed": failed,
        "supervisor_dead": dead_supervisors,
        "statuses": {str(row["name"]): str(row.get("status")) for row in statuses},
        "user_ids": {str(row["name"]): row.get("user_id") for row in statuses},
    }
    if dead_supervisors:
        return Assessment(
            HealthState.FAILED,
            f"supervisor died for {', '.join(sorted(dead_supervisors))} — the "
            "account(s) are unmanaged until intervention",
            details,
        )
    if failed:
        return Assessment(
            HealthState.DEGRADED,
            f"{len(failed)} account(s) not working: {', '.join(sorted(failed))}",
            details,
        )
    running = sum(1 for row in statuses if str(row.get("status")) == "running")
    return Assessment(
        HealthState.HEALTHY, f"{running} of {len(statuses)} accounts running", details
    )


def assess_scheduler(scheduler: TaskScheduler) -> Assessment:
    """Scheduler health from the soft pressure signal (pure, no task
    mutation — ``stats()``/``pressure()`` are observational by
    contract). CRITICAL pressure degrades; the stall thresholds the
    evaluator applies to ``oldest_queued_age_s`` escalate separately."""
    stats = scheduler.stats()
    details = {
        "pressure": str(stats.get("pressure")),
        "queued": int(stats.get("queued") or 0),
        "oldest_queued_age_s": float(stats.get("oldest_queued_age_s") or 0.0),
    }
    if details["pressure"] == "CRITICAL":
        return Assessment(
            HealthState.DEGRADED,
            f"queue pressure CRITICAL: depth={details['queued']} "
            f"oldest={details['oldest_queued_age_s']:.1f}s",
            details,
        )
    return Assessment(HealthState.HEALTHY, f"pressure {details['pressure']}", details)


def assess_task_runtime(
    source: Callable[[], TaskRunnerHealth],
    *,
    clock: Callable[[], float],
    queue_depth_threshold: int,
    persistence_warn_depth: int,
    rejection_threshold: int,
    dispatch_stall_s: float,
) -> Assessment:
    """The Task Runtime's health, from the runner's snapshot (14).

    The runner reports FACTS; this adapter derives the verdict — the
    contract's ladder: the intentional lifecycle states (stopping,
    stopped, and a future starting) are UNAVAILABLE, never a fault; a
    stalled persistence writer (the fail-closed latch) or accepting
    work without dispatching is FAILED (the contract's CRITICAL);
    queue pressure, the persistence queue approaching its bound,
    repeated admission refusals, or BLOCKED schedules degrade. The
    dispatch stall needs BOTH an old queued head and no recent
    dispatch: one without the other is backpressure or a fresh queue,
    never a dead worker. ``last_event_at`` is a diagnostic — an idle
    runner is legitimately quiet (14).
    """
    snap = source()
    details: dict[str, Any] = {
        "state": snap.state,
        "queue_depth": snap.queue_depth,
        "running_count": snap.running_count,
        "scheduled_count": snap.scheduled_count,
        "blocked_schedule_count": snap.blocked_schedule_count,
        "consecutive_dispatch_rejections": snap.consecutive_dispatch_rejections,
        "persistence_queue_depth": snap.persistence_queue_depth,
        "persistence_healthy": snap.persistence_healthy,
        "last_event_at": snap.last_event_at.isoformat() if snap.last_event_at else None,
        "last_dispatch_at": (snap.last_dispatch_at.isoformat() if snap.last_dispatch_at else None),
        "last_completion_at": (
            snap.last_completion_at.isoformat() if snap.last_completion_at else None
        ),
        "oldest_queued_age_s": snap.oldest_queued_age_s,
        "oldest_running_age_s": snap.oldest_running_age_s,
        "observed_at": snap.observed_at.isoformat(),
    }
    if snap.state in ("stopping", "stopped"):
        return Assessment(
            HealthState.UNAVAILABLE, f"task runtime {snap.state} (intentional)", details
        )
    if snap.state == "starting":
        return Assessment(HealthState.UNAVAILABLE, "task runtime is starting", details)
    if not snap.persistence_healthy:
        return Assessment(
            HealthState.FAILED,
            "persistence writer stalled: the fail-closed latch is open — "
            "submissions are refused and dispatch is paused",
            details,
        )
    last_dispatch_age: float | None = (
        None if snap.last_dispatch_at is None else clock() - snap.last_dispatch_at.timestamp()
    )
    oldest_queued = snap.oldest_queued_age_s
    if (
        snap.queue_depth > 0
        and (last_dispatch_age is None or last_dispatch_age > dispatch_stall_s)
        and oldest_queued is not None
        and oldest_queued > dispatch_stall_s
    ):
        return Assessment(
            HealthState.FAILED,
            "accepting work without dispatching: "
            f"{snap.queue_depth} queued, oldest {oldest_queued:.1f}s old, last dispatch "
            + ("never" if last_dispatch_age is None else f"{last_dispatch_age:.1f}s ago"),
            details,
        )
    degraded: list[str] = []
    if snap.queue_depth > queue_depth_threshold:
        degraded.append(f"queue depth {snap.queue_depth} beyond {queue_depth_threshold}")
    if snap.persistence_queue_depth >= persistence_warn_depth:
        degraded.append(f"persistence queue {snap.persistence_queue_depth} approaching the bound")
    if snap.consecutive_dispatch_rejections >= rejection_threshold:
        degraded.append(f"{snap.consecutive_dispatch_rejections} consecutive admission refusals")
    if snap.blocked_schedule_count > 0:
        degraded.append(f"{snap.blocked_schedule_count} blocked schedule(s)")
    if degraded:
        return Assessment(HealthState.DEGRADED, "; ".join(degraded), details)
    return Assessment(
        HealthState.HEALTHY,
        f"{snap.running_count} running, {snap.scheduled_count} scheduled",
        details,
    )


async def assess_plugins(manager: PluginManager, account_names: list[str]) -> Assessment:
    """Plugin health: any runtime reporting a CURRENT error degrades the
    manager. Dispatch-drop counters ride in ``details`` for the
    evaluator's delta accounting (cumulative, never level-assessed)."""
    error_plugins: list[str] = []
    dispatch_dropped: dict[str, int] = {}
    for account in account_names:
        states = manager.states(account)
        for row in states:
            if row.get("last_error"):
                error_plugins.append(f"{account}/{row['name']}")
        stats = manager.dispatch_stats(account)
        if stats.get("dropped"):
            dispatch_dropped[account] = int(stats["dropped"])
    details = {"error_plugins": error_plugins, "dispatch_dropped": dispatch_dropped}
    if error_plugins:
        return Assessment(
            HealthState.DEGRADED,
            f"{len(error_plugins)} plugin runtime(s) errored: {', '.join(error_plugins[:8])}",
            details,
        )
    return Assessment(HealthState.HEALTHY, "no plugin errors", details)


def assess_limiter(limiter: RateLimitManager) -> Assessment:
    """Limiter health from the advisory policy review: DANGER entries
    (below-floor pacing, missing safety margins) degrade; warnings are
    advisory-only (the review recomputes every call — level-based)."""
    warnings = limiter.warnings()
    danger = [w for w in warnings if str(w.get("level")) == "danger"]
    details = {"danger_count": len(danger), "warn_count": len(warnings)}
    if danger:
        return Assessment(
            HealthState.DEGRADED,
            f"{len(danger)} dangerous rate policy configuration(s): {danger[0].get('code', '?')}",
            details,
        )
    return Assessment(HealthState.HEALTHY, "policies within safety floors", details)


def assess_bus(bus: EventBus, baseline: dict[str, int] | None) -> Assessment:
    """Bus health from queue+counter deltas. CONTROL-PLANE drops (lost
    acks — permanent plugin harm) FAIL the bus; ordinary drops or
    unattributed cancels (bounded degradation under flood) degrade it.
    A ``None`` baseline establishes the floor without firing."""
    stats = bus.stats()
    details: dict[str, Any] = {"snapshot": dict(stats)}
    if baseline is None:
        return Assessment(HealthState.HEALTHY, "baseline pass", details)
    control_lost = stats.get("control_dropped", 0) - baseline.get("control_dropped", 0)
    dropped = stats.get("dropped", 0) - baseline.get("dropped", 0)
    cancels = stats.get("unattributed_cancels", 0) - baseline.get("unattributed_cancels", 0)
    if control_lost > 0:
        return Assessment(
            HealthState.FAILED,
            f"{control_lost} control-plane event(s) dropped — the dispatcher is "
            "wedged (acks lost, plugin waits will falsely time out)",
            details,
        )
    if dropped > 0 or cancels > 0:
        return Assessment(
            HealthState.DEGRADED,
            f"{dropped} event(s) dropped, {cancels} unattributed cancel(s) since "
            "the last pass (bounded degradation under load)",
            details,
        )
    return Assessment(HealthState.HEALTHY, "no event losses", details)


def assess_database(telemetry_stats: dict[str, int], baseline: dict[str, int] | None) -> Assessment:
    """Database health from failure counters: the telemetry pipeline's
    write failures + lost critical records (always on), plus the DB
    boundary telemetry's error count when that instrumentation is
    enabled (the evaluator merges it in as ``db_errors``). A ``None``
    baseline establishes the floor without firing."""
    details: dict[str, Any] = {"snapshot": dict(telemetry_stats)}
    if baseline is None:
        return Assessment(HealthState.HEALTHY, "baseline pass", details)
    failures = telemetry_stats.get("ordinary_db_failures", 0) - baseline.get(
        "ordinary_db_failures", 0
    )
    lost = telemetry_stats.get("critical_lost", 0) - baseline.get("critical_lost", 0)
    boundary = telemetry_stats.get("db_errors", 0) - baseline.get("db_errors", 0)
    if failures > 0 or lost > 0 or boundary > 0:
        return Assessment(
            HealthState.DEGRADED,
            f"{failures} telemetry write failure(s), {lost} critical record(s) lost, "
            f"{boundary} DB boundary error(s) since the last pass — the store is "
            "not accepting work reliably",
            details,
        )
    return Assessment(HealthState.HEALTHY, "writes landing", details)


async def assess_workspace_signals(
    signals: SignalsRepository, *, pending_threshold: int, oldest_after_s: float
) -> Assessment:
    """Signal-outbox health: pending signals beyond the count threshold,
    or the OLDEST pending past the age threshold, mean delivery has
    stalled (the reconciler sweeps every 30s — persistence beyond that
    is a genuine stall, not a pause)."""
    rows = await signals.pending(pending_threshold + 1)
    now = time.time()
    oldest = max((now - float(row.created_at) for row in rows), default=0.0)
    details = {"pending": len(rows), "oldest_pending_age_s": round(oldest, 1)}
    stalled = len(rows) > pending_threshold or oldest > oldest_after_s
    if stalled:
        return Assessment(
            HealthState.DEGRADED,
            f"signal delivery stalled: {len(rows)} pending, oldest {oldest:.1f}s old",
            details,
        )
    return Assessment(HealthState.HEALTHY, f"{len(rows)} signals pending", details)


async def stalled_runs(
    workspaces: WorkspaceRepository, *, stall_after_s: float
) -> list[dict[str, Any]]:
    """Chain runs stuck in ``running`` past the stall budget (read-only
    over ``chain_runs``): the reconciler fails boot-interrupted runs at
    startup, so a run this old is either repair-missed or abandoned —
    the operator's explicit retry call either way."""
    runs = await workspaces.chain_runs(status="running")
    now = time.time()
    return [run for run in runs if now - float(run.get("created_at") or now) > stall_after_s]
