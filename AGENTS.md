# AGENTS.md — LibzentSuite

Binding instructions for AI coding agents in this repository. LibzentSuite is a game-agnostic, multi-account Discord flow-orchestration framework: a framework core, plugins and parser packs, and three interfaces (CLI, FastAPI core API, Flet UI) that share one `ControlAPI` facade.

These rules don't replace the source code, the tests, or the architecture contracts (`docs/architecture/architecture.rst`, `docs/architecture/integration.rst`). Where they disagree with the code, follow §1.6.

Keep the rules high-level. When a detail is needed, read the file that owns it (`pyproject.toml`, the CI workflows, `docs/`) instead of copying it here.

## 1. Working principles

1. **Understand before changing.** Read the implementation, callers, tests, and contracts. Trace behavior across layers. Don't trust stale comments or old plans.
2. **Make the smallest change that fixes the root cause**, with the tests and docs that prove it. No unrelated refactors inside a fix.
3. **Keep `core.api.ControlAPI` as the single facade.** The CLI, API, and UI all call it. Extend it when a feature needs a shared operation; never add a second business-logic path.
4. **Framework → plugins.** The framework provides orchestration, multi-account isolation, and pacing. Plugins drive it live. Plugin cogs receive their account's library client directly through the injected toolbox (owner-locked 2026-11-17). The paced `PluginServices` pipeline remains the rule for coordinated outbound actions. The framework makes no self-initiated Discord API calls.
5. **Never bypass safety.** Don't skip validation, authorization, persistence, scheduling, rate limiting, audit logging, version checks, or server limits to simplify a feature. Pacing is strictest-wins, the safety floor only rises, and server 429s always earn paced retries. Accounts stay isolated unless a workspace couples them on purpose.
6. **Verify, don't assume.** Separate facts, intended behavior, and hypotheses. If requirements conflict in a way that changes product behavior, raise it rather than deciding silently.
7. **Stay within the task.** Change the related source, tests, contracts, and docs. Never rewrite or revert changes you didn't make.
8. **Keep docs in sync** (§5). When a roadmap item completes, move it to the historical record.

## 2. Code quality

- Write for the next reader. Prefer clear control flow, early validation, and small focused functions and modules.
- Name domain concepts. Avoid magic values, cryptic abbreviations, and clever side effects.
- Comments explain *why* (constraints, invariants), never *what*. Remove comments your change made false.
- Leave no dead code, commented-out code, unused imports, or vague TODOs.
- Abstract only for a real shared concept, not for look-alike code.
- Keep dependencies minimal. Prefer the standard library and what the project already uses.

## 3. One source of truth

- Search for an existing owner before adding a helper, model, validator, or component.
- Business rules live in the domain or service layer. Every surface calls them; none re-implements them.
- The backend is authoritative. Frontend validation is for feedback only.
- Keep one canonical copy of each piece of persisted state and each data contract. Link to contracts; don't copy them into other docs.
- Don't merge flows that only look alike.

## 4. Types and data

- The baseline is **Python 3.13**. Annotate new and changed code fully.
- Prefer precise types to `Any`. Contain `Any` at dynamic boundaries and validate before data enters the domain.
- Treat external input (JSON, HTTP payloads, env values, plugin manifests) as untrusted until validated. A `cast` is not validation.
- Model absence as `T | None`. Use dataclasses, enums, or `TypedDict` for stable shapes. Keep plain dicts at serialization boundaries.
- Keep exception handling narrow. Never swallow `asyncio.CancelledError`. Don't block the event loop.

## 5. Documentation and knowledgebase

- **Agent rules and binding contracts** live only in `AGENTS.md` and `docs/architecture/`. Don't put coding rules, agent instructions, or lint policy in `docs/` or `knowledgebase/`.
- **`docs/`** is the user-facing guide: installation, running the suite from the CLI and the UI, environment variables, commands, and plugin-author references. Keep it current with every feature or command change. It describes the code; when they disagree, the code wins.

- **Platform note:** the project is platform-independent — no platform-only modules, and one suite that runs green on Linux and native Windows. CI runs it on Windows (the owner's platform) on 3.13; the suite stays green on Linux; keep both statements true.
- **`knowledgebase/`** is local-only and append-only. Don't rewrite existing entries. Correct an earlier statement with a dated addendum. Record facts and decisions, never new rules.
- **`dump/`** holds retired code. Leave it alone.
- Public classes, functions, and subsystems get a docstring covering their contract. Add an append-only knowledgebase reference for them.
- Never commit secrets, tokens, personal data, or live credentials to docs, fixtures, logs, or examples. Use synthetic values.

## 6. Interfaces and UI

- Layout, navigation, and interaction can change without changing backend behavior. The current Flet UI design contract is `docs/plans/flet_ui_design_contract.md`.
- Every component needs defined states (loading, disabled, success, error), validation, keyboard and focus behavior, responsive behavior, and accessible names.
- Use theme tokens, not hard-coded colors, sizes, or fonts.
- Plugins never get direct access to UI or backend internals.
- Import `flet` lazily so the core and tests run without the GUI installed.

## 7. Testing

- Every behavior change gets tests of its observable contract and of the regression that motivated it.
- Tests are deterministic and offline: injected clocks, seeded randomness, in-memory or simulated Discord, no real network, no live accounts, no wall-clock sleeps.
- **Never touch the real `state/` directory** from tests or scripts. It holds the live databases and the credentials key. Tests use disposable storage and clean up only what their own run created.
- Cover failure paths, cancellation, duplicate calls, and races. For stateful operations, assert both the result and what was persisted.
- Run narrow tests first, then the adjacent suites, then the full
  suite. The one gated interpreter is Python 3.13 — CI runs it and
  the local gate REQUIRES it. The root `.python-version` pin is uv's
  DEFAULT selection (UV_PYTHON or `uv run --python` override it),
  not enforcement — run the gate on 3.13 explicitly. 3.10 retired
  2026-11-28: past its upstream EOL, its lock branch accumulating
  advisories no fixed release could reach. Keep every change
  3.13-clean for dependencies, typing, and stdlib APIs.
- Never weaken a test to get green. Fix the cause, or document a pre-existing failure with evidence.
- Coverage measures production code only. The coverage floor only rises.
- Report exactly what you ran and what you didn't. Never claim a check passed unless it did.

## 8. Lint, types, and dependencies

- **Ruff** owns linting, formatting, and import order. Don't add a competing formatter.
- **pyright** is the static type checker (adopted 2026-11-19) and is a ratchet gate with `.github/pyright-baseline`. CI fails when the error count grows, and also when it shrinks without the baseline file being lowered in the same PR. Never raise the baseline. Use narrow, reasoned suppressions only.
- The canonical configuration is `pyproject.toml`. Read it rather than copying settings.
- Dependencies are declared in `pyproject.toml`. `uv.lock` pins them, and `requirements.txt` is generated from the lock. Regenerate it; never hand-edit it. Dev-only tools and test-only dependencies stay out of runtime dependencies.
- The live Discord client (`better.py-self`) is imported lazily, only at the `libzentsuite/adapters/discord/` boundary.
- Pin every CI action and record it in `.github/workflows/actions.lock`. Workflow tokens stay read-only.
- Verify third-party API behavior against current docs and the installed version, not memory.

## 9. Change checklist

- [ ] Read the relevant code and tests.
- [ ] Respected module ownership and contracts, or updated the contract on purpose.
- [ ] Reused the existing owner of any shared logic.
- [ ] Added types, docstrings, and regression tests, including failure paths.
- [ ] Synced `README.md`, `docs/`, `docs/roadmap.md`, and `CHANGELOG.md` `[Unreleased]` where affected.
- [ ] **Updated every CI workflow path reference** (`ruff`, `pyright`, `--cov=` targets in `.github/workflows/tests.yml`) when files move, rename, or delete — a structural change without its workflow update ships a red CI (E902: file not found).
- [ ] Ran Ruff, pyright, and the relevant tests. Recorded anything not run.
- [ ] Reviewed the full diff for unrelated changes, stale comments, API breakage, secrets, and dead code.

## 10. Commits and pushing

- Every wave of work runs on a **freshly created branch from `master`**, cut BEFORE the work begins: propose the branch name (the wave's title) and confirm it with the owner, then create the branch and its remote counterpart. Confirm with `git branch --show-current` before the first edit. Never commit to `master`, `main`, or `dev`.
- Stop any running service that hosts the changed code before committing, so the committed state is the tested state.
- Run `scripts/preflight.sh` before every commit (ruff + pyright, seconds), and run the **narrow tests** for every file you touched (the affected test files, not the full suite). The CI runner validates the full suite — it is the backstop, not the substitute for narrow verification.
- Review `git diff` and `git status` before each commit. Never commit a file you can't describe.
- One logical change per commit, in dependency order: foundation → feature → tests → docs.
- Commit messages: `type(scope): what changed — and why it matters to users`. Name the trigger (bug report, audit finding, CI failure) when relevant.
- Never bypass hooks with `--no-verify`. If a hook rewrites files, re-stage and commit again.
- **Never** run `git push` of work, `git reset`, `git clean`, or switch branches without explicit authorization in the same request — the wave-start branch creation above is the one sanctioned push.
- **Never** create releases or `v*` tags. The tag ruleset is locked deliberately.
- Push only with the owner's explicit approval, and only when at least five commits are pending.
- The five-commit bar is a floor, never lowered: bug fixes, CI repairs, and review triage accumulate to it like any other work. When CI fails, fix the root cause carefully, wait for the full green local run, and push the wave — panic pushes that land commits one at a time are not acceptable.
- A single commit that completes the whole wave is not blocked by the five-commit bar: at most flag it to the owner — the push still needs their word in the current request.
- Push authorization is per-request: the word must appear in the CURRENT
  message. Plans, summaries, roadmap items, and earlier approvals never
  carry over — "next: push" in any document is a plan, not permission.
- Every PR carries its **tags** (from the repo's label set) and its
  **body format** (`.github/PULL_REQUEST_TEMPLATE.md`): Summary,
  Testing, Pre-PR review, General Info. The body IS the certification
  narrative — the Testing section states what was verified, and what
  was NOT re-verified, honestly.
- Before any approved push: run the CodeRabbit review over the pending
  range (see the `coderabbit-code-review` skill). CI green on the runner
  is the merge prerequisite. One review round per wave — no infinite
  loops.
- Leave the working tree clean. Say what you deliberately left uncommitted, and why.

## 11. Naming

- Classes are nouns that name a domain concept (`PascalCase`). Functions are verbs (`snake_case`). Booleans read as questions (`is_ready`, `can_retry`).
- Use the project's existing vocabulary: workspace, chain, signal, preset, profile, pacing. Don't invent synonyms.
- Names should be expressive and memorable where that aids understanding, but never misleading or cryptic.

## 12. Skills

- Local skills live in `.agents/` (gitignored). When a skill is available, use it. Otherwise fall back to the built-in tools.
- **fast-edit:** load it before any file edit or write, and use its commands instead of the built-in edit tools.
