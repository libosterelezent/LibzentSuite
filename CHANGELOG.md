# Changelog

All notable changes to LibzentSuite are documented here. The format is
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); the project
follows semantic versioning once releases begin (the version is a
placeholder until then).

When cutting a release, the build workflow extracts the matching
section from this file as the GitHub release notes — a tag without its
section here falls back to GitHub's generated notes.

No releases are cut yet — deliberately. The release pipeline is
pre-ready but unarmed (the `v*` tag ruleset grants no bypass), so
nothing can ship until that hold is lifted; see
`.github/workflows/build.yml`.

## [Unreleased]

### Added
- The dev toolchain grows teeth: zizmor audits the workflows from a new
  security.yml leg (its findings fixed — the Dependabot cooldown,
  persist-credentials: false on every checkout — or justified in
  .zizmor.yml), import-linter enforces the boundaries that still hold
  (three live violations reported for an owner decision), Hypothesis
  property tests pin the rate engine's strictest-wins/floor-holds
  composition, the workspace transition tables, and the signal
  outbox's at-least-once delivery (deterministic on CI via the ci
  profile), and Schemathesis drives the FastAPI app's own schema —
  no credential ever gets a 2xx, and valid traffic never gets a 5xx.
  The test matrix gains the Linux leg (the Windows leg keeps the
  ruleset-required ``unittest (3.13)`` name verbatim).
- The observability surface: an OpenTelemetry export (the ``[otel]`` extra
  arms it, ``LZ_OTEL_EXPORT`` gates it — off by default; an observable
  component-health gauge and correlation-id-tagged transition records,
  built through a hard attribute allow-list so account identifiers,
  message content, and credentials never ride; smoke-verified against
  the real SDK in console mode), the ``--aiomonitor`` debug console
  (opt-in, localhost-only, capability-gated: aiomonitor 0.7 deadlocks
  at attach without SO_REUSEPORT, so the probe turns that into a
  reported no-op), a docs dependency group + a warnings-as-errors
  Sphinx CI leg, and an operations guide (py-spy and memray profiling
  — memray carries the explicit non-Windows marker — the console, the
  export, and read-only Datasette exploration on a credentials-dropped
  database copy). The docs build is clean after repairing 34 pre-fold
  autodoc paths, an orphaned plans toctree, the dead design section,
  and six RST-defective docstrings.
- The commit gate runs at last: pre-commit joins the dev group (the
  committed `.pre-commit-config.yaml` never had its tool — nothing
  installed a hook, so the gate never ran) and its ruff lint+format
  hooks carry the exact CI scan scope (`libzentsuite scripts plugins`
  — tests are deliberately not format-clean, and an unscoped hook
  would reformat whole test files instead of the lines their authors
  touched). Whitespace hygiene, yaml/toml/merge-conflict checks,
  gitleaks, and a new detect-private-key hook complete the gate; the
  first all-files pass landed final newlines on five committed files.
- The Overseer — the suite's monitoring infrastructure
  (`docs/plans/overseer-future-planned-lifecycle-upgrade.md`, phase 1-4
  landed; task execution and chain execution remain explicit
  exclusions for the future Task Runtime): a component registry with
  dependency-aware worst-wins health assessment, read-only adapters
  over the existing manager surfaces, a periodic evaluation worker
  (boot pass awaited at start; 30s cadence), structured incidents with
  an append-only transition trail (migration v18; keep-newest
  retention), a two-lane telemetry pipeline whose critical security
  records are never silently dropped (ordinary drops are counted AND
  marked), security monitoring that classifies auth failures via the
  account manager's own verdict and flags identity drift (observation
  only — never enforcement), correlation ids riding the Event base +
  terminal task events, and the ControlAPI verbs
  `overseer_status`/`overseer_components`/`overseer_incidents`/
  `overseer_incident_ack`/`overseer_incident_resolve` with
  `mgmt:overseer-*` audit attribution plus a suite-health line in
  `status()`. Health transitions publish as `ComponentHealthChanged`
  on the bus; boot security-audit findings persist as incidents.
  See `docs/operations/overseer.rst`.
- The project requires and pins Python 3.13, enforced by the root
  `.python-version` and provisioned by every CI job — one interpreter,
  locally and remotely, by construction. 3.10 retired the same day it
  was pinned (its October 2026 EOL had already passed, and the lock's
  <3.11 resolution branch carried a 17-CVE filelock advisory wave no
  fixed release could reach); the floor bump collapses the lock to a
  single clean resolution and deletes the interim audit exception.
- The coverage floor rises 76% -> 80% (branch): the operator-tooling
  scope correction (bench harnesses and the live probe join the
  live-debugging omission — production code only is measured, per the
  2026-11-17 precedent), `gen_knowledgebase` gains its AST-scan smoke
  test (it stays measured), and the `GlobalSendLane` gets its own
  deterministic suite (13.2% -> 89.3%: pass-through, spacing, jitter
  stamps, priority ordering, pause/resume, drain, cancellation).
  Total branch coverage: 80.9%.
- The `PluginManager` reaches 99.9% coverage (0 missed statements,
  208 recovered): every lifecycle contract now has deterministic tests
  — `active_instance_for`'s four validation errors, the profile-binding
  fallbacks, the dispatch flood bound (both tiers + the rate-limited
  gate) and quiesce stragglers, the activation epoch fence (straggler and
  waiter sides) and identity-recheck races, the reload/unload
  choreographies (validation failure preserves the old copy, teardown
  error branches), the UI-survival logic, and the settings-API merge.
  Total branch coverage: 82.3%.
- The `expect` primitive (client-capability Track B): a send-coupled
  reactive window on the plugin services surface —
  `async with ctx.services.expect(check, timeout) as window:` enters
  the subscription BEFORE the send runs inside the block, so a reply
  landing during the send's queue wait matches exactly like one
  landing after (the race a `wait_for` issued after the send loses,
  closed by construction; the framework owns and unwires the waiter).
  Await surface: `window.match()` (first match, `None` on deadline),
  `window.collect(n)` (up to `n`, partial on deadline),
  `window.first_of(*checks)` (any-check match over the same buffer).
  Checks see the `MessageReceived` event — the `.message` rich model is
  frozen, the event is shared; raising checks surface
  as `AccountError`; `wait_for_message`/`collect_messages` now share
  the window's subscription seam (`_subscribe_waits`).
- Anti-flake tooling for the test suite: every test now carries a
  120 s per-test hang ceiling (`pytest-timeout`, thread method,
  configured in `pyproject.toml` — a hang fails by name with every
  thread's stack dumped, instead of a leg dying at its ceiling with no
  attribution); `wait_until_async` lands in `tests/unit/helpers.py` as
  the canonical observable-poll wait; `pytest-rerunfailures` joins the
  dev group for flake hunts (runner-side use only — the gate never
  auto-reruns a failure).
- The push protocol is machine-enforced: `scripts/local-ci.sh`
  self-installs a `pre-push` hook and, on its green path, stamps the
  tree the run STARTED with — written only when the index and
  worktree still match it at the end, so a mid-run stage cannot
  name an untested tree (the gate also fails fast on unstaged
  tracked changes); the hook reads every update git feeds it and
  refuses any push whose OUTGOING tree has no
  matching stamp. AGENTS.md 10 tightened to match - no
  equivalent-evidence substitutes for the gate, no
  authorizations carried over from plans or summaries.
- Track A reads: `search_messages`, `channel_history` and
  `channel_pins` join the PluginServices surface — server-side reads
  for parser packs, paced on a new `read` action class (default 2.0 s,
  own clock per account: a read grant never queues behind the send
  lane), with read 429s reported to the limiter so the next read
  waits the cooldown out. Entries are the frozen rich DTO in the
  library's pagination order (newest-first; history with an `after`
  cursor pages forward oldest-first). Offline reads raise
  `ConnectionError` instead of answering a silent empty list. The
  simulator gains world pin state (pin/unpin with delete cascade)
  and a guild-scope search stand-in.
- Track A lifecycle: `edit_message`, `delete_message`,
  `reply_message`, `forward_message`, `ack_message`, `ack_channel`
  and `remove_reaction` join the PluginServices surface as paced
  pipeline writes (fire-and-await-ack like the sends), each on its own
  pacing class — replies/forwards at the send-family rate, acks at the
  floor, message mutations between. Every message action rides the
  library's id-only partial message (zero fetch), a gone message
  surfaces as `TargetGone` through the ack seam without poisoning the
  channel cache, and forwards carry a dedicated `target_channel_id`
  task field. The social reads `fetch_user_profile` (None when
  Discord refuses) and `mutual_friends` (None when the user is
  unresolvable) ride the `read` pacing class. The simulator gained a
  seeded friend graph and per-account ack state.
- The plugin-owned parsing rule system (the parser-manager design
  contract): `libzentsuite.parsers.rules` ships the shared vocabulary
  — `Rule` (stable identity + one fused match-and-extract
  `evaluate`), `RuleMatch` (event + extracted data), `ParseResult`
  (all matches, empty on no-match, `.first` for the single case),
  `ParserContext` (parser + account), `evaluate_rules` (all-matches
  walk with rule-level `exclusive` stop — first-match and priority
  are its degenerate cases), and `RuleBasedParser` (the recommended
  backend: declare `parser_id`/`rules`, `parse` comes free). The
  `ParserManager` registry stays rule-unaware; rules recognize and
  never act.

### Removed
- The self-command hub (`core.plugin_manager.commands`): `COMMAND_HUB`,
  `SelfCommandHub`, and its process-global seams. Command registration
  is the library's cog surface (COG declarations hosted per
  (account, plugin)) — the framework holds no command machinery of its
  own. The account manager's access seam is direct constructor
  injection (`AccountManager(access=...)`, wired by the bootstrap); the
  simulator runner's hub save/restore dance and the test package's
  seam-isolation wrapper went with it (the leakage class they guarded
  is structurally impossible without the global). The file lives on in
  `dump/fragments/commands_hub_seam_holder.py`.
- The framework-level primary-bot id: `AccessManager.primary_bot_id`/`set_primary_bot_id`, the `Credentials.primary_bot_id` env fallback, the `admin_primary_bot_id*` API verbs, and the `PRIMARY_BOT_ID` env key. The suite is game-agnostic — a target-bot id is plugin-schema domain now (the exporter sim fixture declares its own `bot_id` setting). Migration v17 folds the stored `access:primary_bot_id` value into a `access:primary_bot_id.retired` archive row, then deletes the live key — the operator's configured id stays recoverable, not destroyed.

### Changed
- The CI test jobs carry their check names literally as matrix
  ``job_name`` entries — ``Windows / Tests (Py-3.13)`` and ``Linux /
  Tests (Py-3.13)`` — and the master ruleset follows in lockstep: the
  required checks are now the four gate checks in reading order —
  ``Docs build (Sphinx, warnings as errors)``, ``Lint``,
  ``Linux / Tests (Py-3.13)``, ``Windows / Tests (Py-3.13)`` (the
  platform-first naming makes the four sort adjacently in the Checks
  tab, and the docs build joining the required set raises the floor).
  The workflow's own name is ``Gate`` now: the Checks tab used to group
  every check under a literal ``Tests`` header, writing the word twice
  for each leg.
  No pull request was open during the rename, so nothing was stranded
  waiting on a check that no longer reports.
- The sdist + wheel build rides both CI test legs now: the standalone
  build job ran on Windows only, so Linux never built the artifacts.
  Each platform leg builds them (the pyproject inventory contract) and
  fails fast before the suite, and the master ruleset requires both
  legs' checks by name — ``Tests (3.13, windows)`` and ``Tests (3.13,
  linux)`` — alongside ``Lint``.
- Schema head is v22: a non-unique index on
  ``chain_runs(chain_id, triggered_by)``. A matched signal consults
  that pair twice (the redelivery pre-check and the guarded INSERT), and
  ``chain_runs`` only grows; without the index both were full scans
  (PR #48 review). The integration contract's stated head, which still
  read v16, is corrected.
- The dependency refresh (issue #45's weekly probe): cryptography
  50.0.2 → 51.0.1 (the credential-encryption library's major bump —
  the key-handling, rotation, and decrypt battery re-verified green),
  protobuf 7.37.0, uvicorn 0.56.0, schemathesis 4.35.3, platformdirs,
  python-discovery, virtualenv, and the lock's resolution-marker
  metadata. Lock and requirements.txt regenerated together (the
  export is derived, never hand-edited).
- The Discord fork dependency is pinned: the pyproject declaration
  carried the fork's moving default branch while the lock resolved
  one commit — the declaration now pins the locked SHA (a8873b510ad1),
  with nothing else moving in the re-resolve and requirements.txt
  re-exported byte-identical.
- CodeRabbit review configuration migrated to V3 (`version: 3`,
  CLI-validated): the seven per-path review instructions moved to
  `.coderabbit/instructions/*.md`, the knowledge-base scopes to the web
  app. The stale mypy references in the health workflow, the pre-commit
  header, and the UI type-check comments now name pyright — the type
  checker since 2026-11-19 (mypy retired at zero).
- The review metadata now works for the repo: labels are applied
  automatically from the real label set (enhancement / bug /
  documentation / ci / accessibility, each with application
  instructions), AGENTS.md and the architecture contracts are read as
  code guidelines, the PR summary is shaped to the wave format, and
  auto-pause is off — review rounds are owner-managed.
- A `wip` label joins the set: work-in-progress PRs (the wave still
  accumulating) take it, and while it is on, the automated review
  rounds are held — CodeRabbit's documented `!wip` exclusion.
- AGENTS.md §10 (the commit rules) reworked per the owner's new
  discipline: every wave starts on a freshly created branch from
  `master` (name confirmed with the owner, remote counterpart created
  before the work begins), the five-commit batch stays the floor —
  bug fixes, CI repairs, and review triage accumulate to it, CI
  failures are fixed at the root cause with a full green local run
  before the wave ships (no panic pushes landing single commits) —
  and a single commit that completes the whole wave is not blocked
  (at most flagged to the owner).
- The V3 review round's three findings, all red first: the workspace
  reconciler stops BEFORE the scheduler drains (its final sweep
  submitted chain runs into a scheduler that had stopped accepting —
  rejected steps were marked FAILED and their signals acknowledged:
  lost, not retried); the rollback path's `aclose()` stops the
  telemetry lanes even when the worker step is cancelled
  (try/finally); and a cancelled `PersistQueue.stop()` no longer
  orphans its worker — it cancels and joins it before propagating,
  which covers the log and audit sinks too.
- The Task Runtime (phases B-E of the design contract, plus the
  phase-F foundation): the definition contract (TaskDefinition,
  TaskReference, TaskExecutionPolicy, the TaskRegistry with
  ownership validation and controlled version replacement), the
  execution contract (the ten-state lifecycle with exhaustive
  transition testing, TaskRequest/TaskSubmission/TaskOutcome,
  cooperative CancellationToken, explicit RetryPolicy), the central
  runner (one dispatch authority: priority-queue dispatch, scoped
  admission, bounded concurrency, lifecycle events on the bus,
  cooperative cancellation, bounded shutdown), the workspace step
  types (multi-account fan-out, failure policies, the
  never-lifts-to-success aggregate rule), and the execution trail
  (migration v19: the `task_executions` table with the
  TaskExecutionRepository). The Overseer registration is deferred
  to the wiring wave — an unwired source warned on every boot. 160
  deterministic tests across the subsystem, built in parallel by
  three subagents.
- CLI log verbs (`log`, `global-log`, the `logs` alias) accept a
  lowercase trailing severity again — RA-2, the round-3 regression
  that made `logs 50 error` silently account-filter: the trailing
  token matches case-insensitively when it is not the only argument
  (a bare lowercase word stays an account name — account names are
  lowercase). `logs alpha error` now combines account + severity,
  previously a usage error. The RA-2 expectedFailure is flipped
  green.
- The Task Runtime's Stage 1 — execution persistence (the integration
  addendum section 10): the bounded TaskExecutionWriter (one drain
  worker over a 10,000-command queue, overflow fails closed with
  hysteresis recovery, dropped transitions counted and logged), the
  durable acceptance (submit awaits the initial task_executions row
  before the acceptance response; a create failure rejects the
  submission and nothing dispatches), every lifecycle transition
  enqueued through the one choke point (the QUEUED write is the
  create itself; REJECTED rides the response), the fail-closed
  paths (an unhealthy writer rejects submissions and pauses
  dispatch), and stop's ordered flush (final states persist, then
  the writer drains within the remaining budget). The first
  performance campaign confirms the contract's budgets with room:
  dispatch p99 0.76ms (budget 5ms), durable acceptance p99 4.52ms
  (25ms), writer drain 170,820/s (1,000/s), event emit p99 1.6us
  (100us) — scripts/bench_tasks.py carries the legs.
- The Task Runtime's Stage 2 — the plugin submission surface (the
  integration addendum section 11): the RunnerTaskFacade pins the
  authenticated (plugin, account) identity so a plugin's ONLY
  submission route is `ctx.tasks` — it passes task ids and payloads,
  never its own identity; ownership is unrepresentable on the call.
  The facade's wait is gentler than the runner's (a timeout returns
  None; a KeyError on an unknown id still propagates — awaiting
  asserts the id came from your own submission, inspecting via get
  is a query). The seams: CogServices binds the facade at attach
  (the cog path), PluginContext carries it (the event/lifecycle
  path — a handler can submit in response to an event and stay
  short-lived), and the PluginManager threads an optional runner
  through both. The end-to-end confirmation: the spy plugin submits
  a one-shot task through its context and the callable runs through
  the central runner — no plugin loop anywhere; the unwired stack
  fails closed (ctx.tasks is None).
- The Task Runtime's Stage 3 — recurrence (the integration addendum
  sections 3-9, 15): the TaskScheduler, a timing authority that feeds
  the existing runner — it decides WHEN an execution is requested;
  the runner still owns admission and execution. Schedules pin the
  definition version at creation: a replacement BLOCKS the schedule
  (the registry rolls stale references forward for the trail, but a
  live schedule never substitutes silently), an unloaded definition
  stops it. One occurrence at a time per schedule by construction —
  a schedule with an active occurrence holds no heap entry, and the
  outcome tail owns the next slot: fixed delay lands it after the
  outcome, fixed rate on the schedule's own timeline with the
  SKIP/COALESCE misfire policy when a callable overruns its slot.
  Rejected admissions retry with bounded exponential backoff and
  escalate to BLOCKED; failures apply the declared
  CONTINUE/PAUSE/STOP policy; ends_at completes the schedule. The
  persistence: the task_schedules table (migration v21) with
  revision-guarded writes, the occurrence identity (schedule_id,
  occurrence_number) riding the execution trail — the unique index is
  the duplicate-dispatch guard — and the ten TaskSchedule* events
  (never the payload). Recurrence is a declared capability
  (recurrence_allowed, off by default); the runner delegates
  schedule/cancel/pause/resume/get/list and stops its timers before
  draining, and the plugin facade carries the same surface with its
  identity pinned. 41 tests (28 over the data layer, 13 over the
  engine).
- The Task Runtime's Stage 4 — the Overseer integration (the
  integration addendum section 14): the runtime registers as the
  Overseer's eighth component (``task_runtime``, depending on database
  and scheduler) and the runner exposes ``health_source()`` — the
  frozen 13-field TaskRunnerHealth snapshot (queue and running counts,
  live and blocked schedules, the admission-refusal streak, the
  writer's fail-closed latch and queue depth, the dispatch and
  completion stamps, the queued and running ages), cheap by contract:
  counters read from memory, never a repository call. The verdict
  ladder lives in the Overseer's adapter, never re-derived at the
  source: the intentional lifecycle states map to UNAVAILABLE; a
  stalled persistence writer or accepting work without dispatching
  fails the component; queue pressure, the persistence queue
  approaching its bound, repeated admission refusals, and blocked
  schedules degrade it. Failure injection pinned end to end: an
  unhealthy writer lands FAILED with a high-severity incident, blocked
  schedules land DEGRADED with a medium one, and the boot pass
  assesses the bound source healthy. The framework boot constructs the
  runner itself (13.1's order - an empty registry, lazy workers, zero
  boot cost; the plugins' Stage-2 seam carries it and the canary stack
  is its first live user), binds its health_source as the eighth
  component, and stops it first in the reversed teardown; the Database
  grows the task_schedules repository attribute the schedule store
  rides. 26 new tests (8 over the
- The Task Runtime's Stage 5 foundations — the plugin integration
  seams (the addendum's sections 4, 9, 16): the scheduling surface is
  now the section-4 Protocol shape (all async, ``limit``-bounded
  listing, ``get_schedule``/``list_schedules`` on the facade) and the
  create is DURABLE — the row commits before the acceptance response,
  a create failure is a refusal, and a terminal schedule id
  re-incarnates rather than duplicating (one row per id; its state is
  the schedule's current truth). Recovery (9.3) now loads every state
  — terminal rows stay visible, PAUSED stays paused, and a schedule
  whose definition is unavailable BLOCKS, resuming through the
  registry's mutation observer the moment the plugin registers (never
  activated before registration, never left blocked after); a missing
  definition at dispatch BLOCKs (resumable) instead of cancelling.
  Plugins declare ``TASKS`` on ``PluginBase``: the manager registers
  them before ``on_enable`` and deactivates them when the LAST active
  instance unloads (another account's instance keeps them live).
  ``TaskContext`` carries the approved services facade (9): the
  bus-backed events seam (isolated per subscriber — a raising
  subscriber never fails the execution) and the SAME paced send
  pipeline the cog face rides, resolved per (account, plugin) and
  late-bound at bootstrap; no resolver or no account scope means no
  send lane, fail-closed. 11 new tests.
- The Task Runtime's Stage 5 — the ping canary, complete (the
  addendum's sections 16-17): the production ping plugin carries the
  ``heartbeat`` task (16.2's exact definition — one log line, one
  plugin-owned ``PingHeartbeat`` event, one small typed result, zero
  Discord outbound operations by construction) on a per-account
  schedule its ``heartbeat_enabled`` setting reconciles (16.3:
  default OFF, exactly one stable-id schedule, paused-resume on
  re-init, cadence changes re-create, deactivation cancels and stays
  visible). The manager routes ``SettingChanged`` to the ONE
  (account, plugin) its scope names — the reconcile seam (a setting
  change never auto-activates a deactivated plugin; an active
  plugin's own change is its to interpret). Three scheduler/writer
  defects the canary's acceptance surfaced, each fixed at the root:
  a double-reconcile race built two live schedule instances (the
  occurrence numbering restarted over history and the duplicate-
  dispatch guard fired on legitimate rows — the id is now CLAIMED
  synchronously before the durable create, un-claimed on refusal);
  the writer's drain worker only spawned on start()/flush (rows sat
  'queued' until shutdown — the lazy lane now completes on the
  enqueue path); and the durable schedule row froze at creation (the
  outcome record now advances next_run_at, the last execution, and
  the counts — 17.4's receipt). The 17-category acceptance suite
  runs the REAL production plugin against a real runner, real v21
  persistence, a real bus, and the real manager: registration and
  settings, execution with the zero-outbound assertion, the event
  family sharing the execution identity, three-iteration persistence
  with distinct rows and a drained writer, the Overseer verdict with
  counts, deactivation idempotence and re-enable, and shutdown
  rejection with restart recovery — one schedule, no duplicates, the
  misfire policy applied. 11 canary tests + 3 wiring tests for the
  setting route.
- The Task Runtime's completion arc continues (sections 17, 19): the
  canary's LIVE phase passes every category against the real
  ``build()`` composition — the actual bootstrap, the actual settings
  path (schema-validated, persisted, ``SettingChanged`` routed to the
  scoped plugin), three iterations with the event family sharing the
  execution identity, the durable trail advancing, the Overseer
  reporting healthy live, then a full shutdown/restart cycle: the
  schedule row survives, recovery reloads exactly one, and the cadence
  continues. The wire seam lands as stage 6's enabling surface: the
  ``wire`` concurrency scope (one bucket per ACCOUNT, deliberately
  distinct from the account scope so a plugin task holding its account
  bucket never deadlocks against its own wire work — the lane
  serializes cross-definition, the outbound scheduler's model) and
  per-submission priority (``TaskRequest.priority`` overrides the
  definition's declared priority in the dispatch queue; the wire path
  carries the caller's LOW/NORMAL/HIGH — the facade never exposes it
  to plugins). The plugin-author reference gains its task-runtime
  section: declaring ``TASKS``, the callable and its cancellation
  checkpoints, ``ctx.tasks`` submit/wait, recurring schedules with
  the durable-create guarantee and restart semantics.
- Stage 6, the scheduler handover: the Task Runtime is now the wire's
  dispatch authority and the outbound scheduler is its admission
  facade — submit() queues into the per-account heaps exactly as
  before, an admission chain per account drives ONE wire execution at
  a time through the runner (the ``wire`` concurrency scope is the
  serialization backstop; ``exempt_from_runner_bounds`` keeps the
  limiter the send authority — the pacing invariant — so the runner's
  caps bound plugin-declared work, never the wire), and the callable
  is the scheduler's own attempt loop unchanged: guard, gate, acquire,
  sender, classification, the audit/history tails. The lane worker,
  its spawn/teardown machinery, and the ghost-task shapes are gone;
  stop()/estop/cleanup semantics, stats/pressure, and the LOW
  anti-starvation rule are preserved — the 60-test scheduler suite,
  the account-manager/services/hardening batteries, and the live
  real-bootstrap canary all pass unchanged through the facade. The
  bootstrap binds the runner at construction and stops it LAST (the
  wire dispatch outlives the plugin drain); a scheduler without a
  runner fails closed on submit. (This entry also restores the Stage 4
  entry's head, lost to an earlier edit in this wave: the Overseer
  integration below is that entry, whole again.)
- The CI checks are categorized by name: the lint checks (ruff lint,
  ruff format, the requirements export sync, the pyright ratchet) moved
  out of the unittest job into their own ``Lint`` workflow (reused by
  the weekly health sweep like the test gate); the test matrix legs are
  ``Tests (3.13, windows)`` / ``Tests (3.13, linux)`` (was ``unittest
  (3.13)`` / ``unittest (3.13 linux)`` — the Windows leg's name is the
  ruleset's required context, and the ruleset was updated to the new
  name in the same change); the security workflow is ``Security``. The
  new lint.yml's actions joined ``actions.lock`` (zizmor's pin audit
  reads it per workflow path), and the opt-in live-ruleset cross-check
  was realigned to containment semantics (its equality assertion
  predated the second matrix leg and never survived an opt-in run).
- The handover's review rounds (two CodeRabbit passes over the pending
  range, fifteen findings total): the estop now forces the wire
  EXECUTION — not just its admission bridge — so a sender blocked under
  ``timeout=0`` cannot hold the account's wire lane after "halted"
  (the runner's ``cancel`` grew a framework-only ``force`` seam: the
  wire callable IS the scheduler's attempt loop, so a hard cancel is
  exactly the old lane's estop semantics; plugin callables never
  receive it — their cancellation stays the checkpoint contract). The
  wire callable refuses a payload naming a task the execution does not
  own (the wire id lives under the plugin's key, so the plugin's own
  facade could submit it — the account and plugin are the runner-pinned
  identity, never the payload's say-so). A bridge torn down mid-durable-
  create leaves no SUBMITTED zombie: the runner's submit lands the
  abandoned record REJECTED. The wire policy's no-deadline is explicit
  (``timeout=None`` — the shim's own timeout governs the sender, a
  policy deadline would cancel a legitimate 429 park). The remaining
  findings were refuted by the code: the bootstrap and the simulator
  both bind the runner before any submission, and the persistence
  protocol's recovery wake is implemented and pinned by its own test.
- The Task Runtime's Stage 4 — the Overseer integration (the
  integration addendum section 14): the runtime registers as the
  Overseer's eighth component (``task_runtime``, depending on database
  and scheduler) and the runner exposes ``health_source()`` — the
  frozen 13-field TaskRunnerHealth snapshot (queue and running counts,
  live and blocked schedules, the admission-refusal streak, the
  writer's fail-closed latch and queue depth, the dispatch and
  completion stamps, the queued and running ages), cheap by contract:
  counters read from memory, never a repository call. The verdict
  ladder lives in the Overseer's adapter, never re-derived at the
  source: the intentional lifecycle states map to UNAVAILABLE; a
  stalled persistence writer or accepting work without dispatching
  fails the component; queue pressure, the persistence queue
  approaching its bound, repeated admission refusals, and blocked
  schedules degrade it. Failure injection pinned end to end: an
  unhealthy writer lands FAILED with a high-severity incident, blocked
  schedules land DEGRADED with a medium one, and the boot pass
  assesses the bound source healthy. 26 new tests (8 over the
  snapshot's facts, 14 over the ladder, 4 over the binding).
- Dependency wave (issue #41): coverage 7.17.5 -> 7.18.0, flet
- The fourth round: the V3 scopes now match the tree (the architecture
  guidelines apply to `libzentsuite/**` via the object form; the four
  package-relative instruction globs carry the `libzentsuite/`
  prefix), the retry-cap overflow records its loss at the moment of
  the drop, and an interrupted rollback abandons its deferred
  incidents before the telemetry drains (the same treatment the
  Framework's worker step gives them).
  1.1.3 -> 1.1.4, httpx 0.28.1 -> 0.29.0, uvicorn 0.54.0 -> 0.55.0,
  with platformdirs and cyclonedx-python-lib riding along in the dev
  tree. The runtime export (requirements.txt) is unchanged — every
  bump lives in the dev/test/optional surface; pip-audit is clean on
  the new lock and the suite is green on the upgraded stack.
- The test runner is pytest + xdist (`-n auto --dist loadscope`);
  `unittest discover` retired — each CI/gate leg drops from ~7.5
  minutes to ~2m45s. pyright (basic mode, 3.10 target) owns static
  typing with the equality ratchet at `.github/pyright-baseline`
  (opened at 72, marched to 0); mypy retired from the dev group and
  the lock. `scripts/local-ci.sh` is rewritten as the clean
  seven-step code-quality gate — the CodeRabbit machinery left the
  gate entirely (it reviews PRs on GitHub, not local runs).
- The project is platform-independent. No platform-only modules remain:
  the benchmark sampler and the DB worker-thread telemetry measure CPU,
  memory and handles with a stdlib clock plus the optional `psutil` (dev
  group), falling back to a plain `/proc` read on Linux and reporting
  memory as unavailable — never zero — where neither can observe the
  process. The suite is green on native Windows (seven capability-bound
  tests skip with their reason); the local gate and `scripts/run_tests.sh`
  run from Git Bash. CI runs the suite on Windows (the owner's
  platform) on 3.10; the local gate proves the same suite on any
  machine, Linux included. The duplicated pyright step is gone, and the
  step now parses
  its count with the project's own interpreter.
- The local gate runs ONE suite leg (3.10 + coverage) instead of
  two (3.10 plain; 3.13 + coverage): CI runs 3.10 only and never
  ran the 3.13 leg — duplicated effort costing ~10 minutes per
  gate run. The coverage floor is now measured on the 3.10 leg,
  and the local `.venv` matches the gate interpreter.
- The push protocol swaps its enforcement point: the local
  full-suite gate (`scripts/local-ci.sh` + the stamp/hook
  mechanism) retires; `scripts/preflight.sh` (ruff + pyright,
- The Python source folds into a single libzentsuite/ package:
  every import becomes libzentsuite.core.*, libzentsuite.adapters.*,
  etc. — the wheel ships collision-free names instead of the flat core,
  dapters, database top-level packages that could collide with any
  other package. main.py becomes libzentsuite/__main__.py with a
  [project.scripts] console entry point (python -m libzentsuite and
  libzentsuite both work). The 9-item PROD list in every config
  (ruff, pyright, preflight, CI, coverage) collapses to one name.
  plugins/ stays at the repository root (runtime-discovered, not a
  package). 142 files rewritten, 702 import lines changed.
  seconds) runs before every commit, and the CI runner is the
  merge prerequisite. Every PR carries its tags and the body
  format (`.github/PULL_REQUEST_TEMPLATE.md`): Summary, Testing,
  Pre-PR review, General Info — the body is the certification
  narrative, honestly stating what was verified and what was
  NOT re-verified. The swap's evidence: the local gate produced
  ~50% environmental false positives under machine load while
  the isolated runner caught the one real bug the gate missed
  (the float cancellation). The runner is the better oracle.

### Fixed
- A retried message task is no longer dropped from the outbound audit
  trail when only its last attempt failed before the wire. The scheduler
  classified "never sent" from the terminal exception alone, so a retry
  that failed in the sender's pre-flight (for example after the account
  was removed) erased the record of an earlier attempt whose
  ``ConnectionError`` left it unknown whether Discord received the
  message. The classification now applies to a task's first attempt
  only; after a retry the task stays audited (PR #48 review).
- A message task that targets an unknown account no longer leaves a
  phantom row in the outbound audit trail. The scheduler classifies a
  failure as never-sent by exact class name, and the sender's raise had
  become ``AccountNotFound`` (a subclass of the listed ``AccountError``)
  earlier in this release, so it fell out of that set: a row was written
  for a message that never left, and the pacing checks read its
  timestamp as a real send (PR #48 review).
- The Flet status page no longer shows an unmeasured incident count as
  zero: with monitoring unwired ``ControlAPI.status()`` carries
  ``"overseer": null``, and the page read "Open incidents: 0". Health
  and incident count read ``unknown`` there now, while an explicitly
  reported zero stays 0; the lines come from a plain function the tests
  can run without flet (PR #48 review).
- On the REST surface, 404 now means the account is missing: every
  ``AccountError`` used to answer 404, including invalid names,
  duplicates, and invalid states such as starting an account that is
  already running. "No such account" raises ``AccountNotFound`` (a new
  subclass) and keeps 404; the other account errors answer 409 (PR #48
  review).
- An interrupted plugin-data write rolls back before releasing the store
  lock: a write cancelled mid-statement used to leave SQLite's write
  transaction open when the task lock went free, so the writer lock
  blocked every other connection to the file until a later operation
  happened to commit, and that commit would also have landed whatever the
  interrupted statement left behind. Every write now rolls back on any
  exit that is not a commit, cancellation included (PR #48 review).
- A schedule replaced under its own id no longer reaches the heap: a
  terminal schedule can be re-created under the same id, and the
  cancelled original's ``schedule()`` call, resuming after its create
  awaited, still published and entered the heap at its own earlier due
  time, which dispatched the replacement before the replacement's
  start. The continuation now belongs to whoever still owns the id, and
  a submission answered after an operator transition reports the
  schedule's real state instead of ACTIVE (PR #48 review).
- The local gate explains itself: ``scripts/preflight.sh`` exited 1
  without a word whenever pyright reported errors (``set -e`` met
  pyright's exit status on a ``pipefail`` pipeline), discarded the
  diagnostics, could never have passed against a non-zero baseline, and
  did not read pyright's singular "1 error" as a count. It now prints
  the count against the baseline and the failing lines, and a crashing
  pyright is named with its exit status. Pinned by tests that run the
  gate against a fake ``uv``.
- The review round over the task-runtime robustness batch (2 findings,
  both in the create-race repair): the repair no longer writes once a
  replacement schedule has claimed the id (its ``INSERT OR REPLACE``
  resets the row, and the original's CANCELLED state landed on the
  replacement's row), and it stands down when an engine write has
  already moved the row. It used to reserve the revision only after its
  write returned, so a resume firing mid-write reused that revision and
  was refused.
- The Task Runtime's robustness second round (concurrency audit):
  a FAILED ``stop()`` was permanently wedged — the stop latch held the
  stale exception, every later stop() re-joined and re-raised it, and
  submissions rejected forever; the latch now clears on failure (a
  retry stop() runs a fresh teardown, TaskScheduler's own fault-gate
  semantics). An operator cancel/pause racing the durable schedule
  create diverged memory from the row (the transition fired before the
  row existed and was swallowed; the create then committed the
  pre-await state, and a restart resurrected a cancelled schedule as
  ACTIVE) — a post-create repair lands the live state on the row, and
  the revision counter resyncs. One malformed recovery row killed the
  whole schedule recovery — and with it the runner's start() and the
  boot — rows are skipped loudly now, the rest recover. And an
  overflowed persistence latch with a dead drain worker parked
  ``wait_recovered()`` forever (every enqueue refused before its own
  worker-ensure; nothing respawned the drain) — the recovery wake
  ensures the drain itself.
- The review wave's round over the bugfixes range (11 findings: 6 fixed,
  1 test hardened, 4 refuted with evidence): the account connectivity
  probe excludes the mid-stop window (the pinned stop order flips
  ``stop_requested`` before the status lands STOPPED — a member whose
  stop is landing passed the gate as connected for that window); a dead
  recurrence tail re-arms only when the execution is truly gone — a
  wait() that raised while the record is still live would otherwise let
  the timer double-dispatch the schedule; the chain-run insert carries
  its own ``WHERE NOT EXISTS`` duplicate guard (two RACING deliveries
  of one signal cannot both start runs — the pre-check was the belt,
  the insert is the braces; terminal triggers never dedupe); the
  plugin-data conflict path closes its diagnostic read transaction
  before raising out of the store lock; the UI client maps interrupted
  response bodies and malformed JSON into ``ApiUnavailable`` (an OSError
  arm subsumes the socket failures the narrower arms missed); and the
  submit/stop zombie test's persistence double now refuses post-stop
  transitions like the real writer — the test pins the honest contract
  (the in-memory terminal landing is the fix's guarantee; the trail
  write is best-effort once the writer closed).
- The small-robustness sweep: the telemetry flusher's failure is
  retrieved and logged at the join (asyncio.wait never raises it — the
  old except around the wait was unreachable, and a failed flusher
  surfaced only as a GC-time warning); ``Overseer.status()`` degrades
  its incidents field on a transient repo hiccup exactly like its
  cheaper sibling ``health_line()`` instead of failing the whole
  surface; the workspace leave path dropped a dead repository read
  whose result fed a ``pass`` branch; ``cooldowns_list`` checks the
  account row is a dict before the walrus read (a non-dict row would
  have raised AttributeError on the whole status surface); and the
  live-log closing banner got its missing closing parenthesis.
- The Flet UI's client and status page meet their contracts: the
  ApiClient had no timeout and no error handling — a stalled core API
  hung the UI thread's page builder forever, and any non-2xx killed it
  with a raw traceback. Every request is bounded (5s) now and every
  transport failure raises ``ApiUnavailable``, which each page renders
  as its error state. And the status page was built against the TEST
  STUB's payload shape (``status``/``plugins`` keys that never existed,
  ``accounts`` rendered as the raw list repr) — it renders the real
  ``ControlAPI.status()`` contract now: suite health and open incidents
  from the overseer line, the account count, warnings, and uptime.
- The recurrence engine's failure paths (task-runtime concurrency audit):
  an unguarded bus publish raised through the timer task — killing
  recurrence for EVERY schedule until some later event respawned the
  timer — the publish is guarded like the runner's own now ("a
  publication failure must never strand a transition"). An outcome tail
  whose runner.wait() raised wedged the schedule on its one-active slot
  (no heap entry, no tail — recurring nothing, forever, in state
  ACTIVE) and its exception surfaced only as a GC-time warning — the
  slot releases in a finally, the tail failure is retrieved and logged
  at the task boundary, and the schedule re-arms at its interval. And
  ``stop()`` no longer swallows the CALLER's cancellation together with
  the inner timer's — ``outer_cancel_pending`` attributes the source
  (read-only) and a cancelled stop now propagates as cancelled instead
  of completing normally.
- The hot-path efficiency batch (I/O and allocation waste the audit
  measured): single-row persistence batches now ride the same
  one-transaction ``add_many`` (per-row ``add()`` paid
  BEGIN+INSERT+prune+COMMIT each — with a sub-second drain interval the
  steady state IS batches of exactly one); the rate engine's waiter
  prune skips the list copy + heapify when no waiter died (it runs up
  to three times per waiter iteration on the path every outbound send
  traverses); the Discord adapter's message cache resolve stopped
  materializing a ~1000-reference list per action and its per-message
  ``discord.ext.commands`` import moved to once-per-connect; the
  incidents repository's orphaned-transition sweep runs only when
  retention actually removed rows (it was a ~15k-row NOT IN scan on
  every insert at steady state); ``PersistQueue.put`` reports its own
  drop (the telemetry recorder took ``stats()`` twice — two lock
  acquisitions per record); and zero-subscriber audit records skip the
  subscriber-list copy. ``_prune_newest`` returns its removed-row count
  (the sweep's gate) and closes its cursor per the layer's own rule.
- The simulation runner reaches production's terminal-trigger parity:
  its chain-trigger handlers ran INLINE on the bus dispatcher with
  nothing in teardown ever closing them — during the scheduler's drain
  stop, completed tasks published terminal events whose triggers then
  fired chain steps against a scheduler that had already stopped (the
  exact hazard production's nursery exists to prevent: steps FAILED,
  their signals acked lost). The runner now spawns terminal triggers
  through the SAME ``TerminalTriggerNursery`` production uses (moved to
  ``core/_asyncutil.py`` as the one shared owner of the discipline),
  closes it FIRST in teardown — mirroring ``Framework.shutdown``'s own
  first step — and adds the tail bus drain after the accounts stop (the
  shutdown-narrative events contractually delivered).
- Plugins see owner ids only: the raw ``.env``-holding ``Credentials``
  object crossed the plugin boundary as ``services.credentials`` — a
  plugin scoped to account A could read account B's legacy
  ``DISCORD_TOKEN_<NAME>``, the dashboard token, and the full env
  snapshot, while the contract advertised "fleet credentials (owner
  ids)". Plugins now get a frozen ``PluginCredentialsView`` (owner
  ids, nothing else); the module docstring's promised-but-never-built
  view class exists at last.
- The REST surface implements errors.py's documented contract ("both
  interfaces render them as plain 'error: ...' lines / 400 responses"):
  domain errors (unknown account, invalid usage, unknown plugin/task)
  were opaque 500s with a server traceback — they map to honest 4xx
  responses now (the CLI's render_error vocabulary as HTTP), while
  internal failures keep their 500. With that, the profile surface's
  validation closed: a mistyped ``schema_version`` no longer crashes
  the create route's ``int()`` into a 500 before the facade sees it,
  and the PATCH path's raw pass-through no longer stores a poisoned
  row that broke every later read of the list (the repo's coercion
  raised on the whole endpoint) — both die at the facade boundary as
  ValueError, alongside mistyped description/settings, the
  duplicate-create DatabaseError (now the client error it always
  was), and the missing-profile update (ProfileError, not a bare
  KeyError that surfaced as a 500).
- The workspace dispatch guard reads live facts: both its
  framework-safety and connectivity facts were hardcoded True (with two
  comments claiming the opposite of each other), so policy checks 1 and
  3 were reachable only from tests — a STOPPED workspace member passed
  the gate and burned send retries and pacing budget against a policy
  that believed it connected. The guard now takes a connectivity reader
  (wired to the account manager's new cheap ``is_connected`` probe) and
  the scheduler's halt state (a new public ``halted`` property over the
  estop-sweep/faulted-stop/stopped barrier), wired in bootstrap after
  the account manager exists per the setter's own late-binding contract.
  A stopped member's sends now park at the gate with the honest reason
  instead of failing at the send hook.
- A redelivered signal no longer re-fires its chain: signal delivery is
  at-least-once (a failed delivery counts an attempt and retries), and
  ``ChainRuntime.on_signal``'s contract claimed redelivery was deduped by
  the started run's existence — the code never implemented the check, so
  every retry started a brand-new run and re-executed every step's paced
  send. The fire path now probes for an existing run of the chain with
  the same ``triggered_by`` and starts nothing on a redelivery; an
  interrupted run is left for the reconciler's repair, never blindly
  replayed.
- The Task Runtime audit trio (concurrency audit): a submission whose
  durable create awaited across ``stop()`` used to enqueue a QUEUED
  zombie no teardown step ever touched — its ``wait()`` parked forever,
  the record never evicted, and the scheduler's admission chain wedged
  on it; it now lands CANCELLED (the trail row never reads "queued"
  forever) and answers REJECTED, and an abandoned submission whose row
  already committed lands CANCELLED too. The health snapshot's
  oldest-queued/oldest-running ages kept the NEWEST record's age (the
  comparisons were inverted), so a genuine dispatch stall with
  continued submissions read young — the exact incident the Overseer's
  dispatch-stall derivation exists to catch could never fire. And the
  scheduler→runner wire seam fed the scheduler's lower-value-first
  Priority scale into the runner's higher-value-first queue hint
  untranslated, so a LOW send outranked every HIGH one in the dispatch
  queue — the seam now translates, and the facade's urgency survives
  the handover.
- The workspace reconciler's first sweep runs on a fully-wired boot: it
  used to fire before the plugin manager existed, the send hook was
  wired, and the scheduler started — so a crash-recovered pending
  signal was consumed by a chain execution whose invoker failed on an
  unbound seam, the step recorded FAILED, and the signal was acked
  delivered: the durable trigger permanently lost on the ordinary
  recovery path. The sweep now runs after ``scheduler.start()`` — the
  mirror of the shutdown order (which stops the reconciler before the
  scheduler drains) — and a failed build rolls the reconciler back
  before the services its passes drive. A two-life integration test
  (boot, crash, recover over the same durable state) pins the fix and
  fails on the old order with the exact unbound-variable error.
- The plugin-data store inherits the main database's full discipline: its
  ``put`` version guard is atomic IN the SQL (the read-then-write window
  that let two concurrent writers both pass the check and double-bump —
  silently clobbering one — is closed; a racing creator now surfaces as
  VersionConflict, never a raw IntegrityError), every operation
  serializes through a task lock (one aiosqlite connection is one shared
  transaction — interleaved statements cross-committed other tasks'
  partial writes), cursors close per the layer's own rule, a failed
  ``connect()`` closes the connection instead of leaking the
  interpreter-keeping worker thread (and a retry starts clean, not a
  false success over a half-configured connection), and ``close()``
  waits bounded for an in-flight write before closing anyway. The
  concurrent-writer race, the create-expectation, and the connect
  failure path are pinned by new regression tests.
- OpenTelemetry shutdown waits for each provider to finish flushing, even when
  its close task is cancelled. Flush failures remain in the framework shutdown
  record and warning when the caller cancels teardown.
- The entrypoint references healed: 20 live docs, docstring, and
  ``.env.example`` references still named ``main.py`` (folded into
  ``libzentsuite/__main__.py`` with the package wave) — including the
  live-debugging toolkit's subprocess call, which exec'd the dead
  file path. The README's layout tree shows the folded package now,
  and bench_hot's docstring stopped describing the retired
  dashboard's serializer.
- The API token gate fails closed: a missing configuration no longer
  serves every route unauthenticated, the compare is timing-safe
  (secrets.compare_digest), and /api/ws authenticates on the
  X-API-Token header BEFORE the handshake completes — a missing,
  wrong, or unconfigured token rejects the handshake itself (the
  token never rides the query string; the flet design contract's
  mandated seam). The token matrix (missing/wrong/correct, HTTP and
  WebSocket, plus the unconfigured case) is pinned in
  test_fastapi.AuthGateTests.
- The security workflow's bandit leg scans the real production tree
  again (libzentsuite scripts plugins — the list still named the
  pre-fold layout, so the leg scanned nothing) and the medium the
  broken scan had been missing is gone at the root: evaluator's
  telemetry dict named requests tripped B113's HTTP heuristic; it is
  request_stats now, no suppression. test_ci_workflow gains the
  stale-list guard (a scan path that stops existing fails the suite)
  and test_workflow_scan_paths generalizes it to every workflow scan
  surface — ruff, pyright, pytest, coverage, bandit.
- The local gate sees the whole production tree: the preflight ruff
  and pyright legs and the `[tool.pyright]` include carried only
  `libzentsuite/` while CI scans `libzentsuite scripts plugins` — an
  edit under `scripts/` or `plugins/` could pass the local gate and
  fail the runner. The gate, the include, and CI now share one scope.
- The workspace reconciler now stops on `Framework.shutdown()`. Its
  slot in the ordered teardown list carried a comment but never the
  step — the 30 s loop (outbox sweeps, deletion resumption, interrupted
  run repair) outlived teardown and swept a closed database, its errors
  eaten by the pass's own `suppress(Exception)`. Found by the repo-wide
  integrity audit (2026-12-02), which also repaired a truncated README
  note, a half-lost CHANGELOG entry (PR #27's review round 7, rebuilt
  from the knowledgebase record), two glued CLI verb lists in the docs,
  two short rst underlines, and a stale `integration.md` reference.
- The Overseer's health verdicts stay CURRENT: a same-state
  observation now refreshes the component's reason text (still no
  transition, no event), and the account manager's reason counts
  RUNNING accounts over the roster. A real-time observation run (booted
  stack, accounts registered but never started, 100 s of live passes)
  caught the first pass's verdict frozen for the whole run — "0 accounts
  up" and "baseline pass" while later passes computed real verdicts the
  registry discarded.
- The Overseer's second review round (PR #43, 16 findings): the
  evaluation pass commits or leaves nothing — incidents move to the
  retry queue's ownership before the pass's next await (a cancellation
  during the security review or during a later write no longer
  discards them), counter baselines advance only with the recording,
  a failed account observation skips the plugin pass instead of
  assessing zero plugins into a fake recovery, a failed observation
  keeps its stall conditions (no clear-and-reopen flap), and the
  retry queue's overflow is reported (``incidents_deferred_dropped``)
  instead of counted where nothing read it — and the bound binds
  re-queued writes only, so a pass's own incidents are always attempted
  (a full queue no longer swallows the newcomer once storage recovers),
  and shutdown drains the retry queue: the worker's stop makes one
  bounded final write attempt before the database closes — unwritten
  incidents are counted and reported, never lost silently; a shutdown
  interrupted mid-drain abandons the re-queued remainder with the same
  report (teardown continues past the cancelled step — the database
  still closes); the telemetry teardown
  owns its lanes (the armed flag flips only once the drain returns —
  a racing second call cleared the critical queue under the drain and
  raised IndexError out of shutdown; a cancelled stop still stops the
  ordinary lane; a landed fallback row leaves the critical lane, so a
  later row's timeout never counts it lost, and a FAILED row retires
  at once — counted, never recounted or rewritten); an unreadable incident
  tally reads ``None`` instead of a measured-looking zero; a master
  key that cannot decrypt stored credentials reaches the incident
  store as the high ``security.keys`` finding (the probe used to
  swallow its own failure, leaving the audit's branch dead); incident
  mutations audit only after they succeed; ``telemetry_keep=0``
  disables pruning instead of wiping the whole trail on every write;
  and the incident store's database-assigned id contract is stated
  honestly (a carried "id" was promised preserved, with collision
  errors that never existed).
- The CLI reference's command list is restored and pinned: a
  glued-list repair had dropped the ``credentials`` subcommands and
  the ``cooldowns`` and ``plugins`` groups behind the line it fixed;
  the list now also names ``profiles`` and ``workspaces`` (routed
  groups the paragraph never listed), and a test pins the paragraph
  to the dispatcher's own ``HELP`` registry so an edit to either side
  that forgets the other fails. A duplicated empty ``## [Unreleased]``
  heading (introduced with the Overseer entry) is removed.
- Two timing flakes the first Windows CI run of the portability branch
  exposed: the quiet-sender collector raced its own 0.05 s idle timeout
  against a 0.02 s staging sleep (now 0.5 s vs 0.1 s — 5x margin), and
  the PerfCollector p50 assertion hit Windows timer quantization (a
  10 ms sleep measured 3.8 ms on the ~15.6 ms tick grid — now a 50 ms
  sleep with a 20 ms floor, which undershoot cannot cross).
- The identify-gate timing family gets the margin medicine: the wave
  budget's slack covers the 0.232s of scheduler lateness a 4-worker
  gate run produces (0.20 was 32ms short), the depth projection fires
  under any arrival staggering a loaded loop produces (max_wait
  0.45 to 0.20 - at 0.45 the queue never reached projection depth and
  zero waiters failed), and the pacing sampler's second honesty limit
  ("read no clock" under a stalled stats call) joins the re-measurement
  path alongside "cannot be judged". Riding along: the exporter
  fixture's plugin-owned bot_id guard (PR #33's review finding, parked
  through the merge).
- The teardown takeover race (reproduced deterministically,
  2026-11-25): a second teardown waiting on an in-flight one
  could observe an already-cancelled owner as still live when
  its patience expired in the same event-loop batch as the
  (`on_unload`) ran nowhere. The waiter now waits for
  EITHER outcome - the completion event or the owner task, whichever
  first (a prompt takeover), then drains
  one loop turn before re-checking: the drain runs every
  already-queued step first — including the owner's unwind — so
  a decided abandonment is never misread as a live owner, and a
  genuinely parked owner still bounds the wait. Regression test
  included (coalesced-deadline coercion; fails on 3.12+ pre-fix).
- The restart-matrix cooldown assertion bounded the whole
  restart sequence at 5.000s of wall time — a loaded Windows
  runner took 5.014s (294.9859 against a 295.0 floor). The
  bound now tracks measured elapsed (300 — elapsed — 0.25s),
  which is what the test actually means.
- The pacing sampler's honesty limit is a re-measurement, not a red
  gate: "pacing cannot be judged for this run" fires when a poll lands
  more than an interval late (multi-second callback stalls on a busy
  desktop, observed in-gate 2026-11-25) — a limit of the MEASUREMENT,
  not a verdict about pacing. `Stack.pacing_stamps` gained a `first`
  window offset and `pacing_stamps_with_retry` re-triggers the flow
  and measures the fresh window (a real spacing violation never takes
  that path); both pacing tests use it.
- Portability defects the first native-Windows run exposed: a hard
  `import resource` made the whole benchmark package unimportable;
  exception locations were built with a `/` split that returns the whole
  path on Windows; three tests hardcoded a `/tmp` key path; a test-side
  directory fingerprint keyed on OS separators; the gate parsed its
  pyright count with the system's `python3` (on Windows often the Store
  stub) and a `/tmp` path embedded in a Python literal;
  `scripts/run_tests.sh` still invoked the retired `unittest discover`
  and only knew the POSIX virtualenv layout.
- Three telemetry tests closed their database only after the temp
  directory had been removed. POSIX forgave the unlink of an open file;
  Windows refused the delete. Databases now close inside the scope that
  removes them.
- The scheduler unit tests slept for a fixed 10-500ms and then asserted
  a state. On a loaded event loop (the 3.10 leg under four xdist
  workers on a four-thread Windows machine) a task was still `queued`
  when the 50ms sleep ended: five failed in the gate, eleven distinct
  ones across three deliberately starved rounds. Every wait is now on
  the observable — the published terminal event, the recorded acquire
  call, a set event — and those rounds pass on 3.10 and 3.13.
- The full-stack pacing tests prove spacing on the pacer's own
  spacing-clock stamps (`ratelimit_stats`), which stay a full interval
  apart under any load, and that no send reached the wire before its
  stamp. No fixed floor is asked of a measured wire gap any more: the
  pacer stamps at the expected wire instant, so a send that load delays
  shortens the next gap by exactly its lateness (one send running 110ms
  later than the next left a 1.3896s gap under the gate's coverage leg).
  Regressing the pacer to 1.42s on purpose now fails both tests at the
  stamp assertion; the exact interval itself is pinned by the engine's
  unit tests under an injected clock. A sampler timeout carries the
  framework's newest log lines.
- The exporter fixture's DM idle window in the full-stack tests is 3.0s,
  the value the simulation scenarios give it. At 0.6s the gate's
  coverage leg collected no pages and the flow sent no chunk.
- `test_rich_model`'s pipeline test read the audit rows the moment the
  task statuses flipped; the rows are written in the finish tail, after
  that. It waits for the published terminal events now.
- The simulator's `pacing_respected` scenario measured wire gaps against
  a 100ms budget and failed the gate's coverage leg on a healthy pacer
  (1.473s for a 1.6s interval: one send 127ms late). Lateness is part of
  a measured gap, so the budget is 300ms now, and the check is described
  as what it shows (pacing in force; a bypass collapses the gaps) rather
  than as the hard floor on the wire.
- The CI-workflow guard against a bare `python3` missed the heredoc
  and backtick forms, and no test checked that it could catch
  anything. It now recognises the word in any shell position and has
  a test of its own. A `#` inside quotes is no longer taken for a
  comment, and an escaped quote no longer opens a string: both
  `echo '#'; python3 -m pytest` and `echo \" " # "; python3 x` used to
  pass the guard.
- The README gave only cmd's `set UV_PYTHON=3.13` for pinning the
  interpreter. In bash `set` assigns a positional parameter and exports
  nothing, so Git Bash users got no pin. The `export` form comes first
  now, with the cmd and PowerShell forms labelled.
- The full-stack pacing sampler records the limiter's own clock
  readings and rebuilds each stamp from the very one that produced its
  age. Reading the clocks around the call, as it first did, let a thread
  the OS descheduled in between move a stamp: later, and a healthy send
  failed; earlier, and a send that left early passed.
- The pacing sampler refuses to record a stamp that does not advance:
  two sends matched to one grant mean the sampler fell behind, and the
  failure says that instead of reporting a zero gap that looked like a
  pacing violation.
- The workload test waits for the TaskCompleted event itself before
  reading the log tail. The audit rows it waited for are written before
  the event is published, so the assertion could race.
- PR #27 review round 7 (2026-11-18), all nine findings:
  `ControlAPI.plugins_set_enabled` now validates the account and
  plugin BEFORE mutating/auditing (the facade convention — an audit row
  could ride a no-op for an account the plugin manager knew but the
  registry did not); `reconcile_plugin_cogs` fails closed on an unknown
  account and rolls back a stop race; `build()` locates the side-car
  files (`credentials.key`, `plugin-data.db`) from the passed
  `database`, never the default path; chain definitions must carry a
  `name` and validate before persisting; the actor/follower fixture
  split (`ldp_worker` / `ldp_follower`); `Framework.shutdown_failures`
  becomes the durable teardown witness; `scripts/local-ci.sh` parses
  `--review` anywhere on the command line and scopes the venv. (The
  list was truncated to its first clause by a bad edit; reconstructed
  2026-12-02 from the round's knowledgebase record.)
- Dead code removed: the `[tool.mypy]` section in `pyproject.toml`
  (mypy was retired from the dev group and the lock; the config
  described a CI step that no longer runs) and two stale `__all__`
  names in `interfaces/cli/__init__.py` (`format_group_snapshot`,
  `format_groups` — functions that no longer exist in
  `commands.py`).
  plugin BEFORE any state moves (an unknown account used to get a
  success echo plus an audit row — reconcile was silently no-op), and
  its `surface` default matches every sibling mutation (`"api"`);
  `AccountManager.reconcile_plugin_cogs` fails closed on unknown
  accounts and takes back cogs it freshly hosted when a `stop()`
  lands mid-pass (the pre-await bot could leave a cog attached to a
  disconnected client); `Framework.shutdown()` records cleanup
  failures on `shutdown_failures` (the warnings died with the
  detaching log bridge — a failing `database.close()` still read as a
  graceful shutdown); the live-debug harness passes `db_path` so the
  plugin-data side-car and the credential key stay in its disposable
  workdir instead of the live `state/` (the same gap in the
  integration/hardening test boots is closed with it); the harness's
  `follow-burst` chain definition carries its required `name` and is
  validated through `ChainRuntime.parse_definition` before persisting
  (a nameless row could never match its trigger and blocked signal
  intake workspace-wide); the chain probes' actor/follower roles are
  split into `ldp_worker`/`ldp_follower` fixture plugins (the
  follower's sends re-matched ldp_worker's own terminal trigger and
  its handler re-emitted `chain-done` — the probe self-perpetuated
  runs); `scripts/local-ci.sh` parses `--review` anywhere on the
  command line (it was only checked as `$2`, so
  `./local-ci.sh --review` skipped the review while still declaring
  "safe to push") and scopes the persistent Python 3.10 venv to the
  checkout with an flock through the 3.10 leg (two checkouts with
  different lockfiles used to mutate one shared environment under
  each other's running tests).
- The pre-push review over the pending range (2026-11-19, 8 findings,
  6 fixed / 1 resolved by the gate restructure / 1 triaged): a
  cancelled `Framework.shutdown()` owner now FINISHES joining the
  terminal-trigger reap before its cancellation propagates (the bare
  shield surfaced the Cancel immediately while the detached reap kept
  unwinding against dependencies shutdown was already closing);
  standalone live-debug phases report `shutdown_failures` from their
  implicit teardown (a failed `database.close()` could still exit 0
  without the shutdown phase); the gate resolves `coderabbit` from
  PATH before the installer default, syncs the persistent 3.10 venv
  `--exact` (dropped dependencies no longer linger in it), and parses
  the review stream as NDJSON (the literal grep missed spaced JSON,
  an empty stream read as "0 findings", and a skipped review now
  fails); two scheduler tests traded wall-clock settles for
  event-proven park points — the 3.10 leg failed the torn-tail
  regression under distributed load because a 20ms sleep let the
  stop's abort legitimately cancel a task whose completion tail had
  not parked yet; the gate's 3.13 leg is concurrent-gate safe —
  coverage data lives under `COVERAGE_FILE` in the per-run scratch
  dir and the leg holds the checkout flock (two gates used to clobber
  the one repo-root `.coverage`, and `rm -f .coverage.*` could delete
  the other's in-flight worker data — a clobbered read measured 0.0%
  and failed the floor). A second fresh review over the grown range
  (19 findings: 12 fixed, 7 triaged) hardened the same surfaces: the
  3.13 suite leg measures its xdist workers through pytest-cov (plain
  parallel-mode coverage saw only the orchestrating master — 0.0%
  against the floor, CI included); the harness's estop-echo downgrade
  is phase-scoped (an ERROR-class disconnect nothing requested is a
  major again, not an observation); failed scan steps no longer print
  PASS; the cancel probe compares verb count to persisted rows by
  equality; teardown restores the loop handler only if it installed
  one; an interrupted simulator subprocess is killed and reaped; the
  trigger word matches at a token boundary; the live window
  unsubscribes before its shielded reap; a second cancellation cannot
  cancel the trigger-reap join; and the gate treats every
  non-`review_completed` terminal review status as a failure.
- PR #27 round 9 (the post-push PR comments, 2026-11-21): the cog
  reconcile rechecks the live enabled flag around each host — a
  disable racing the `add_cog` await was invisible to the disable's
  own reconcile pass (attach records the cog only after `add_cog`
  returns), leaving the plugin's commands invocable; the live-debug
  harness clears an ambient `LZ_MASTER_KEY` for the run (an operator
  key broke the workdir key-sidecar expectation and encrypted
  synthetic tokens under real key material); the gate creates the
  lock parent directory before the flock redirection, runs the
  concurrent review in its own session with the checkout-lock fd
  closed (a stalled review's surviving child used to hold the next
  gate's lock), signals the whole review process group on timeout,
  and survives the stall branch with `REVIEW_EXIT` initialized; the
  scheduler pressure probe waits for lanes blocked at the limiter
  instead of a depth poll that returned instantly; and the pytest
  configuration comment no longer describes the retired serial
  `test_rich_model` fallback.
- The round-9 gate's converged review: the terminal-trigger reap's
  NORMAL join is bounded too (the 5s budget covered only the
  cancelled-caller branch — a trigger cleanup that ignored its
  cancellation pinned shutdown's first step before
  `database.close()` ever ran); a completed review carrying
  `unreviewedFileCount` or a failed `outcome` fails the gate instead
  of reading "0 findings"; and the estop-echo downgrade is scoped to
  the account the harness named (`mark_disconnect_expected`) — a
  wrong account's ERROR-class disconnect during the accounts phase
  is a major again, not an observation.
  Triaged: the CLI live-log window's synchronous
  `print` can block the loop on a stalled consumer pipe (pre-existing,
  interactive `--live` feature — bounded off-loop output is a design
  change deferred to its own pass); the fail-closed toggle test's
  empty audit read is safe by construction (validation precedes the
  audit call, so the rejection path queues no row).

### Changed
- Implemented contracts moved from `docs/plans/` into the binding
  architecture document (rev 4.0): the two-level data model (new §4a),
  the better.py-self fork adoption contract (new §5a), and the FULL
  W0 workspace spec — the 18 locked decisions now live in §4's
  decision record (superseded preset semantics annotated), the W0
  spec file retired with it. The architecture doc's stale
  facts corrected in the same pass: the COG command face replaces the
  retired COMMANDS grammar in §5, presets REFERENCE profiles (never
  copy), the module map gains the landed API/UI interfaces and the
  cog host, migrations are v16. The absorbed plan files are RETIRED
  from `docs/plans/` — which now holds planned and in-progress
  contracts only (implemented structure in `docs/architecture/`,
  history in `docs/reference/completed.rst`).

### Removed
- The framework verbs no longer ride Discord accounts: the
  per-account command surface is exactly the attached plugins' COGs
  (help lists what each account actually runs). Framework control
  from chat — the admin/prefix verbs — is retired pending a
  replacement design; the CLI and API surfaces own framework
  management meanwhile.

### Added
- `scripts/live-debugging/` — the LIVE whole-suite debugging harness:
  boots the REAL stack (the `main.py` bootstrap path) over the offline
  simulator and drives every feature area in 14 supervised phases
  (accounts, credentials, plugin assignment, profiles, COG dispatch,
  tasks/scheduler, pacing, workspaces, presets, chains/signals,
  observability, simulation, shutdown) while a parallel anomaly window
  classifies log rows, tails the audit, and traps unhandled asyncio
  exceptions into a structured JSONL findings file (`--watch` tails it
  live; PASS lines go to a run summary). Never touches `state/` — it
  boots inside a disposable temp workdir with synthetic credentials.
  First full passes found: `main.py --sim` scenarios broken (the
  workload moved to `tests/fixtures/sim_plugins`, the runner still
  points at `plugins/`), terminal-triggered chains dead in production
  (TaskCompleted/TaskFailed carry no `action`, so the runtime's
  task_action match can never fire), and durable signal delivery
  unwired (the outbox is built with `deliver=None` and nothing wires
  the chain runtime in — signals pend forever).
- The plugin COG seam: plugin cogs get `ctx.services` — the
  per-(account, plugin) paced facade, bound by the cog host at attach
  time and lifted onto the command context by the client. Ping's
  command face (`<prefix>ping <channel_id> <text...>`) lands as the
  first real plugin COG.
- The two-level data model IMPLEMENTED (all eight phases, migrations
  v12–v16): account-owned plugin profiles — identity (account, plugin,
  name), profile-scoped cooldowns and task attribution, the
  plugin-facing lifecycle facade (zero scope parameters: isolation by
  construction), REST + CLI surfaces, the legacy fold (template
  bindings became instances, idempotent), and workspace presets that
  REFERENCE profiles (apply activates in place, never copies) with
  executions that checkpoint and resume without replaying (the
  contract: `docs/architecture/architecture.rst` §4a).
- FastAPI core API (`interfaces/api/`) and Flet UI shell
  (`interfaces/ui/`) over the one ControlAPI facade.
- Repository health stack: security workflow (gitleaks full-history,
  pip-audit against the exact lock, bandit), weekly health sweep
  (fresh-runner full gate, build sanity, action-pin validation,
  dependency-freshness probe → tracking issue), per-push build gate,
  release pipeline for `v*` tags, Dependabot (github-actions), native
  secret scanning + push protection, CodeQL, CODEOWNERS, SECURITY.md,
  and branch/tag rulesets.
- mypy ratchet gate with a checked-in baseline — now at **zero**:
  strict mode is a hard floor across all 108 source files.

### Changed
- Command convergence: plugins declare a real library `Cog` (COG on
  PluginBase); the COMMANDS/CommandSpec facade, manual tokenization,
  and the hub's registration path retired; all 15 framework verbs ride
  FrameworkVerbsCog.
- Workspace unification: one workspace concept (membership, pacing
  clocks, chains, durable signals) replaced sync groups + fleet.
- better.py-self fork fully adopted (memory-capped caches, per-account
  persistence, dynamic prefixes, authorization gate before parsing).

### Fixed
- Four latent crashes surfaced by the mypy-strict campaign: the
  `/api/plugins` route and the framework `pg`/`ratelimit`/`plugins`
  verbs called ControlAPI methods that never existed;
  `dashboard_ui_page`'s missing `_ui_account_context`; and the
  bootstrap `to_rich` seam passing bare `convert_message` (missing
  required `dm`) — TypeError on every call.

### Removed
- Dashboard (custom HTTP/WS/SPA), Mudae parser pack, sync groups +
  fleet, and the soulcopy naming (now `exporter`).
- The retirement sweep (2026-11-15): the RemoteControl mention bridge
  (+ the sim's control_mention scenario and the REMOTE_CONTROL gate),
  the hub command machinery (spec table, executor chain, PacingBackend,
  runtime_stats), plugin_base's hub-internal command grammar, the
  dashboard-era UI surface on ControlAPI, the never-constructed intake
  mixin, and the dead `serve_dashboard.sh` launcher — everything
  preserved verbatim under `dump/` with a full inventory.
### Fixed
- The offline simulator entrypoint crashed on every invocation (stale
  `args.dashboard` read predating the dashboard removal).

### Security
- Credentials encrypted at rest (Fernet); workflow tokens read-only;
  every CI action pinned via `actions.lock`; security policy with
  private vulnerability reporting.
