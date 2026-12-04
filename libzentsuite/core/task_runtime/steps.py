"""Workspace task steps — referencing registered definitions (§10).

Phase E of the Task Runner design: the workspace TYPE layer. A step
is a workflow's declaration of ONE registered task over a set of
target accounts; the Workspace Orchestrator (a later phase) owns the
graph, the scheduling, and the runner handoff. This module shapes
the data those layers exchange — nothing here executes anything.

Contract (docs/plans/task-runner-design-contract.md, section 10):

* a step REFERENCES a definition through a TaskReference — never a
  callable; the workspace invokes nothing itself (section 10.1);
* a step targeting N accounts expands to N StepExpansions, each with
  its own execution, lifecycle, and result — a multi-account step is
  never one execution with a shared account context (section 10.6);
* failure is conservative and explicit (section 10.7): FAIL_FAST is
  the default, and a failed target never becomes successful because
  another target completed successfully;
* template substitution — the ``steps.<step_id>.output`` references
  inside an input template — is the orchestrator's job: expand_step
  receives already-resolved inputs and only fans them out.

Deliberately absent: the dependency graph and full cycle detection
(orchestrator-level; a step rejects only the self-cycle it can see),
execution, cancellation, and recovery (the runner and the
orchestrator own those), and section 10.7's compensate /
manual-intervention policies, which need orchestrator semantics
before they can mean anything.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from .definitions import TaskReference, require_id

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "StepExpansion",
    "StepFailurePolicy",
    "StepOutcome",
    "StepOverall",
    "StepSummary",
    "WorkspaceTaskStep",
    "aggregate_step_outcomes",
    "expand_step",
]


class StepFailurePolicy(StrEnum):
    """How a step's failure propagates through the workflow (section 10.7).

    The default is conservative and explicit: continuing past a
    failure is a decision the workflow author makes on purpose, not
    a behavior the step guesses.
    """

    #: stop scheduling dependent steps when a required step fails
    FAIL_FAST = "fail_fast"

    #: allow unrelated branches to proceed
    CONTINUE_INDEPENDENT = "continue_independent"

    #: allow other accounts to finish even if one fails
    CONTINUE_ALL_TARGETS = "continue_all_targets"


class StepOverall(StrEnum):
    """A step's aggregate verdict across its targets (section 10.7).

    PARTIAL is an honest mixed report: some targets produced results
    and the failure policy lets the workflow continue. A step where
    nothing succeeded is FAILED under every policy — "partial" would
    understate it.
    """

    #: every target's terminal state is the success state
    SUCCEEDED = "succeeded"

    #: some targets failed; the failure policy allows continuation
    PARTIAL = "partial"

    #: no target succeeded, or fail-fast escalated a mixed outcome
    FAILED = "failed"


#: the terminal state name that counts as a success when aggregating
#: (section 11.1's "Succeeded"). The runner owns the state itself; the
#: workspace compares NAMES — canonicalized to the section-14 event
#: style — so an enum's name, its value, and the event style all
#: match. Any other terminal state counts as not-succeeded, the
#: conservative direction.
_SUCCESS_STATE = "succeeded"


def _to_id_tuple(value: Iterable[str], what: str) -> tuple[str, ...]:
    """Normalize an iterable of ids into a validated, duplicate-free tuple.

    A plain string is an iterable of characters — one id passed
    unboxed — so it is rejected explicitly instead of silently
    fanning out into single-character ids. Duplicates are an
    authoring bug: a target listed twice would execute twice; a
    dependency listed twice waits on the same step twice.
    """
    if isinstance(value, (str, bytes)):
        raise TypeError(f"{what} must be an iterable of ids, not a plain string: {value!r}")
    ids = tuple(require_id(item, what) for item in value)
    duplicates = sorted({item for item in ids if ids.count(item) > 1})
    if duplicates:
        raise ValueError(f"{what} contains duplicate ids: {duplicates}")
    return ids


def _require_task(value: object) -> TaskReference:
    """Steps and expansions carry references — never callables (section 10.1)."""
    if not isinstance(value, TaskReference):
        raise TypeError(f"task must be a TaskReference, got {type(value).__name__}")
    return value


def _freeze_mapping(value: object, what: str) -> Mapping[str, Any]:
    """Validate a mapping field and snapshot it read-only and shallow.

    Section 10.5 bans shared MUTABLE mappings between steps; a
    read-only view of a shallow copy is the guarantee this module
    makes — nested values stay shared by reference, since plugin
    payloads are not deep-copied here.
    """
    if not isinstance(value, Mapping):
        raise TypeError(f"{what} must be a Mapping, got {type(value).__name__}")
    return MappingProxyType(dict(value))


@dataclass(frozen=True, slots=True)
class WorkspaceTaskStep:
    """One workflow step: a registered task over target accounts (section 10.2).

    The workflow's DECLARATION, never its execution state (section
    10.3): the step is frozen and the input template is stored as a
    read-only snapshot, so a reusable definition cannot drift while
    executions reference it. It separates the reusable plugin task
    (``task``) from the workspace's chosen targets and the
    workflow-specific input.
    """

    id: str

    #: the definition to execute — a reference, never the callable
    task: TaskReference

    #: the account ids to run against; one expansion each (section 10.6)
    targets: tuple[str, ...]

    #: the workflow-specific input, with ``steps.<step_id>.output``
    #: placeholder references the orchestrator resolves before dispatch
    input_template: Mapping[str, Any] = field(default_factory=dict)

    #: what failing this step does to the workflow (section 10.7)
    failure_policy: StepFailurePolicy = StepFailurePolicy.FAIL_FAST

    #: the step ids this step waits for — the orchestrator owns the
    #: graph; a step rejects only the self-cycle it can see
    depends_on: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", require_id(self.id, "step id"))
        _require_task(self.task)
        object.__setattr__(
            self, "input_template", _freeze_mapping(self.input_template, "input_template")
        )
        if not isinstance(self.failure_policy, StepFailurePolicy):
            raise TypeError(
                "failure_policy must be a StepFailurePolicy,"
                f" got {type(self.failure_policy).__name__}"
            )
        targets = _to_id_tuple(self.targets, "target account")
        if not targets:
            raise ValueError("targets must name at least one account to run the step against")
        object.__setattr__(self, "targets", targets)
        depends_on = _to_id_tuple(self.depends_on, "dependency")
        if self.id in depends_on:
            raise ValueError(f"step {self.id!r} cannot depend on itself (a dependency cycle)")
        object.__setattr__(self, "depends_on", depends_on)


@dataclass(frozen=True, slots=True)
class StepExpansion:
    """One per-account execution of a workflow step (section 10.6).

    A step targeting three accounts expands to three of these — each
    with its own account, its own resolved input (snapshotted at
    expansion time), and, once the runner takes it, its own
    execution, lifecycle, and result. The account context itself is
    validated when the runner (phase D) accepts the execution, not
    here.
    """

    step_id: str

    #: the definition this execution runs — a reference, never the callable
    task: TaskReference

    #: the account this execution runs against
    account_id: str

    #: the resolved input for THIS execution — the orchestrator has
    #: already substituted every placeholder reference
    input: Mapping[str, Any]

    def __post_init__(self) -> None:
        object.__setattr__(self, "step_id", require_id(self.step_id, "step id"))
        _require_task(self.task)
        object.__setattr__(self, "account_id", require_id(self.account_id, "target account"))
        object.__setattr__(self, "input", _freeze_mapping(self.input, "input"))


def expand_step(
    step: WorkspaceTaskStep,
    resolved_inputs: Mapping[str, Mapping[str, Any]],
) -> tuple[StepExpansion, ...]:
    """Fan a step out to one expansion per target account (section 10.6).

    The orchestrator has already substituted the step's template —
    including every ``steps.<step_id>.output`` reference — into one
    resolved input per account. This function verifies the fan-out
    contract — every target has its resolved input, and there are no
    inputs for accounts the step does not target — and produces one
    StepExpansion per target, in the step's target order.
    """
    if not isinstance(step, WorkspaceTaskStep):
        raise TypeError(f"step must be a WorkspaceTaskStep, got {type(step).__name__}")
    if not isinstance(resolved_inputs, Mapping):
        raise TypeError(
            "resolved_inputs must be a Mapping keyed by account id,"
            f" got {type(resolved_inputs).__name__}"
        )
    missing = [target for target in step.targets if target not in resolved_inputs]
    if missing:
        raise ValueError(f"step {step.id!r} is missing resolved inputs for targets {missing}")
    extras = sorted(set(resolved_inputs) - set(step.targets))
    if extras:
        raise ValueError(
            f"step {step.id!r} has resolved inputs for accounts it does not target: {extras}"
        )
    return tuple(
        StepExpansion(
            step_id=step.id,
            task=step.task,
            account_id=target,
            input=resolved_inputs[target],
        )
        for target in step.targets
    )


@dataclass(frozen=True, slots=True)
class StepOutcome:
    """One target's terminal result for its step.

    The runner (phase C/D) owns the execution and its states; the
    workspace records the terminal state NAME, canonicalized to the
    section-14 event style, plus the result payload and a failure
    message. The message is a string, not an exception object:
    workflow records persist (section 13.2) and travel through
    events (section 14), which must not carry large payloads.
    """

    step_id: str
    account_id: str

    #: the terminal execution state's canonical name — "succeeded",
    #: "failed", "timed_out", "cancelled", ... (section 11.1)
    state: str

    #: the callable's return value; None unless the state is the success state
    result: Any = None

    #: the failure message for the targets that did not succeed
    error: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "step_id", require_id(self.step_id, "step id"))
        object.__setattr__(self, "account_id", require_id(self.account_id, "target account"))
        state = str(self.state).strip().lower()
        if not state:
            raise ValueError(f"state must be a non-empty terminal state name, got {self.state!r}")
        object.__setattr__(self, "state", state)


@dataclass(frozen=True, slots=True)
class StepSummary:
    """The aggregate verdict of one step across its targets (section 10.7).

    ``succeeded`` counts the targets whose terminal state is the
    success state; ``failed`` counts every target that did not
    succeed — a timeout, a cancellation, or an interruption is not a
    success (section 11.1). The counts and ``overall`` are validated
    against each other: a summary never lies about which verdict its
    own numbers support.
    """

    step_id: str
    total: int
    succeeded: int
    failed: int
    overall: StepOverall

    def __post_init__(self) -> None:
        object.__setattr__(self, "step_id", require_id(self.step_id, "step id"))
        if not isinstance(self.overall, StepOverall):
            raise TypeError(f"overall must be a StepOverall, got {type(self.overall).__name__}")
        if self.total < 1 or self.succeeded < 0 or self.failed < 0:
            raise ValueError(
                f"counts must be non-negative with total >= 1, got total={self.total!r},"
                f" succeeded={self.succeeded!r}, failed={self.failed!r}"
            )
        if self.succeeded + self.failed != self.total:
            raise ValueError(
                f"succeeded ({self.succeeded}) + failed ({self.failed}) != total ({self.total})"
            )
        if not self._verdict_is_supported():
            raise ValueError(
                f"overall {self.overall.value!r} disagrees with the counts:"
                f" total={self.total}, succeeded={self.succeeded}, failed={self.failed}"
            )

    def _verdict_is_supported(self) -> bool:
        """True when ``overall`` is a verdict the counts support.

        SUCCEEDED needs zero failures; PARTIAL needs a genuine mix;
        FAILED needs at least one failure — either nothing succeeded
        or a mixed outcome was escalated by fail-fast.
        """
        if self.overall is StepOverall.SUCCEEDED:
            return self.failed == 0
        if self.overall is StepOverall.PARTIAL:
            return self.succeeded > 0 and self.failed > 0
        return self.failed > 0


def aggregate_step_outcomes(
    step_id: str,
    targets: Iterable[str],
    outcomes: tuple[StepOutcome, ...],
    failure_policy: StepFailurePolicy = StepFailurePolicy.FAIL_FAST,
) -> StepSummary:
    """Fold one step's per-target outcomes into its aggregate verdict.

    The section 10.7 rule: a failed task must not silently become
    successful because another account completed successfully —
    ``overall`` is SUCCEEDED only when EVERY declared target's
    terminal state is the success state. A mixed outcome is FAILED
    under FAIL_FAST (dependent steps stop) and PARTIAL under the
    continuation policies (the orchestrator proceeds). An outcome set
    where nothing succeeded is FAILED under every policy: "partial"
    would understate a step with no results at all.

    The declared ``targets`` are the truth the outcomes must cover
    exactly — a target with no outcome, an outcome for an undeclared
    account, or two outcomes for one target all raise, and the
    aggregate counts targets, not records, so a duplicate can never
    inflate the verdict (review round 2, 2026-12-04).
    """
    step_id = require_id(step_id, "step id")
    if not isinstance(failure_policy, StepFailurePolicy):
        raise TypeError(
            f"failure_policy must be a StepFailurePolicy, got {type(failure_policy).__name__}"
        )
    target_tuple = _to_id_tuple(targets, "targets")
    if not target_tuple:
        raise ValueError(f"cannot aggregate step {step_id!r} with no declared targets")
    if not outcomes:
        raise ValueError(f"cannot aggregate an empty outcome set for step {step_id!r}")
    by_target: dict[str, StepOutcome] = {}
    for outcome in outcomes:
        if not isinstance(outcome, StepOutcome):
            raise TypeError(
                f"outcomes must contain StepOutcome values, got {type(outcome).__name__}"
            )
        if outcome.step_id != step_id:
            raise ValueError(
                f"outcome {outcome.account_id!r} belongs to step {outcome.step_id!r},"
                f" not step {step_id!r}"
            )
        if outcome.account_id not in target_tuple:
            raise ValueError(
                f"outcome account {outcome.account_id!r} is not a declared"
                f" target of step {step_id!r}"
            )
        if outcome.account_id in by_target:
            raise ValueError(
                f"duplicate outcome for target {outcome.account_id!r} of step {step_id!r}"
            )
        by_target[outcome.account_id] = outcome
    missing = [target for target in target_tuple if target not in by_target]
    if missing:
        raise ValueError(f"step {step_id!r} has no outcome for declared target(s) {missing!r}")
    total = len(target_tuple)
    succeeded = sum(1 for o in by_target.values() if o.state == _SUCCESS_STATE)
    failed = total - succeeded
    if failed == 0:
        overall = StepOverall.SUCCEEDED
    elif succeeded == 0 or failure_policy is StepFailurePolicy.FAIL_FAST:
        overall = StepOverall.FAILED
    else:
        overall = StepOverall.PARTIAL
    return StepSummary(
        step_id=step_id,
        total=total,
        succeeded=succeeded,
        failed=failed,
        overall=overall,
    )
