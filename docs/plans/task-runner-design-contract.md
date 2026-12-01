# LibzentSuite — Central Task Runner & Task Definition Architecture

**Document type:** Architecture and contract design  
**Status:** Proposed design  
**Scope:** Core Task Runtime, plugin task registration, task definitions, centralized execution, and Workspace orchestration integration

> **Phase A complete (2026-12-01):** the code-traced feasibility map
> lives in the local knowledgebase (TASK_RUNNER_MAP_2026-12-01.md) —
> verdict HIGH, five design tensions resolved with proposed verdicts
> (§18). The Overseer lands first (its contract demands it); this
> contract is the next subsystem after it.

---

# 1. Architectural Objective

LibzentSuite needs a central task execution subsystem that allows plugins to define executable operations without requiring each plugin to implement its own task loop.

The intended model is:

1. A plugin defines its tasks.
2. The plugin registers those definitions with the Core Task Runtime.
3. The plugin submits a task request through its provided services context.
4. The central Task Runner accepts and schedules the request.
5. The runner resolves the registered definition and invokes its callable.
6. The runner manages execution lifecycle, concurrency, cancellation, outcomes, and observability.
7. Workspace mechanics can reference registered task definitions and compose them into multi-step or multi-account workflows.

The Task Runner is the single execution authority.

It must not become a collection of independent plugin runners. Nor should every plugin be responsible for creating and maintaining its own execution loop.

## 1.1 Core design principle

**Plugins define what should execute. Core determines when and how it executes.**

Plugins own task semantics and implementation.

Core owns:
- Task registration and resolution.
- Submission and admission.
- Scheduling and dispatch.
- Execution lifecycle.
- Concurrency and isolation.
- Cancellation and shutdown.
- Execution state and outcomes.
- Workspace execution coordination.
- Observability and lifecycle reporting.

The Core must not need to understand the business logic inside a plugin's callable.

---

# 2. Terminology and Component Boundaries

There is one execution subsystem, referred to throughout this document as the **Task Runner**.

The terms Task Executor and Task Runner are not separate architectural components in this design. They refer to the same central execution mechanism.

| Component | Responsibility |
|---|---|
| Task Runner | Central task execution and lifecycle authority |
| Task Registry | Stores and resolves plugin task definitions |
| Task Definition | Describes an executable operation |
| Task Request | Represents a request to execute a definition |
| Task Execution | Represents one accepted execution and its lifecycle |
| Task Context | Provides execution-scoped information and approved services |
| Workspace Orchestrator | Coordinates tasks across multiple definitions and accounts |
| Overseer | Monitors the Task Runner and its lifecycle |

These responsibilities may be implemented as separate modules or internal classes where useful, but they do not require separate execution loops or independent execution authorities.

The architecture should favor a small number of cohesive components rather than creating a class for every responsibility.

---

# 3. High-Level Architecture

```mermaid
flowchart TD
    A[Plugin] --> B[Plugin Task Definitions]
    B --> C[Task Registry]
    A --> D[Services Context]
    D --> E[Task Submission API]
    E --> F[Central Task Runner]
    C --> F
    F --> G[Admission and Scheduling]
    G --> H[Execution Lifecycle]
    H --> I[Plugin Task Callable]
    I --> J[Task Outcome]
    J --> K[Execution State and Events]

    W[Workspace Orchestrator] --> E
    W --> C
    O[Overseer] -. monitors .-> F
    O -. monitors .-> K
```

The Task Runner is shared by every plugin.

There must not be a separate scheduler or polling loop created by each plugin. A plugin may have many registered task definitions and many active executions, but they all use the same Core-managed execution mechanism.

## 3.1 Centralized does not mean sequential

Centralized execution management must not imply that every task executes sequentially.

The runner should:
- Have one authoritative scheduling and dispatch mechanism.
- Support bounded concurrent execution.
- Avoid creating a permanent polling loop for each plugin.
- Avoid creating an unbounded asyncio task for every submitted request.
- Apply concurrency limits at the appropriate scopes.
- Allow independent tasks to progress concurrently when policies permit.

A central dispatcher may use bounded workers, an asyncio queue, or another appropriate mechanism after inspecting the existing application architecture.

The important contract is one execution authority, not a particular implementation primitive.

---

# 4. Task Definition — The Core Contract

Task Definition is the most important part of this design.

It must describe an executable operation in a way that supports:
- Plugin registration.
- Direct plugin submission.
- Multiple executions of the same definition.
- Account isolation.
- Workspace composition.
- Persistence and recovery.
- Execution policy.
- Versioning and compatibility.

A task definition should be registered once and referenced many times.

It should not represent an individual execution.

## 4.1 Basic task definition

The initial concept is:

```python
TaskDefinition(
    id="collect_data",
    name="Collect Data",
    callable=collect_data,
)
```

These three fields establish the basic identity and implementation reference:

| Field | Purpose |
|---|---|
| `id` | Stable identifier used to resolve the definition |
| `name` | Human-readable task name |
| `callable` | Plugin-owned function executed by the runner |

However, these fields alone are insufficient for the complete application contract.

The definition must also describe its ownership, execution behavior, input expectations, and compatibility with Workspace orchestration.

## 4.2 Recommended definition model

Conceptual model:

```python
@dataclass(frozen=True, slots=True)
class TaskDefinition:
    id: str
    name: str
    callable: TaskCallable

    plugin_id: str
    version: int = 1

    description: str | None = None

    input_schema: type | None = None
    output_schema: type | None = None

    execution_policy: TaskExecutionPolicy = field(
        default_factory=TaskExecutionPolicy
    )

    workspace_compatible: bool = True
    resumable: bool = False
```

This is a conceptual contract, not a requirement to implement these exact Python types.

The design should avoid adding metadata that has no concrete consumer.

### Required fields

**`id`**

A stable, plugin-scoped identifier.

It is the primary reference used by:
- Task submission.
- Task Registry.
- Workspace task steps.
- Execution history.
- Logging and monitoring.
- Recovery and compatibility checks.

The ID must not change simply because the display name changes.

Task IDs should be unique within a plugin. The globally resolvable identity should be:

```python
(plugin_id, task_id)
```

Do not rely on task names as identifiers.

**`name`**

A human-readable name for interfaces, logs, and diagnostics.

Names do not need to be globally unique.

**`callable`**

The actual plugin-owned function or callable object.

The Task Runner invokes it. Plugins do not invoke their registered task definitions through their own loops.

The callable must follow the Task Callable Contract described later.

**`plugin_id`**

The owning plugin.

This is necessary for:
- Definition ownership.
- Permission checks.
- Account/plugin isolation.
- Registry namespacing.
- Lifecycle handling.
- Workspace validation.

A plugin must not be able to submit or execute another plugin's task simply by guessing its task ID.

The Core must validate ownership.

### Recommended metadata

**`version`**

Definition contract version.

Useful when a stored Workspace workflow references a definition whose input or output contract changes.

**`description`**

Optional explanatory metadata for interfaces and diagnostics.

**`input_schema` and `output_schema`**

Describe the accepted input and expected output contracts.

They should support validation at appropriate boundaries without introducing expensive validation on every internal operation when it is unnecessary.

**`execution_policy`**

Defines execution constraints and scheduling preferences. Details appear in Section 8.

**`workspace_compatible`**

Indicates whether the definition can be used as a Workspace workflow step.

This must not be treated as a security permission. Workspace authorization and target validation remain separate.

**`resumable`**

Indicates whether the task has an explicitly supported recovery/resume contract.

A normal Python callable cannot automatically resume halfway through execution. This field must only be enabled when the plugin provides a meaningful recovery strategy.

---

# 5. Task Registry

Each plugin should own its task definitions.

Core provides a central registry that indexes and resolves them.

The registry must not require plugins to create their own execution loops or maintain independent schedulers.

## 5.1 Registration model

Conceptually:

```python
class MyPlugin:
    def setup(self, ctx):
        ctx.tasks.register(
            TaskDefinition(
                id="collect_data",
                name="Collect Data",
                plugin_id=self.plugin_id,
                callable=self.collect_data,
            )
        )

        ctx.tasks.register(
            TaskDefinition(
                id="process_data",
                name="Process Data",
                plugin_id=self.plugin_id,
                callable=self.process_data,
            )
        )
```

The plugin's setup process registers definitions.

Registration should happen during plugin initialization or an explicit registration lifecycle phase, not repeatedly during normal task execution.

## 5.2 Registry ownership

The registry belongs to Core.

Plugins own the definitions they register.

The registry should support:

- Registering a definition.
- Resolving a definition by owner and ID.
- Listing definitions belonging to a plugin.
- Unregistering definitions when a plugin is unloaded.
- Detecting duplicate IDs.
- Validating definition metadata.
- Tracking definition versions.
- Preventing unauthorized cross-plugin registration or mutation.

A plugin should not be able to overwrite another plugin's definition.

## 5.3 Identity

Use:

```python
TaskReference(
    plugin_id="example_plugin",
    task_id="collect_data",
    version=1,
)
```

The reference should be stable enough to be stored in Workspace definitions.

It should not contain the callable itself.

## 5.4 Definition immutability

Once registered, a definition should be treated as immutable.

Changing the callable, input contract, or execution policy should require a controlled replacement or version transition.

This prevents an existing Workspace workflow from silently changing meaning while it is being executed.

A registry update must not unexpectedly replace the callable underneath an active execution.

---

# 6. Task Callable Contract

The registered callable is the actual plugin operation.

It receives an execution context and task input.

Recommended conceptual contract:

```python
async def collect_data(
    ctx: TaskContext,
    payload: CollectDataInput,
) -> CollectDataOutput:
    ...
```

The callable may be synchronous only if there is a clearly defined policy for executing synchronous work without blocking the main event loop.

The default contract should favor async callables.

## 6.1 Callable responsibilities

The callable is responsible for:
- Performing plugin-specific work.
- Using approved services from its context.
- Validating plugin-specific business conditions.
- Returning a meaningful result.
- Cooperating with cancellation.
- Raising meaningful exceptions when execution fails.

It is not responsible for:
- Creating a polling loop.
- Scheduling itself repeatedly.
- Creating a dedicated worker pool.
- Managing its own global task queue.
- Maintaining Core execution state.
- Implementing cross-plugin scheduling.
- Bypassing the Task Runner to execute another registered task.

## 6.2 No plugin-owned runner loops

This is a strict architectural requirement.

Incorrect:

```python
async def plugin_loop(ctx):
    while True:
        await perform_operation()
        await asyncio.sleep(10)
```

Every plugin independently implementing this pattern creates duplicated scheduling behavior, independent lifecycle management, and unnecessary background activity.

Instead, the plugin should submit work through the task service:

```python
await ctx.tasks.submit(
    "collect_data",
    payload={"target": "example"},
)
```

For recurring work, Core should provide a scheduling mechanism that creates future task requests without requiring the plugin to run a permanent polling loop.

A task that intentionally performs a long-lived operation must declare that execution behavior explicitly. It must not disguise a permanent loop as an ordinary task.

---

# 7. Task Submission and Services Context

Plugins interact with the Task Runner through their provided services context.

The services context is the public entry point.

Conceptually:

```python
class PluginServices:
    tasks: TaskSubmissionService
```

The exact service layout must follow the existing `ctx.services` conventions.

## 7.1 Submission API

Recommended conceptual API:

```python
execution = await ctx.services.tasks.submit(
    task_id="collect_data",
    payload={"target": "example"},
)
```

The plugin should not need to provide the callable again.

The runner resolves it through the registry.

This is important because the registered definition is the authoritative source of task behavior.

## 7.2 Submission request

A request should distinguish task identity from execution parameters.

Conceptual model:

```python
@dataclass(frozen=True, slots=True)
class TaskRequest:
    plugin_id: str
    task_id: str

    account_id: str
    payload: Mapping[str, Any]

    requested_by: str | None = None
    correlation_id: str | None = None
    idempotency_key: str | None = None
```

Core should derive or validate `plugin_id` and `account_id` against the calling context.

A plugin must not be able to impersonate another plugin or submit against an unauthorized account by supplying arbitrary identifiers.

## 7.3 Submission response

Submission should return an execution reference or submission result, not necessarily the final task output.

Conceptually:

```python
TaskSubmission(
    execution_id="...",
    status="queued",
)
```

The caller can then:
- Inspect execution status.
- Await completion when appropriate.
- Request cancellation.
- Retrieve the final result.
- Correlate the request with a Workspace execution.

The submission API should distinguish rejection from acceptance.

A rejected request must not be represented as a queued execution.

## 7.4 Fire-and-forget versus awaitable submission

Support both use cases without creating separate execution mechanisms.

**Accepted for background execution:**

```python
execution = await ctx.services.tasks.submit(
    "collect_data",
    payload,
)
```

**Wait for completion:**

```python
result = await ctx.services.tasks.wait(
    execution.execution_id,
)
```

Alternatively, an awaitable submission convenience API may be provided.

The underlying execution must still pass through the same central runner.

Do not make every submission wait for completion by default. That would unnecessarily couple the plugin's event handler or calling operation to task duration.

---

# 8. Execution Policy

Task definitions need a policy contract because Core must manage many plugins without allowing each one to invent its own scheduling behavior.

Policy should describe constraints, not duplicate existing managers.

Conceptual model:

```python
@dataclass(frozen=True, slots=True)
class TaskExecutionPolicy:
    priority: int = 0

    max_concurrency: int | None = None
    concurrency_scope: str = "account"

    timeout: float | None = None

    retry_policy: RetryPolicy | None = None

    queue_policy: str = "fifo"

    requires_account: bool = True
```

These are candidate fields, not an instruction to implement every option immediately.

## 8.1 Concurrency scopes

Concurrency must be considered across several dimensions:

| Scope | Meaning |
|---|---|
| Global | Limits all executions in the application |
| Plugin | Limits concurrent executions belonging to a plugin |
| Account | Limits executions belonging to an account |
| Plugin + account | Limits a plugin's executions on a particular account |
| Task definition | Limits executions of one registered task |
| Workspace execution | Limits executions belonging to a workflow |

A definition may request a concurrency constraint, but Core owns its enforcement.

The design must define how constraints combine.

For example, a task may be permitted by its plugin limit but rejected or queued by its account limit.

The runner should use admission control rather than allowing plugins to implement locks independently.

## 8.2 Rate limits

The Task Runner must not replace the existing Rate Limit Manager.

A task can request operations that consume rate-limit capacity. The actual rate-limit policy remains owned by the existing manager.

The task execution contract should allow a task to wait for or acquire the required capacity through approved services.

Do not implement another message, DM, reaction, or button cooldown manager inside the Task Runner.

## 8.3 Priority and fairness

Priority should be a scheduling hint, not an unlimited bypass.

The contract should address:
- Whether priority is global or scoped.
- Whether equal-priority tasks are FIFO.
- Whether a plugin can starve other plugins.
- Whether Workspace executions receive separate fairness treatment.
- How admission behaves when a scope reaches its limit.

The default should favor predictable fairness over aggressive priority scheduling.

---

# 9. Task Context

Each execution receives a context created by Core.

It should be execution-scoped, not a mutable shared context reused between concurrent executions.

Conceptual model:

```python
@dataclass(frozen=True, slots=True)
class TaskContext:
    execution_id: str

    plugin_id: str
    task_id: str
    account_id: str | None

    correlation_id: str | None
    workspace_execution_id: str | None

    services: PluginServices
    cancellation: CancellationToken
```

The exact service exposure should follow the existing application security model.

## 9.1 Context responsibilities

The context should provide:
- Execution identity.
- Plugin identity.
- Account identity.
- Workspace correlation, when applicable.
- Approved Core services.
- Cancellation state and cooperative cancellation.
- Structured logging context.
- Execution-scoped metadata.

It should not expose unrestricted internal Core objects merely for convenience.

## 9.2 Account isolation

Account identity must be explicit.

The runner must validate that the selected account is available to the plugin and permitted for the requested operation.

Workspace operations must not silently inherit an arbitrary account from a shared context.

Each account-specific execution needs its own validated account context.

---

# 10. Workspace Integration

Workspace mechanics are a major reason why Task Definition must be designed carefully.

A Workspace can coordinate multiple registered tasks, potentially across multiple plugins and accounts.

The Workspace must reference task definitions rather than storing arbitrary callable objects.

## 10.1 Separation of ownership

| Concern | Owner |
|---|---|
| Task implementation | Plugin |
| Task definition | Plugin |
| Task definition registry | Core |
| Individual execution | Task Runner |
| Execution lifecycle | Task Runner |
| Multi-step workflow | Workspace Orchestrator |
| Multi-account coordination | Workspace Orchestrator |
| Rate-limit enforcement | Rate Limit Manager |
| Lifecycle monitoring | Overseer |

Workspace Orchestrator is not another Task Runner.

It coordinates execution requests and dependencies. Actual task execution always passes through the central runner.

## 10.2 Workspace task step

A Workspace step should reference a definition:

```python
WorkspaceTaskStep(
    id="step_collect",
    task=TaskReference(
        plugin_id="example_plugin",
        task_id="collect_data",
        version=1,
    ),
    targets=["account_a", "account_b"],
    input_mapping={...},
)
```

This separates:
- The reusable plugin task.
- The Workspace's chosen targets.
- The workflow-specific input.
- The execution generated for each target.

The Workspace does not own the plugin's definition or callable.

## 10.3 Workspace definition versus execution

These must be distinct objects.

**Workspace Definition**

Describes the workflow:
- Steps.
- Task references.
- Dependencies.
- Input mappings.
- Output mappings.
- Target account selection.
- Failure behavior.
- Coordination policy.

**Workspace Execution**

Represents one particular run:
- Workspace execution ID.
- Selected targets.
- Resolved task versions.
- Step execution IDs.
- Per-account state.
- Dependency state.
- Results and failures.
- Cancellation and recovery state.

A reusable Workspace definition should not contain mutable execution state.

## 10.4 Task dependency graph

Workspace workflows may require sequential and parallel execution.

Example:

```mermaid
flowchart TD
    A[Collect Data] --> B[Validate Data]
    B --> C[Process Account A]
    B --> D[Process Account B]
    C --> E[Aggregate Results]
    D --> E
```

The Workspace Orchestrator determines when a step becomes eligible.

It then submits the corresponding task request to the Task Runner.

The runner does not need to understand the entire workflow graph. It only needs to execute the accepted request and report its outcome.

## 10.5 Input and output mapping

A task definition's input and output contract enables Workspace composition.

For example:

```python
CollectDataOutput(
    records=[...],
)
```

A later step can consume that output:

```python
ProcessDataInput(
    records=previous_step.output.records,
)
```

Workspace should validate mappings before dispatch whenever possible.

Do not rely on loosely coupled shared mutable dictionaries as the only communication contract between workflow steps.

## 10.6 Multi-account task expansion

A Workspace step targeting multiple accounts may produce multiple individual executions.

For example:

```text
Workspace Execution
    └── Collect Data
        ├── Account A → Execution 1
        ├── Account B → Execution 2
        └── Account C → Execution 3
```

Each execution has:
- Its own execution ID.
- Its own account context.
- Its own lifecycle.
- Its own result or failure.
- Its own cancellation state.

The Workspace Orchestrator aggregates and coordinates these outcomes.

It must not treat a multi-account step as one execution with a shared mutable account context.

## 10.7 Workspace failure policies

The Workspace definition should support explicit failure behavior:

- **Fail fast:** stop scheduling dependent steps when a required step fails.
- **Continue independent branches:** allow unrelated branches to proceed.
- **Continue all targets:** allow other accounts to finish even if one fails.
- **Compensate:** execute explicitly defined compensating tasks where supported.
- **Manual intervention:** pause workflow progression until an operator resolves the condition.

The default should be conservative and explicit.

A failed task must not silently become successful because another account completed successfully.

## 10.8 Nested Workspace workflows

Do not automatically allow arbitrary recursive Workspace execution.

If nested workflows are supported later, define:
- Maximum nesting depth.
- Cycle detection.
- Shared cancellation semantics.
- Correlation and parent execution identity.
- Aggregate concurrency limits.
- Failure propagation.

This can be deferred until there is a concrete requirement.

---

# 11. Central Runner Lifecycle

The runner owns the lifecycle of each accepted task execution.

Recommended state model:

```mermaid
stateDiagram-v2
    [*] --> Submitted
    Submitted --> Rejected
    Submitted --> Queued
    Queued --> Running
    Queued --> Cancelled
    Queued --> Rejected
    Running --> Succeeded
    Running --> Failed
    Running --> TimedOut
    Running --> CancelRequested
    CancelRequested --> Cancelled
    Running --> Interrupted
    Succeeded --> [*]
    Failed --> [*]
    TimedOut --> [*]
    Cancelled --> [*]
    Rejected --> [*]
    Interrupted --> [*]
```

The exact transition table should be specified and tested.

## 11.1 State meanings

| State | Meaning |
|---|---|
| Submitted | Request received, validation not yet completed |
| Rejected | Request cannot be accepted |
| Queued | Accepted and waiting for dispatch |
| Running | Callable has begun execution |
| Cancel Requested | Cancellation has been requested |
| Cancelled | Execution stopped through cancellation |
| Succeeded | Callable completed successfully |
| Failed | Callable raised an unhandled failure |
| Timed Out | Execution exceeded its deadline |
| Interrupted | Execution was interrupted by shutdown or process failure |

Terminal states must not transition back into active states.

A retry should create a new attempt or execution according to the selected retry contract, not rewrite a completed execution's history.

## 11.2 Lifecycle authority

Only the Task Runner should transition individual execution states.

Plugins may return results or raise exceptions.

They must not directly mark their own executions as successful or failed.

Workspace Orchestrator owns Workspace execution state, not the internal state of individual task executions.

---

# 12. Cancellation and Shutdown

Cancellation must be centrally managed.

The Task Runner should expose operations conceptually equivalent to:

```python
await ctx.services.tasks.cancel(execution_id)
```

A cancellation request should:
1. Validate ownership and permissions.
2. Identify the execution.
3. Transition it to cancellation-requested when appropriate.
4. Signal its cancellation token.
5. Prevent queued work from starting.
6. Await or record termination.
7. Publish the final outcome.

Python cannot safely force-stop arbitrary running coroutine code at any instruction.

Therefore, task callables must cooperate with cancellation and use cancellation-aware services.

## 12.1 Plugin unload

When a plugin is unloaded:
- Stop accepting new tasks from it.
- Remove or deactivate its registered definitions according to lifecycle policy.
- Decide explicitly whether active executions drain or cancel.
- Preserve execution history.
- Prevent stale registry references from being invoked.

A plugin must not be unloaded while its callable is still being used unless the runtime has a defined safe-drain strategy.

## 12.2 Account shutdown

Account shutdown must be integrated with the existing account lifecycle.

Tasks tied to an account must respond to account unavailability according to policy.

Do not let the Task Runner independently recreate account lifecycle rules.

## 12.3 Application shutdown

Shutdown should:
- Stop accepting new submissions.
- Stop dispatching new queued work.
- Signal active executions according to shutdown policy.
- Allow a bounded graceful-drain period.
- Persist recoverable state.
- Mark unrecoverable interrupted work appropriately.
- Release resources.

---

# 13. Retry, Idempotency, and Recovery

Retries must be explicit.

The Task Runner must not automatically retry every exception.

A retry policy should define:
- Retryable failure classes.
- Maximum attempts.
- Delay and backoff.
- Whether a timeout is retryable.
- Whether cancellation is retryable.
- Whether the operation is idempotent.
- Whether the Workspace may continue after retry exhaustion.

## 13.1 Definition versus attempt

A task definition is reusable.

A task execution is one requested run.

An execution may contain one or more attempts if retry is explicitly supported.

Conceptually:

```text
Task Definition
    └── Execution
        ├── Attempt 1 → Failed
        └── Attempt 2 → Succeeded
```

Execution identity and attempt identity must remain distinguishable.

## 13.2 Persistence

Do not persist Python callable objects.

Persist references:

```python
{
    "plugin_id": "example_plugin",
    "task_id": "collect_data",
    "definition_version": 1
}
```

The callable is resolved from the registry after plugin initialization.

Persisted executions must be checked against currently registered definitions before recovery.

If a definition is missing or incompatible, the execution should be marked as requiring intervention or recovery failure rather than invoking an unrelated replacement.

## 13.3 Recovery semantics

A process restart cannot safely resume arbitrary Python execution from its previous instruction.

Recovery must distinguish:

- Queued work that is safe to requeue.
- Work that can be explicitly resumed through plugin-supported checkpoints.
- Work that must be marked interrupted.
- Work that requires manual reconciliation.

Workspace recovery must restore workflow coordination state without assuming that an interrupted account operation did not perform external side effects.

---

# 14. Event Bus and Observability

The Task Runner should integrate with the existing Event Bus rather than introducing another event system.

Potential lifecycle events:

```text
task.submitted
task.rejected
task.queued
task.started
task.cancel_requested
task.cancelled
task.succeeded
task.failed
task.timed_out
task.interrupted
task.attempt_started
task.attempt_finished
```

Events should include:
- Execution ID.
- Plugin ID.
- Task ID.
- Account ID when applicable.
- Workspace execution ID when applicable.
- Timestamp.
- State transition.
- Relevant outcome metadata.

Avoid placing large task payloads, credentials, tokens, or sensitive account data in events and logs.

## 14.1 Overseer integration

Overseer observes the Task Runner as a managed subsystem.

It may monitor:
- Runner health.
- Queue depth.
- Dispatch latency.
- Active executions.
- Stalled execution indicators.
- Failure rates.
- Worker saturation.
- Shutdown and recovery state.

Overseer must not:
- Dispatch plugin tasks.
- Execute task callables.
- Replace scheduler logic.
- Own task definitions.
- Rewrite execution state.
- Duplicate the Task Runner's cancellation implementation.

If Overseer exposes lifecycle controls, they should call the Task Runner's public lifecycle API rather than manipulating internal queues or execution objects.

---

# 15. Performance Requirements

The primary reason for centralization is to avoid duplicated plugin execution loops and unnecessary runtime overhead.

The design must preserve that objective.

## 15.1 Avoid

- One permanent polling loop per plugin.
- One scheduler per task definition.
- One queue per task unless a measured requirement justifies it.
- Unbounded `asyncio.create_task()` calls for submitted work.
- Repeated registry scans on every scheduling cycle.
- Repeated expensive definition validation during every internal dispatch.
- Global locks held while plugin callables execute.
- Synchronous blocking work on the main event loop.
- Busy-waiting for task eligibility.
- Duplicate rate-limit and account lifecycle mechanisms.

## 15.2 Prefer

- One central dispatch mechanism.
- Efficient queueing and wake-up behavior.
- Registry indexing by `(plugin_id, task_id)`.
- Validation at registration and submission boundaries.
- Bounded concurrency.
- Per-scope admission control.
- Lightweight execution contexts.
- Event-driven state changes where practical.
- Minimal allocations on the hot path.
- Clear separation between scheduling and callable execution.

The architecture should not optimize prematurely with complicated worker pools, distributed queues, or multiple scheduling processes.

Start with the smallest implementation that satisfies the contracts and existing runtime architecture.

## 15.3 Synchronous callables

If synchronous plugin callables are supported, they must not block the event loop.

The contract must decide whether to:
- Disallow synchronous callables.
- Run them through a bounded thread executor.
- Support only explicitly marked blocking operations.

Do not silently execute blocking synchronous functions on the main event loop.

---

# 16. Security and Isolation

Task execution is a privileged Core operation.

The runner must validate:
- Plugin ownership.
- Task registration.
- Account access.
- Submission source.
- Workspace authorization.
- Input constraints.
- Execution policy.
- Cancellation permissions.

A task reference is not an authorization token.

Workspace execution must not grant a plugin access to another plugin's services or account data merely because both appear in the same workflow.

Task context must be scoped to the authorized execution.

The runner must not allow plugins to mutate internal registry or scheduler state directly.

---

# 17. Public API Contract

The following is a conceptual API surface. The exact names should be reconciled with existing `ControlAPI`, `ctx.services`, and runtime conventions.

## 17.1 Plugin registration

```python
ctx.tasks.register(definition)
ctx.tasks.unregister(task_id)
ctx.tasks.get(task_id)
ctx.tasks.list()
```

Registration is a plugin lifecycle operation.

## 17.2 Task submission

```python
execution = await ctx.services.tasks.submit(
    task_id="collect_data",
    payload={"target": "example"},
)
```

## 17.3 Execution inspection

```python
status = await ctx.services.tasks.get_status(
    execution.execution_id,
)
```

## 17.4 Await completion

```python
result = await ctx.services.tasks.wait(
    execution.execution_id,
)
```

## 17.5 Cancellation

```python
await ctx.services.tasks.cancel(
    execution.execution_id,
)
```

## 17.6 Workspace submission

```python
workspace_execution = await ctx.services.workspaces.submit(
    workspace_id="data_pipeline",
    targets=["account_a", "account_b"],
    inputs={...},
)
```

Workspace execution eventually submits individual task requests through the same Task Runner.

It must not invoke plugin callables directly.

---

# 18. Important Design Decisions to Resolve Before Implementation

The architecture review must explicitly resolve these questions.

| Decision | Required conclusion |
|---|---|
| Task identity | Is `(plugin_id, task_id)` the canonical reference? |
| Definition lifetime | When can definitions be registered, replaced, or removed? |
| Callable types | Are synchronous callables supported? |
| Submission semantics | Does submit return immediately with an execution ID? |
| Await semantics | How does a caller wait for completion without blocking unrelated work? |
| Concurrency | How are global, plugin, account, and definition limits combined? |
| Queueing | Is there one central queue with scoped admission, or a more suitable structure? |
| Recurring tasks | How are recurring executions scheduled without plugin loops? |
| Long-running tasks | Are they supported, and what are their resource limits? |
| Cancellation | How is cooperative cancellation exposed? |
| Retries | What failures can be retried, and how are attempts represented? |
| Persistence | Which execution states survive restart? |
| Recovery | Which tasks are safe to requeue or resume? |
| Workspace | How are definitions referenced, versioned, and composed? |
| Multi-account execution | How are individual account executions represented? |
| Observability | Which events and metrics are published? |
| Plugin unload | How are active tasks drained or cancelled? |

Do not leave these as implicit implementation choices.

---

# 19. Required Tests

The design should produce a test plan covering the following.

## Registry
- Register a definition.
- Resolve a definition.
- Reject duplicate IDs within one plugin.
- Allow the same task ID in different plugins.
- Reject cross-plugin ownership violations.
- Unregister definitions safely.
- Handle definition replacement and version changes.

## Submission
- Submit a registered task.
- Reject an unknown task.
- Reject unauthorized account targets.
- Reject invalid input.
- Return a stable execution reference.
- Ensure two submissions create distinct executions.

## Central execution
- Execute tasks from multiple plugins through the same runner.
- Verify plugins do not need their own polling loops.
- Verify concurrent tasks can progress independently.
- Verify global and scoped concurrency limits.
- Verify a slow task does not block dispatch of unrelated work.
- Verify no unbounded execution-task creation.

## Lifecycle
- Verify every legal state transition.
- Reject illegal transitions.
- Verify exceptions produce failed executions.
- Verify timeouts.
- Verify cancellation before dispatch.
- Verify cancellation during execution.
- Verify graceful shutdown.

## Workspace
- Execute a single task definition as a workflow step.
- Execute dependent steps in the correct order.
- Execute independent branches concurrently.
- Expand a step across multiple accounts.
- Verify account execution isolation.
- Verify partial multi-account failure.
- Verify fail-fast and continue-independent-branches policies.
- Verify workspace cancellation propagates correctly.
- Verify definition version mismatch is handled safely.

## Persistence and recovery
- Recover eligible queued executions.
- Mark unsafe interrupted executions correctly.
- Verify idempotency behavior.
- Verify retry attempts are distinguishable.
- Verify Workspace recovery does not duplicate external side effects.

## Performance
- Register many definitions without creating many loops.
- Submit many tasks without unbounded memory growth.
- Verify registry resolution is indexed.
- Verify queue processing does not busy-wait.
- Verify one plugin cannot starve all others.
- Measure dispatch latency and queue throughput.

---

# 20. Implementation Boundaries and Non-Goals

The implementation must not:

1. Build Task Executor and Task Runner as separate execution mechanics.
2. Create a permanent execution loop for every plugin.
3. Require plugins to create their own worker pools.
4. Store Python callable objects in persistent task records.
5. Let Workspace directly invoke plugin callables.
6. Move plugin business logic into Core.
7. Duplicate existing account lifecycle or rate-limit policy.
8. Turn Overseer into another scheduler.
9. Introduce distributed task infrastructure without a demonstrated need.
10. Assume all tasks are resumable.
11. Treat a multi-account operation as one shared account execution.
12. Hide retries, cancellation, or failure behavior.
13. Make the Task Runner responsible for deciding the meaning of plugin-specific tasks.

The central runner should be a reusable application service, not a plugin-specific automation engine.

---

# 21. Recommended Design and Implementation Phases

## Phase A — Inspect existing architecture

Before defining final interfaces, inspect:
- Core bootstrap and runtime ownership.
- `ControlAPI` and service context construction.
- Plugin lifecycle and registration.
- Account lifecycle and isolation.
- Rate Limit Manager.
- Event Bus.
- Workspace Orchestrator and Workspace data models.
- Persistence conventions.
- Overseer contract and integration points.

Identify existing facilities that can be reused.

Do not create duplicate managers for capabilities already present.

## Phase B — Finalize Task Definition Contract

Specify:
- Definition identity.
- Plugin ownership.
- Callable signature.
- Input/output contract.
- Definition versioning.
- Execution policy.
- Workspace compatibility.
- Registration and removal lifecycle.

This phase must be completed before building the execution loop.

## Phase C — Finalize Task Execution Contract

Specify:
- Task Request.
- Task Execution.
- Task Attempt.
- Task Context.
- Submission result.
- Lifecycle states.
- Cancellation semantics.
- Error and retry semantics.

Keep definitions and executions separate.

## Phase D — Central Task Runner

Specify the one execution authority:
- Registry resolution.
- Submission validation.
- Admission control.
- Queueing.
- Dispatch.
- Bounded concurrency.
- Callable invocation.
- Outcome collection.
- Lifecycle transitions.
- Cancellation and shutdown.

Do not introduce separate Executor and Runner mechanics.

## Phase E — Workspace Integration

Specify:
- Workspace task references.
- Step definitions.
- Dependency graph.
- Input/output mapping.
- Account expansion.
- Per-account execution tracking.
- Failure propagation.
- Cancellation.
- Recovery.

Workspace should coordinate tasks through the same central runner.

## Phase F — Persistence and Overseer Integration

Specify:
- Execution state persistence.
- Attempt history.
- Restart recovery.
- Task lifecycle events.
- Runner health metrics.
- Overseer monitoring and control integration.

## Phase G — Contract Verification

Review the complete design against:
- Existing application architecture.
- Plugin lifecycle.
- Account isolation.
- Workspace mechanics.
- Performance objectives.
- Failure scenarios.
- Concurrency races.
- Restart behavior.

Only after the contract is coherent should implementation begin.

---

# 22. Final Architectural Contract

The resulting architecture must satisfy these rules:

1. There is one central Task Runner for the application.
2. Task Runner and Task Executor are two names for the same execution subsystem.
3. Plugins register task definitions; they do not implement execution loops.
4. A task definition is a reusable reference to plugin-owned behavior.
5. The canonical definition identity is `(plugin_id, task_id)`.
6. The callable is resolved from the registry, not supplied again on every submission.
7. Every accepted submission creates a distinct execution identity.
8. Core owns scheduling, admission, concurrency, lifecycle, and cancellation.
9. Each execution receives an isolated, validated execution context.
10. Workspace definitions reference registered task definitions rather than callable objects.
11. Workspace Orchestrator coordinates dependencies and multi-account execution.
12. Every individual task invocation goes through the central Task Runner.
13. Existing Core managers remain the owners of their respective policies.
14. Overseer monitors the Task Runner without becoming another execution mechanism.
15. Persistence stores task references and execution state, never live Python callable objects.
16. Recovery is explicit and respects idempotency and external side effects.
17. Centralization must reduce duplicated runtime overhead without introducing a bottleneck or unbounded concurrency.

**The fundamental model:**

```text
Plugin
  ├── Defines task callables
  ├── Registers Task Definitions
  └── Submits Task Requests
            │
            ▼
      Central Task Runner
            │
            ├── Resolves Definition
            ├── Validates Request
            ├── Applies Admission Policy
            ├── Schedules Execution
            ├── Invokes Callable
            ├── Manages Lifecycle
            └── Records Outcome
                    ▲
                    │
          Workspace Orchestrator
          coordinates multiple
          task executions and targets
```

The Task Runner is the common execution mechanism for the entire suite. Plugins own the operations; Workspace owns workflow coordination; Core owns execution; Overseer owns monitoring.