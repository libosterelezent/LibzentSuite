# LibzentSuite — Roadmap

The active queue and the historical record of what shipped. Design
decisions live alongside in `docs/design/`; binding contracts in
`docs/architecture/architecture.rst` + `architecture/integration.md`;
deep studies under `docs/plans/`. Completed items keep their summaries
in `docs/reference/completed.rst` and their full detail in the local
`knowledgebase/` (AGENTS.md rule 8).

---

## Core Design Goal

    One Core API (ControlAPI)
          |
      +---+---+
      |       |
      CLI     FastAPI + Flet (the interface pivot)

Both interfaces manipulate the same: accounts + plugin assignments,
profiles (plugin-owned) + workspace presets (coordination), tasks and
scheduling, rate-limit policies + the safety floor, credentials
(encrypted at rest), logs and audit, simulation, workspace
orchestration. Plugins stay independent of the interface layer.

## Current State (2026-11-28)

**1,715 tests green, CI green, pyright ZERO** (equality ratchet at
`.github/pyright-baseline`). The project is platform-independent: one
suite, no platform-only modules, green on Linux and native Windows.
CI runs it on Windows (the owner's platform) and Linux on 3.13 — both
legs required by the master ruleset; the local
(`scripts/preflight.sh`, bash) proves the fast checks on any machine.
pytest + xdist owns the runner (`-n auto --dist loadscope`); mypy
retired with both its trees at ZERO, its pyproject section removed.
The two-level data model is live (profiles + presets + executions,
migrations v12–v16). The FastAPI core API and the Flet UI shell are
landed with honest dependency extras (`[api]`, `[ui]`, `[all]`)
— the wiring is the remaining connective work.

## Active Queue

*In priority order. The engine, the data model, every quality gate,
and the plugin surface are done — what remains is the core
infrastructure that observes it, the plugin packs the runner feeds,
then the interfaces, then the first release.*

### 1 — Overseer + Task Runner (core infrastructure)

`docs/plans/overseer-future-planned-lifecycle-upgrade.md`. The
Overseer half has LANDED (phases 1-4, 2026-12-02): the component
registry, health evaluation, incidents + telemetry persistence
(migration v18), security monitoring, correlation ids, and the
bootstrap/ControlAPI wiring — see `docs/operations/overseer.rst`.
The Task Runner's core has landed (2026-12-04, phases B-E of
docs/plans/task-runner-design-contract.md, plus the phase-F
foundation — the migration-v19 `task_executions` trail and the
lifecycle events): the definition, execution, and step-type
contracts, the registry, and the central runner — the one dispatch
authority, 160 deterministic tests. What remains is the wiring
wave: the runner joins the bootstrap, persists executions to the
trail, and registers with the Overseer (its eighth component) —
then it replaces the scheduler's task dispatch. The scheduler
stays until the runner proves itself. THE HANDOVER HAS LANDED
(2026-12-05, addendum stage 6): the canary passed live first, the
runner took the wire's dispatch, and the scheduler became the
admission facade — see the [Unreleased] changelog and
`docs/architecture/dataflow.rst`.

### 2 — Game-agnostic plugin packs (the plugin surface's consumers)

The surface is shipped (reads, lifecycle, `expect`, social reads, the
parser rule system); the packs wait on the Task Runner's
execution runtime (item 1) — a pack drives flows (send → expect →
parse → act) and the Runner owns scheduled task execution. First
pack: Mudae-style claim/roll/cooldown, per the parser design
contract's worked example.

### 3 — The Flet UI (the real interface)

The spec is the owner's contract: `docs/plans/flet_ui_design_contract.md`
(strict ownership rules, FastAPI boundary, native-Flet-first component
architecture, page registration). The pages it calls for: Overview,
Accounts, Workspaces, Plugins, **Account plugin profiles**, **Workspace
presets**, Tasks, Logs/Audit. Today's `interfaces/ui/` is a four-page
shell (status/accounts/workspaces/logs) — this replaces it with the
contract's coherent operational control surface.

### 4 — FastAPI wiring (serve the API)

`build_app` exists and is tested; nothing boots it. `libzentsuite/__main__.py` gains a
serve mode (uvicorn, the `[api]` extra now in the lock), the token
seam surfaces via env/config, and the health/status routes get their
first live consumer (the Flet shell's ApiClient already points at the
right URL shape).

### 5 — WS event bridge (live events)

`/api/ws` is a 2s status-poll placeholder. The typed EventBus exists —
bridge it: subscribe per-connection, forward account/plugin/task events
as JSON frames, backpressure-bounded. The Flet pages want live
updates, not polling.

### 6 — Release enablement (when you say go)

Lift the `v*` tag ruleset hold, cut `v0.1.0` through the pre-built
pipeline (build from the exact tag, CHANGELOG notes, artifacts). The
structure is tested and waiting.

[ ] Framework control from accounts — the replacement method for the
    retired chat verbs (admin/prefix/help management) — owner design
    pending (removed 2026-11-17; the CLI/API own it meanwhile).
[ ] Metric rollup wiring — the opt-in global view over
    AccountPluginData (store + local view shipped; aggregation missing).

---

## Removed / Superseded Systems

| System | Removed | Superseded by |
|---|---|---|
| ProfileManager (permission bundles) | 2026-10-22 | Direct `account_plugins` assignment |
| Mudae parser pack | 2026-11-13 | Generic parser registry (ships empty) |
| Dashboard (custom HTTP/WS/SPA) | 2026-11-13 | FastAPI + Flet |
| Sync groups + fleet | 2026-11-14 | Workspace unification (`core/workspace/`) |
| COMMANDS/CommandSpec/ArgSpec facade | 2026-11-15 | Cog declarations (the convergence) |
| RemoteControl mention bridge + hub machinery | 2026-11-15 | The retirement wing (`dump/`) |
| SelfCommandHub (the lean command seam holder) | 2026-11-28 | Direct wiring (access injection; library cogs own commands) |
| Legacy template profiles | 2026-11-16 | Account-owned instances (the v15 fold) |
