# Task Runner integration addendum (binding, 2026-12-04)

> **Status: the binding contract for the Task Runtime's integration
> work on `feat/task-runner`.** Reconciled from the ChatGPT design
> consultation (the project's custom GPT, "Implementation plan review
> (3)") against the shipped engine. Where the consultation guessed at
> the shipped shapes, this document states the real ones; where the
> consultation left trade-offs open, this document decides. The
> engine's own contract lives in
> `docs/plans/task-runner-design-contract.md`; this addendum extends
> it with the recurrence, wiring, persistence, Overseer, and canary
> contracts. Phases of implementation follow §19's stages, all on
> this branch.

## 0. Reconciliation decisions (consultation → shipped reality)

| Consultation shape | Binding shape (this document) |
| --- | --- |
| `ConcurrencyScope` enum | the `CONCURRENCY_SCOPES` frozenset: `concurrency_scope: str` ∈ {"plugin", "account", "plugin_account", "definition"} |
| `concurrency_bound`, `timeout_s` policy fields | `max_concurrency: int \| None`, `timeout: float \| None` (shipped `TaskExecutionPolicy`) |
| `workspace_compatible`, `resumable` on the policy | they are `TaskDefinition` fields, and stay there |
| `result_schema` | `output_schema` |
| `TaskDefinitionRef` | the shipped `TaskReference(plugin_id, task_id, version)` — reused, not duplicated |
| `TaskSubmission(accepted, rejection_reason)` | the shipped `TaskSubmission(execution_id, status)` with `status` ∈ SUBMISSION_STATES; rejection is `status == REJECTED` (the reason rides the execution record and outcome) |
| `ctx.cancellation.checkpoint()` | `ctx.cancellation.raise_if_requested()` / `await ctx.cancellation.wait()` |
| `overseer.register_health_source(name, source)` | `evaluator.bind("task_runtime", source)` plus the `MONITORED_COMPONENTS` entry `("task_runtime", "service", ("database", "scheduler"))` |
| `ctx.tasks` floating surface | a `tasks` member on the plugin toolbox (`PluginServices` protocol + `CogServices` implementation) |
| typed `TaskExecutionRecord` repository | the shipped dict-based `TaskExecutionRepository` (create/transition/get/recent/recoverable/max_id) |
| schedules table unnumbered | migration **v21**: `task_schedules`, plus `schedule_id`/`occurrence_number` columns on `task_executions` |
| separate occurrence-history table | deferred: rejected/skipped occurrences live in the schedule row's counters and the event stream; a dedicated table is a documented future extension if diagnostics demand it |
| sync `runner.submit()` | **`submit()` becomes awaitable** in the wiring wave — durable acceptance requires the caller to await the initial trail row; the engine's 35 runner tests adapt with it |
| `recurrence_allowed` on the policy | on `TaskDefinition` (a capability, like `workspace_compatible`) |

Two implementation details from the consultation survive reconciliation
as protected invariants (§10.3, §9.5): **durable acceptance before
dispatch**, and **stable occurrence identity**.

---

# 1. Architectural decisions and invariants

This addendum extends the shipped Task Runtime. It does not redesign
the engine. The existing implementation remains authoritative for:
definition registration and versioned resolution, request validation,
the ten-state lifecycle and LEGAL_TRANSITIONS, priority dispatch,
scoped admission, cooperative cancellation, explicit retry, outcomes,
and lifecycle event publication.

## 1.1 Three distinct identities

| Object | Represents | Lifetime |
| --- | --- | --- |
| `TaskDefinition` | reusable plugin-owned operation | until deactivation or versioned replacement |
| `TaskSchedule` | a recurring instruction to create executions | until completion, cancellation, or deactivation |
| `TaskExecution` | one invocation of a registered definition | one lifecycle, one or more attempts |

~~~text
TaskDefinition
    │
    ├── TaskExecution 1
    ├── TaskExecution 2
    │
    └── TaskSchedule
          ├── Occurrence 1 → TaskExecution 3
          ├── Occurrence 2 → TaskExecution 4
          └── Occurrence 3 → TaskExecution 5
~~~

A schedule never executes a callable itself; it produces task
requests that enter the existing Task Runner. An execution never owns
its recurrence. A definition never holds mutable scheduling state.

## 1.2 Non-negotiable rules

1. One Task Runner, one authoritative execution dispatch mechanism.
2. Plugins never create polling loops or schedulers (design contract §6.2 — strict).
3. Recurrence is Core-owned and submits through the same runner API as direct submissions.
4. A recurrence occurrence creates a new execution identity.
5. Retry attempts belong to an execution; recurrence belongs to a schedule.
6. A rejected occurrence is not a failed execution.
7. Workspace workflows reference definitions and create executions through the same submission interface.
8. Discord API pacing stays owned by the outbound scheduler and limiter; the runner never bypasses that pipeline.
9. Persistence never performs synchronous database work on the dispatch worker.
10. The Overseer observes health; it never schedules or executes tasks.
11. Shutdown stops future scheduling before it reaps active executions.

---

# 2. Recurrence architecture

## 2.1 Declaration site

Three approaches were considered: a definition-level recurrence
policy (couples reusable behavior to one schedule), a per-submission
recurrence parameter (blurs execution and scheduling lifecycles),
and a separate `TaskSchedule` primitive.

**Decision: the separate `TaskSchedule` primitive.** A definition may
declare that recurrence is *allowed*; a schedule declares *how* and
*when*. The same definition can be submitted once manually, driven by
a workspace workflow, scheduled every 30 seconds by one schedule and
every hour by another, against different accounts — none of which
mutates the definition.

## 2.2 Definition-level capability

`TaskDefinition` gains one field:

~~~python
@dataclass(frozen=True, slots=True)
class TaskDefinition:
    # ... shipped fields unchanged ...
    recurrence_allowed: bool = False
~~~

`recurrence_allowed` is an authorization, not a configuration: it
means the definition may be referenced by a persistent schedule, its
callable tolerates repeated invocation, and Core may create multiple
executions of it. A schedule referencing a definition without the
capability is rejected at schedule creation. Default `False` —
scheduling a task is as explicit as retrying one.

---

# 3. TaskSchedule contract

## 3.1 Schedule identity

A schedule has its own stable `schedule_id`, distinct from task ids
and execution ids. It references the definition through the shipped
`TaskReference` — **pinned to the version it was created against**.

~~~python
@dataclass(frozen=True, slots=True)
class TaskScheduleRef:
    schedule_id: str
~~~

If a plugin replaces a definition (the registry's `replace` with a
strictly higher version), existing schedules must not silently start
invoking the new callable. When the pinned version is no longer
resolvable (the registry raises `VersionMismatch` on
`resolve_reference`), the schedule moves to BLOCKED and emits a
definition-unavailable event; no silent substitution, no arbitrary
invocation. Migration to a new version is an explicit operator
action.

## 3.2 Recurrence configuration

~~~python
from datetime import datetime
from enum import StrEnum


class RecurrenceMode(StrEnum):
    FIXED_DELAY = "fixed_delay"
    FIXED_RATE = "fixed_rate"


class MisfirePolicy(StrEnum):
    SKIP = "skip"
    COALESCE = "coalesce"


class ScheduleFailurePolicy(StrEnum):
    CONTINUE = "continue"
    PAUSE = "pause"
    STOP = "stop"


class ScheduleRejectionPolicy(StrEnum):
    RETRY = "retry"
    PAUSE = "pause"
    STOP = "stop"


@dataclass(frozen=True, slots=True)
class Recurrence:
    every_s: float
    mode: RecurrenceMode = RecurrenceMode.FIXED_DELAY
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    misfire_policy: MisfirePolicy = MisfirePolicy.COALESCE
    rejection_policy: ScheduleRejectionPolicy = ScheduleRejectionPolicy.RETRY
    failure_policy: ScheduleFailurePolicy = ScheduleFailurePolicy.CONTINUE
    max_dispatch_backoff_s: float = 300.0
    max_consecutive_rejections: int = 5
~~~

Validation: `every_s > 0`; `max_dispatch_backoff_s > 0`;
`max_consecutive_rejections > 0`; `ends_at` (if given) after
`starts_at`; datetimes timezone-aware; the referenced definition must
permit recurrence. UTC for persisted schedule state; monotonic time
only for in-process waits — monotonic values are never persisted.

## 3.3 Schedule record

~~~python
class TaskScheduleState(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    BLOCKED = "blocked"


@dataclass(frozen=True, slots=True)
class TaskSchedule:
    schedule_id: str
    definition: TaskReference
    plugin_id: str
    account_id: str | None
    payload: Mapping[str, Any]
    recurrence: Recurrence
    retry_policy: RetryPolicy | None
    state: TaskScheduleState
    created_at: datetime
    next_run_at: datetime | None
    occurrence_count: int
    consecutive_rejections: int
    last_execution_id: str | None
    last_outcome_state: TaskExecutionState | None
~~~

The persisted representation additionally carries: schedule revision,
last-scheduled and last-dispatched timestamps, last rejection reason,
last schedule error, updated timestamp, and an optional correlation
reference when a workspace created the schedule. Payload
serialization follows the shipped `TaskRequest` rules — no arbitrary
Python objects are persisted.

## 3.4 Ownership

Every schedule belongs to the plugin that registered the definition.
Creators may be the plugin itself, an authorized interface operation,
a workspace workflow, or an authorized Core service — `created_by`
and `plugin_id` are separate concepts; a workspace-created schedule
never transfers definition ownership.

---

# 4. The scheduling API

Exposed through the runner's public facade — never a second
execution authority. The plugin-facing surface derives `plugin_id`
from the authenticated plugin context and never accepts
caller-supplied ownership.

~~~python
class TaskSchedulingService(Protocol):
    async def schedule(
        self,
        task_id: str,
        *,
        payload: Mapping[str, Any],
        recurrence: Recurrence,
        account_id: str | None = None,
        retry_policy: RetryPolicy | None = None,
        schedule_id: str | None = None,
    ) -> ScheduleSubmission: ...

    async def cancel_schedule(
        self, schedule_id: str, *, cancel_running: bool = False,
    ) -> ScheduleOperationResult: ...

    async def pause_schedule(self, schedule_id: str) -> ScheduleOperationResult: ...
    async def resume_schedule(self, schedule_id: str) -> ScheduleOperationResult: ...
    async def get_schedule(self, schedule_id: str) -> TaskSchedule | None: ...
    async def list_schedules(
        self,
        *,
        plugin_id: str | None = None,
        account_id: str | None = None,
        state: TaskScheduleState | None = None,
        limit: int = 100,
    ) -> tuple[TaskSchedule, ...]: ...
~~~

~~~python
@dataclass(frozen=True, slots=True)
class ScheduleSubmission:
    accepted: bool
    schedule_id: str | None
    state: TaskScheduleState | None
    next_run_at: datetime | None
    rejection_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ScheduleOperationResult:
    accepted: bool
    schedule_id: str
    state: TaskScheduleState | None
    reason: str | None = None
~~~

Schedule creation is rejected when: the definition is missing or its
version unavailable; recurrence is not permitted; the caller does not
own the definition; the account is invalid; the runner is stopping;
the payload fails validation; or the schedule cannot be persisted.
Rejection rides `ScheduleSubmission` (the `TaskSubmission` pattern —
policy refusals are responses, not exceptions); unexpected
infrastructure failures may raise typed exceptions. Cancel/pause/
resume are idempotent — operating on an already-terminal schedule
returns the existing state as accepted.

---

# 5. Timing semantics

## 5.1 Fixed delay (the default)

`next_run_at = previous_terminal_at + every_s` — computed after the
previous occurrence reaches a terminal state. Naturally prevents
overlap for one schedule; execution duration contributes to the
period. Appropriate for heartbeats and polling.

## 5.2 Fixed rate

`next_run_at = previous_scheduled_at + every_s` — stable wall-clock
cadence; risks overlap and accumulated missed occurrences. For
fixed-rate schedules, **at most one active occurrence per schedule by
default**: when the previous occurrence is still active at the next
due time, apply the misfire policy and record the skip; never start a
concurrent occurrence, never accumulate an unlimited backlog.

## 5.3 Misfire behavior

| Policy | After downtime or an overdue occurrence |
| --- | --- |
| SKIP | discard missed occurrences; compute the next future time |
| COALESCE | at most one occurrence representing the missed interval(s), then resume cadence |

**COALESCE is the default.** A 60-second schedule offline for ten
minutes produces one catch-up run, not ten. No burst replay. The
missed/coalesced count is exposed in schedule diagnostics.

## 5.4 Clock handling

UTC wall-clock for persisted state; monotonic for in-process sleeps
and deadlines. After restart: read persisted `next_run_at`, compare
with current UTC, apply the misfire policy, recalculate, submit
through the normal runner path. `asyncio.sleep(every_s)` is never the
source of schedule truth — it loses position on restart.

---

# 6. Rejection and failure semantics

Two distinct failure places, never conflated: the runner refuses the
request, or the runner accepts it and the execution fails.

| Condition | Execution created? | RetryPolicy applies? | Schedule policy applies? |
| --- | --- | --- | --- |
| invalid / missing definition | No | No | stop or block |
| definition deactivated | No | No | stop or block |
| runner stopping | No | No | pause |
| admission refusal before acceptance | No | No | rejection policy |
| callable raises | Yes | Yes | failure policy after attempts |
| callable times out | Yes | if `timeout_retryable` | failure policy after attempts |
| cooperative cancellation | Yes | no (default) | failure policy only if cancellation counts as failure |
| success | Yes | No | normal recurrence |

A rejected request has no `task_executions` row — it never entered
the lifecycle. It still produces a schedule-level diagnostic event.

**Admission refusal is not rejection.** Scoped admission
(semaphores) parks accepted-and-queued work; that is the shipped
runner contract. Rejection happens only at acceptance: queue capacity
(the queue bound introduced with persistence), runner stopping,
non-waiting admission rules, invalid targets, ineligible definitions.
Busy concurrency bounds never reject — they queue.

## 6.1 Rejection policy (default RETRY)

On a transient rejection: keep the schedule ACTIVE, record the
reason, increment `consecutive_rejections`, back off exponentially
(`min(2 ** rejection_count, max_dispatch_backoff_s)` with jitter —
no synchronized retry storms), resubmit through the same runner,
reset the counter on acceptance. Beyond
`max_consecutive_rejections`: the schedule moves to BLOCKED, a
critical diagnostic is emitted, the Overseer is notified through the
health integration, and resumption requires an explicit operation. An
active schedule is never silently discarded. Permanent rejections
(missing definition version) move directly to BLOCKED or CANCELLED.

## 6.2 Failure policy (after a terminal outcome)

| Final outcome | CONTINUE | PAUSE | STOP |
| --- | --- | --- | --- |
| SUCCEEDED | continue | continue | continue |
| FAILED | next occurrence | pause | cancel |
| TIMED_OUT | next occurrence | pause | cancel |
| CANCELLED | configured outcome | pause if unsuccessful | cancel |
| INTERRUPTED | treat as failure | pause | cancel |

Success never triggers PAUSE or STOP. CONTINUE is the default
(intermittent failure is normal for recurring work); PAUSE exists for
operations where repeated failure has harmful side effects.

## 6.3 Schedule cancellation

Cancelling a schedule: no new occurrences; a pending dispatch retry
is cancelled; a queued occurrence is cancelled if it has not started;
a running execution is NOT force-stopped unless `cancel_running=True`
— which routes through the runner's normal cooperative cancellation.

---

# 7. RetryPolicy interaction

~~~text
TaskSchedule
    ├── Occurrence 1
    │     └── TaskExecution (attempt 1 → failed; attempt 2 → succeeded)
    ├── Occurrence 2
    │     └── TaskExecution (attempt 1 → failed)
    └── Occurrence 3
          └── TaskExecution (attempt 1 → succeeded)
~~~

Every occurrence receives the schedule's `RetryPolicy`; each
occurrence has its own attempt count; a retry never advances the
recurrence interval; a rejected occurrence consumes no attempt;
schedule-level dispatch backoff is independent of task retry backoff.

---

# 8. Definition replacement and deactivation

The registry's shipped semantics govern: `replace` requires a
strictly higher version; `resolve_reference` raises `VersionMismatch`
when the reference is newer than the registry, and the schedule-side
rule mirrors it — a pinned version that no longer resolves BLOCKS the
schedule (§3.1).

Plugin deactivation must stop future recurrence:

1. mark the plugin deactivating; reject new submissions from it;
2. pause or cancel its schedules per deactivation policy (default: cancel future recurrence);
3. stop pending schedule dispatch retries;
4. apply the plugin's execution drain/cancel policy within its bound;
5. unregister definitions (`deactivate_plugin`).

A permanently removed plugin's schedules end CANCELLED or BLOCKED
with an explicit reason. Schedule history is never deleted.

---

# 9. Persistence and recovery

## 9.1 A dedicated schedules table — migration v21

Execution rows record what happened; schedule rows describe what is
intended next. A terminal execution row cannot tell the runtime
whether a schedule was paused, cancelled, what its next run time is,
its mode, its failure policy, or whether a rejection retry is
pending. `recoverable()` stays responsible for execution recovery,
not schedule reconstruction.

Migration **v21** adds:

~~~sql
CREATE TABLE task_schedules (
    schedule_id TEXT PRIMARY KEY,
    plugin_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    definition_version INTEGER NOT NULL,
    account_id TEXT,
    payload_json TEXT NOT NULL,
    recurrence_json TEXT NOT NULL,
    retry_policy_json TEXT,
    state TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    next_run_at TEXT,
    last_scheduled_at TEXT,
    last_dispatched_at TEXT,
    occurrence_count INTEGER NOT NULL DEFAULT 0,
    consecutive_rejections INTEGER NOT NULL DEFAULT 0,
    last_execution_id TEXT,
    last_outcome_state TEXT,
    last_rejection_reason TEXT,
    last_error TEXT,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX idx_task_schedules_due ON task_schedules(state, next_run_at);
CREATE INDEX idx_task_schedules_plugin ON task_schedules(plugin_id, state);
CREATE INDEX idx_task_schedules_account ON task_schedules(account_id, state);
~~~

and adds the occurrence identity columns to `task_executions`:

~~~sql
ALTER TABLE task_executions ADD COLUMN schedule_id TEXT;
ALTER TABLE task_executions ADD COLUMN occurrence_number INTEGER;
CREATE UNIQUE INDEX idx_task_executions_occurrence
    ON task_executions(schedule_id, occurrence_number);
~~~

The unique index is the duplicate-dispatch guard: recovery cannot
create a second execution for one occurrence. The runtime-generated
idempotency key for an occurrence is
`schedule:{schedule_id}:occurrence:{n}` — stable across recovery
attempts, and never a substitute for the occurrence identity itself.

**Occurrence history beyond the execution link** (rejected or
skipped occurrences, which have no execution row): carried by the
schedule row's counters and the event stream in this wave. A
dedicated `task_schedule_occurrences` table is a documented future
extension if diagnostics demand per-occurrence history — not needed
for the canary's acceptance.

## 9.2 What survives restart

| Data | Persisted? | Recovery |
| --- | --- | --- |
| definitions | registry/bootstrap | re-registered from plugins |
| active schedules | yes | reload, recalculate due time |
| paused schedules | yes | remain paused |
| cancelled / completed schedules | yes | remain terminal |
| queued executions | yes | revalidate and recover per existing policy |
| running executions | yes | INTERRUPTED unless a safe recovery contract exists |
| retry attempt history | yes | preserved |
| pending schedule rejection retry | yes | recalculated from persisted retry time |
| in-memory timers | no | rebuilt from schedule rows |

## 9.3 Recovery sequence

At bootstrap: construct the runner and dependencies → register
definitions → resolve persisted schedules against them → BLOCK
schedules whose definitions are unavailable → load active and paused
schedules → recover executions through the existing repository →
reconcile incomplete occurrences with execution records (the unique
index arbitrates) → apply the misfire policy → rebuild the in-memory
timer structure → enable schedule dispatch only after runtime
readiness. Schedules never activate before their definitions are
registered.

## 9.4 Crash consistency

The honest contract: **at-least-once dispatch with duplicate
prevention at the runtime boundary** — stable occurrence identity,
unique constraints, idempotency keys, execution-to-occurrence
mapping, recovery reconciliation, and plugin-level idempotency for
external side effects where the plugin needs them. Exactly-once
execution of arbitrary external operations is not promised by
SQLite records alone.

---

# 10. Persistence wiring

The repository exists (`create`, `transition`, `get`, `recent`,
`recoverable`, `max_id` — dict-based entries); the runner does not
write to it yet. Stage 1 wires it.

## 10.1 Persisted transitions

| Transition | Persist? | Reason |
| --- | --- | --- |
| SUBMITTED → QUEUED | yes (with the durable create, §10.3) | establish the accepted execution |
| SUBMITTED → REJECTED | yes | preserve rejection diagnostics |
| QUEUED → RUNNING | yes | establish dispatch |
| QUEUED → CANCELLED | yes | cancellation before execution |
| RUNNING → CANCEL_REQUESTED | yes | the cancellation request |
| RUNNING → SUCCEEDED / FAILED / TIMED_OUT | yes | final outcomes |
| CANCEL_REQUESTED → CANCELLED | yes | cancellation completion |
| RUNNING → INTERRUPTED | yes | shutdown/crash recovery |
| attempt boundaries | yes | retry history |

## 10.2 The bounded writer

No repository method is called synchronously on the dispatch worker.
The runtime owns one bounded persistence writer queue:

~~~python
class TaskExecutionPersistence(Protocol):
    def enqueue_nowait(self, command: ExecutionPersistenceCommand) -> bool: ...
    async def flush(self, timeout: float) -> bool: ...
    @property
    def queue_depth(self) -> int: ...
~~~

The dispatch path only enqueues; it never awaits a transaction.

## 10.3 Durable acceptance, then eventual persistence (the protected invariant)

~~~text
submission → initial task_executions row committed → acceptance response
                (every later transition → bounded writer → eventual row update)
~~~

`submit()` becomes awaitable in the wiring wave: the caller awaits
an acceptance issued only after the initial record is durably
created. This adds asynchronous database latency to submission and
touches the runner's 35 existing tests — accepted deliberately. It
does not put synchronous database work on the dispatch worker.

If the initial record cannot be committed, the submission is
rejected and nothing dispatches. If the writer queue fills:
persistence health degrades, new work stops being accepted, dispatch
pauses until persistence recovers, a critical diagnostic fires, and a
terminal transition is never silently dropped while reporting
healthy. A bounded queue over a permanently stalled consumer fails
closed — by design.

---

# 11. Plugin-facing wiring

## 11.1 The route

The plugin toolbox (`PluginServices` protocol, `CogServices`
implementation) gains a `tasks` member. The plugin passes only the
task id, payload, and policies — `plugin_id`, the callable, the
version, and all internal state resolve from the authenticated
plugin context and the registry.

~~~python
class PluginTaskService(Protocol):
    async def submit(
        self,
        task_id: str,
        *,
        payload: Mapping[str, Any],
        account_id: str | None = None,
        retry_policy: RetryPolicy | None = None,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
    ) -> TaskSubmission: ...

    async def wait(self, execution_id: str, *, timeout: float | None = None) -> TaskOutcome | None: ...
    async def get(self, execution_id: str) -> TaskExecutionState | None: ...
    async def cancel(self, execution_id: str) -> bool: ...
    async def schedule(
        self,
        task_id: str,
        *,
        payload: Mapping[str, Any],
        recurrence: Recurrence,
        account_id: str | None = None,
        retry_policy: RetryPolicy | None = None,
        schedule_id: str | None = None,
    ) -> ScheduleSubmission: ...
~~~

## 11.2 Rejection reaches the plugin as a response

~~~python
submission = await ctx.tasks.submit("heartbeat", payload={"source": "ping"})
if submission.status is TaskExecutionState.REJECTED:
    LOG.warning("heartbeat submission rejected (%s)", submission.execution_id)
    return
~~~

Policy refusals stay responses (the shipped `TaskSubmission` shape);
typed exceptions are reserved for infrastructure failures.

## 11.3 Submission from event handlers

A handler may submit in response to an event but must not await task
completion unless the calling operation genuinely depends on the
result — handlers stay short-lived; the callable does the work under
the runner's lifecycle.

---

# 12. TaskContext approved services

The shipped `TaskContext` (execution_id, plugin_id, task_id,
`cancellation: CancellationToken`, account_id, correlation_id,
workspace_execution_id) gains the services facade at wiring — never
the whole container, never the unrestricted toolbox.

~~~python
@dataclass(frozen=True, slots=True)
class TaskServices:
    discord: PluginServices          # the paced pipeline — the ONLY Discord route
    workspace: WorkspaceReadService  # read-only, where authorized
    data: PluginDataStore            # the (account, plugin) persistent store
    events: TaskEventPublisher       # approved plugin/task events only
~~~

| Service | Expose? | Contract |
| --- | --- | --- |
| paced Discord operations | yes | through the existing scheduler and limiter |
| workspace reads | yes, where authorized | read-only view |
| workspace mutation | not by default | through workspace orchestrator APIs |
| plugin data (cooldown_/state_) | yes | existing isolation applies |
| logging | yes | execution metadata attached |
| event publication | restricted | approved events; lifecycle events cannot be forged |
| cancellation token | yes | `raise_if_requested()` / `wait()` |
| registry mutation | no | registration belongs to plugin lifecycle |
| runner internals | no | no queue or semaphore access |
| raw Discord client | no | never |

The pacing invariant: the runner decides **when the task executes**;
the outbound pipeline decides ** when Discord operations may send**.
Rate-limit logic never moves into the runner.

Cancellation checkpoints use the shipped token API:

~~~python
async def heartbeat(ctx: TaskContext, payload: Mapping[str, Any]) -> Mapping[str, Any]:
    ctx.cancellation.raise_if_requested()
    # ... bounded local work ...
    ctx.cancellation.raise_if_requested()
    return {"ok": True}
~~~

---

# 13. Bootstrap and runtime ownership

The `Framework` (core/bootstrap.py) owns construction: it builds the
registry, the repositories, the writer, and ONE Task Runner. Plugins
receive the scoped `tasks` facade; interfaces receive a control
facade; the Overseer receives a read-only health source. No plugin,
interface, or Overseer component constructs its own runner.

The runner's constructor grows with the wiring (persistence and
schedule repositories join the shipped `registry, bus, max_running,
max_per_plugin, max_per_account` shape) — one constructor, extended,
never a second application container.

## 13.1 Startup order

persistence + migrations → bus → core managers and account services →
registry → the runner, non-dispatching → plugins load and register
definitions → resolve persisted schedules → recover executions →
reconcile occurrences → bind the Overseer health source → start
dispatch and scheduling → mark readiness → enable submission. The
runner dispatches nothing before definitions, persistence, and
services are ready.

## 13.2 Shutdown order (the reverse for accepting work)

mark stopping → reject submissions → stop schedule timers → cancel
pending schedule retries → stop dispatching → drain active executions
within the deadline → request cooperative cancellation for the rest →
await bounded termination → persist final/interrupted states → flush
the writer → publish final health → release resources. The bus and
database outlive the runner's shutdown protocol — never the reverse.

---

# 14. Overseer health integration

The Overseer consumes a read-only source through the existing
binding:

~~~python
MONITORED_COMPONENTS += (
    ("task_runtime", "service", ("database", "scheduler")),
)
# at bootstrap:
framework.overseer.evaluator.bind("task_runtime", runner.health_source)
~~~

~~~python
@dataclass(frozen=True, slots=True)
class TaskRunnerHealth:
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
~~~

The snapshot is cheap: counters and timestamps live in memory; the
repository is queried only for deep diagnostics. `last_event_at`
alone never establishes health — an idle runner is legitimately
quiet. Health semantics: STOPPED (intentional) / STARTING / HEALTHY;
DEGRADED on queue growth beyond threshold, persistence queue
approaching capacity, repeated schedule rejections, blocked
schedules; CRITICAL on a stalled persistence writer, a dead dispatch
worker, or accepting work without dispatching. The Overseer never
manipulates the dispatch queue — lifecycle actions (pause/resume
dispatch, stop) go through a public control surface.

---

# 15. Event contract

The shipped `TaskExecution*` family is unchanged. Schedule events are
added, not overloaded onto execution events, following the same
construction pattern as the execution family:

~~~text
TaskScheduleCreated, TaskScheduleDue, TaskScheduleOccurrenceSubmitted,
TaskScheduleOccurrenceRejected, TaskSchedulePaused, TaskScheduleResumed,
TaskScheduleBlocked, TaskScheduleCancelled, TaskScheduleCompleted,
TaskScheduleMisfire
~~~

Event identity fields: schedule_id, plugin_id, task_id, account_id,
occurrence_number, scheduled_for, rejection_reason,
consecutive_rejections, next_retry_at, correlation_id. The full
payload is never emitted. Publication stays `publish_nowait` — the
dispatch worker never awaits subscribers; the bus is never the
persistence source of truth; a subscriber failure never reverses a
successful execution; events fire after the in-memory transition and
after the persistence command is enqueued.

---

# 16. The ping canary

The canary proves the complete integration with zero Discord
outbound operations. It is the real production plugin (plugins/ping),
not a test harness. Its only work: one local log line, one
plugin-owned heartbeat event, one small typed result.

## 16.1 The setting

~~~python
settings: ClassVar[tuple[Setting, ...]] = (
    Setting("heartbeat_enabled", "bool", False, "h"),
)
~~~

Default OFF — the live-debug boot and the suite discover ping, and a
default-on heartbeat would inject background activity into
deterministic tests. The setting is (account, plugin) scoped per the
existing configuration model; a setting change never auto-activates a
deactivated plugin.

## 16.2 The definition

~~~python
async def heartbeat(ctx: TaskContext, payload: Mapping[str, Any]) -> Mapping[str, Any]:
    ctx.cancellation.raise_if_requested()
    LOG.info("ping heartbeat execution=%s account=%s", ctx.execution_id, ctx.account_id)
    await ctx.services.events.publish(PingHeartbeat(
        execution_id=ctx.execution_id,
        plugin_id=ctx.plugin_id,
        account_id=ctx.account_id,
    ))
    ctx.cancellation.raise_if_requested()
    return {"ok": True}


HEARTBEAT = TaskDefinition(
    id="heartbeat",
    name="Heartbeat",
    callable=heartbeat,
    plugin_id="ping",
    version=1,
    execution_policy=TaskExecutionPolicy(
        concurrency_scope="definition",
        max_concurrency=1,
        timeout=5.0,
        requires_account=False,
    ),
    recurrence_allowed=True,
    resumable=False,
)
~~~

Local-only. No Discord send, reaction, or DM — ever.

## 16.3 Activation

At plugin enable: register the definition → read
`heartbeat_enabled` → false: no schedule; true: create exactly one
recurring schedule with a stable id
(`ping:{account-or-global-scope}:heartbeat`), reconciling with any
existing schedule — never a duplicate on re-init. Deactivation
(setting→false, or plugin unload): `cancel_schedule(...,
cancel_running=False)` — a running local-only occurrence may finish;
no future occurrence is submitted. Reactivation: re-resolve the
definition, create or resume exactly one schedule; a permanently
cancelled schedule is never silently revived.

~~~python
submission = await ctx.tasks.schedule(
    "heartbeat",
    payload={"source": "ping"},
    recurrence=Recurrence(
        every_s=30.0,
        mode=RecurrenceMode.FIXED_DELAY,
        failure_policy=ScheduleFailurePolicy.CONTINUE,
        rejection_policy=ScheduleRejectionPolicy.RETRY,
    ),
    schedule_id=stable_heartbeat_schedule_id,
)
~~~

The 30-second interval is acceptance-test configuration, not a
product requirement.

---

# 17. Canary acceptance checklist

Accepted only when every category passes against the real bootstrap.

**17.1 Registration and settings** — the definition registers and
resolves through the registry; the version is visible in diagnostics;
`heartbeat_enabled` defaults false; disabled creates no schedule;
enabled creates exactly one; re-init creates no duplicate.

**17.2 Submission and execution** — the schedule creates requests
through the normal runner path; the definition resolves; the callable
receives a valid `TaskContext`; it runs through the central runner;
one log record and one heartbeat event per successful execution; no
Discord outbound operation; no plugin-owned loop, scheduler, or
worker anywhere in the plugin.

**17.3 Events** — per occurrence: TaskScheduleDue,
TaskExecutionSubmitted, TaskExecutionQueued, TaskExecutionStarted,
TaskExecutionSucceeded, and the plugin heartbeat event are
observable; all share the execution id; schedule events carry the
schedule id and occurrence number; nothing duplicates after normal
execution.

**17.4 Persistence** — after at least three iterations: one schedule
row; each accepted occurrence has a distinct execution id with a
corresponding `task_executions` row; terminal SUCCEEDED states;
`next_run_at` advances; no terminal row is overwritten by a later
recurrence; no callable is persisted; the writer queue drains.

**17.5 Overseer** — the health source binds; state reports HEALTHY
while operational; queue/running/scheduled counts and persistence
depth are visible; timestamps advance; a deliberately blocked
schedule degrades health; a writer failure is never reported healthy;
an idle healthy runner is never falsely unhealthy.

**17.6 Deactivation** — disabling the setting cancels the schedule;
no further occurrence; a running occurrence finishes; repeated
cancellation is idempotent; the schedule stays visible as cancelled;
re-enabling creates or resumes exactly one; plugin unload stops
future recurrence.

**17.7 Shutdown and restart** — shutdown rejects submissions, stops
timers and retries, reaps the running occurrence, flushes the writer
within the deadline, and reaches valid terminal/interrupted states;
schedule state survives restart; restart creates no duplicate
schedules and applies the misfire policy; the Overseer receives the
final health state before its dependencies shut down.

**17.8 Failure injection** — unknown task id (blocked or rejected,
no invocation); unavailable definition version (blocked, no
substitution); runner stopping (recurrence pauses); temporary queue
refusal (bounded retry with diagnostic); callable raises (execution
FAILED, failure policy applies); callable times out (TIMED_OUT,
retry only if configured); writer stalls (health degrades,
fail-closed admission); subscriber raises (execution stays
successful, diagnostic recorded); plugin deactivated (recurrence
stops); crash with queued execution (existing recovery); crash after
occurrence creation (reconciliation prevents duplicate dispatch).

Log lines appearing is not acceptance — the schedule, execution,
persistence, event, health, and lifecycle paths must pass together.

---

# 18. Performance contract

The quantitative layer over the design contract's §15 (its
avoid/prefer lists). The budgets below are the measurable enforcement
of that avoid-list: a regression in any budget is a design violation,
not a tuning note.

## 18.1 Budgets

| Path | Budget | Notes |
| --- | --- | --- |
| dispatch latency (accepted → callable started, empty queue) | p99 ≤ 5 ms | queue pop + permit acquisition + spawn |
| durable acceptance (submit() wall time, uncontended WAL) | p99 ≤ 25 ms | the awaited initial task_executions row |
| event-loop stall from persistence | zero, by construction | no repository call ever runs on the loop — the writer is the queued pattern `bench_db.py` proved against inline sqlite3 |
| writer drain | ≥ 1,000 transitions/s sustained | flush(5.0) drains a full default queue |
| schedule timer tick | O(log N) | a heap keyed by next_run_at; 1,000 idle active schedules < 1% of one core |
| timer resolution | 100 ms | the timer sleeps to the next due time — never busy-waits, wakes nothing when nothing is due |
| health snapshot | ≤ 1 ms | in-memory counters only; repository queries are deep diagnostics |
| event emit on the dispatch path | p99 ≤ 100 µs | publish_nowait; subscribers are never awaited |
| idle footprint | zero wakeups | empty queue + no due schedules: the dispatch worker sleeps on queue.get, the timer on the next due time |

Memory is bounded by construction: the running set by `max_running`
(default 8), the queue by `max_queued` (below), the writer by its
command bound (default 10,000).

## 18.2 The queue bound (the deferred policy, decided)

The runner phase left the queue unbounded and deferred the
queue-depth policy to persistence. It is decided here:

- `max_queued` (default 1,000 executions): submissions beyond the
  bound are REJECTED as queue-capacity refusals — the §6 rejection
  semantics, and the ScheduleRejectionPolicy path for scheduled work.
- The bound is configurable per deployment, and the Overseer's
  `queue_depth` makes approach visible long before refusal.

## 18.3 Measurement

`scripts/bench_tasks.py`, following the bench_* pattern (perf_counter
timing, BenchResult-shaped summaries, offline and deterministic —
in-memory or temp-dir SQLite, injected clocks where timing semantics
matter; wall-clock only for the latency budgets themselves). Legs:
dispatch latency, acceptance latency, writer drain and flush, timer
overhead at 1/100/1,000 schedules, health snapshot cost, event emit
cost.

The budgets are provisional until the first campaign: Stage 1's
profiling run (the bench legs plus cProfile on the dispatch path)
confirms or amends every number IN THIS SECTION before implementation
proceeds past the stage — profile first, never guess.

**First campaign (2026-12-04, Stage 1, Python 3.13, the dev
machine — scripts/bench_tasks.py):** every measured leg confirms its
budget with an order of magnitude to spare — dispatch p99 0.76 ms
(budget 5 ms), durable acceptance p99 4.52 ms (budget 25 ms), writer
drain 170,820 transitions/s (budget 1,000/s), event emit p99 1.6 µs
(budget 100 µs). The table stands as written; the timer and
health-snapshot legs remain deferred until their stages (3 and 4).

## 18.4 Posture

CI keeps the functional gate; the bench legs run on demand and in the
weekly health sweep. A budget regression blocks the stage that caused
it. Synchronous callables stay out of the contract entirely (§15.3's
disallow option — TaskCallable is async-only; no thread executor this
wave).

---

# 19. Rollout stages (all on `feat/task-runner`)

The outbound scheduler stays active throughout; the runner replaces
task dispatch only after the canary passes.

| Stage | Scope |
| --- | --- |
| 1 | execution persistence: the writer, durable acceptance, `submit()` becomes awaitable, persisted transitions, attempt history, the bench legs and the first profiling campaign |
| 2 | plugin submission: the `tasks` toolbox surface, a minimal one-shot task registered and executed through the runner, no plugin loop |
| 3 | recurrence: v21 migration, the schedule repository, timer management inside the runtime, schedule events, fixed-delay and restart recovery verified |
| 4 | Overseer: the eighth component, health source binding, failure injection, correct degradation |
| 5 | the live canary: ping heartbeat enabled in a controlled environment, every §17 category, restart recovery |
| 6 | scheduler handover — only after the canary passes: identify the scheduler's task-dispatch responsibilities, route them through the runner, keep outbound pacing and rate limiting intact, remove only the superseded path |

The migration criterion is live, observable equivalence of the
task-dispatch responsibilities — not the runner's mere existence.

---

# 20. Final decisions

| Area | Decision |
| --- | --- |
| recurrence ownership | separate Core-owned `TaskSchedule` primitive |
| definition recurrence metadata | `recurrence_allowed` capability on `TaskDefinition`, default False |
| execution identity | new execution per occurrence |
| schedule identity | stable independent `schedule_id` |
| definition reference | `TaskReference`, pinned exact version |
| default timing | fixed delay |
| fixed-rate overlap | disabled by default |
| downtime | coalesce once |
| rejected occurrence | not a failed execution; no execution row |
| transient rejection | bounded schedule-level backoff with jitter |
| repeated rejection | BLOCK the schedule, surface to the Overseer |
| execution failure | per-execution `RetryPolicy`, then the schedule failure policy |
| schedule persistence | migration v21: `task_schedules` + occurrence columns on `task_executions` |
| duplicate prevention | UNIQUE(schedule_id, occurrence_number) + generated idempotency keys |
| persistence writes | bounded async writer; durable initial acceptance |
| submission route | `await ctx.tasks.submit(...)` on the plugin toolbox |
| rejection route | the `TaskSubmission` response |
| task context | restricted, execution-scoped services facade |
| Discord sends | the existing paced pipeline, only |
| bootstrap ownership | `Framework` constructs one runner |
| Overseer | `evaluator.bind("task_runtime", source)`, read-only, control via public surface |
| canary | ping heartbeat, default off, local-only |
| scheduler migration | after live canary acceptance only |

---

# 21. Definition of done

1. A plugin registers a reusable definition.
2. A plugin submits it through `await ctx.tasks.submit(...)`.
3. The runner executes it with no plugin-owned loop.
4. The caller receives an explicit accepted/rejected result.
5. The trail records accepted and terminal lifecycle states.
6. Retry attempts stay distinguishable from recurrence occurrences.
7. A plugin creates a persistent recurring schedule.
8. Recurrence produces executions through the same runner.
9. Schedule rejection, failure, cancellation, and deactivation are observable.
10. Schedules recover correctly after restart; occurrence identity prevents duplicate dispatch.
11. Task callables receive only approved execution services.
12. Discord outbound calls still pass through the paced pipeline.
13. Workspace references definitions and coordinates executions without invoking callables directly.
14. The Overseer accurately reports Task Runtime health.
15. The ping canary passes every acceptance category.
16. The scheduler's task-dispatch responsibility migrates only after the canary passes; outbound pacing and rate limiting remain intact.

The central rule is unchanged: **the schedule decides when an
execution should be requested; the Task Runner decides whether and
how it executes.**
