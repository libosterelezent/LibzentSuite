"""Property tests for the workspace transition tables.

Pinned (transitions.py — "the single place a legal transition is
defined"): the validators mirror their tables EXACTLY — a pair passes
iff it is in the table (widened only by the documented flag gates),
and terminal states have no outgoing edges.

Deterministic on CI via the derandomized "ci" profile (conftest.py).
"""

from __future__ import annotations

from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from libzentsuite.core.workspace.models import (
    ChainRunStatus,
    MemberEligibility,
    StepStatus,
    TaskStatus,
)
from libzentsuite.core.workspace.transitions import (
    CHAIN_RUN_TRANSITIONS,
    MEMBER_TRANSITIONS,
    STEP_TRANSITIONS,
    TASK_TRANSITIONS,
    InvalidTransition,
    validate_chain_run_transition,
    validate_member_transition,
    validate_step_transition,
    validate_task_transition,
)


def _states(enum: Any) -> list[str]:
    return list(getattr(enum, "ALL") if hasattr(enum, "ALL") else enum)


def _table(enum: Any) -> dict[str, frozenset[str]]:
    # normalize enum-keyed tables to plain string views
    return {
        str(key): value for key, value in _RAW_TABLES[str(enum.__name__)].items()
    }


#: name -> the raw table keyed by enum values
_RAW_TABLES: dict[str, Any] = {
    "MemberEligibility": MEMBER_TRANSITIONS,
    "TaskStatus": TASK_TRANSITIONS,
    "StepStatus": STEP_TRANSITIONS,
    "ChainRunStatus": CHAIN_RUN_TRANSITIONS,
}

_ENUMS = (MemberEligibility, TaskStatus, StepStatus, ChainRunStatus)


def _mirror(
    entity: str,
    current: str,
    new: str,
    *,
    leaving: bool = False,
    retry: bool = False,
    reason: str = "",
) -> bool:
    """The expected verdict, derived from the table + documented gates."""
    enum = {
        "member": MemberEligibility,
        "task": TaskStatus,
        "step": StepStatus,
        "chain_run": ChainRunStatus,
    }[entity]
    states = _states(enum)
    if current not in states or new not in states:
        return False
    table = _table(enum)
    legal = new in table.get(current, frozenset())
    if entity == "member":
        # RETIRED is pinned to the LEAVE flow (the leaving flag)
        legal = legal and not (new == MemberEligibility.RETIRED and not leaving)
    if entity == "task":
        # any move OUT of FAILED needs the explicit retry allowance
        legal = legal and not (current == TaskStatus.FAILED and not retry)
    if entity == "step":
        # a skip must carry a visible reason; FAILED needs the allowance
        legal = legal and not (new == StepStatus.SKIPPED and not reason.strip())
        legal = legal and not (current == StepStatus.FAILED and not retry)
    return legal


_entity = st.sampled_from(["member", "task", "step", "chain_run"])
_arbitrary = st.text(min_size=1, max_size=10)
_state = st.sampled_from(
    [str(state) for enum in _ENUMS for state in _states(enum)]
    + ["nonsense_state", "RETIRED", "FAILED", "SKIPPED"]
)


class TestValidatorMirrorsTheTable:
    """validate_* passes exactly when the table (with gates) says legal."""

    @given(entity=_entity, current=_state, new=_state, flag=st.booleans())
    @settings(max_examples=200)
    def test_the_validator_mirrors_the_table(
        self, entity: str, current: str, new: str, flag: bool
    ) -> None:
        validators = {
            "member": validate_member_transition,
            "task": validate_task_transition,
            "step": validate_step_transition,
            "chain_run": validate_chain_run_transition,
        }
        kwargs: dict[str, Any] = {}
        if entity == "member":
            kwargs["leaving"] = flag
        elif entity in ("task", "step"):
            kwargs["retry_allowed"] = flag
        if entity == "step":
            kwargs["reason"] = "reason" if flag else ""
        expected = _mirror(
            entity,
            current,
            new,
            leaving=flag,
            retry=flag,
            reason=("reason" if flag and entity == "step" else ""),
        )
        try:
            validators[entity](current, new, **kwargs)
        except InvalidTransition:
            assert not expected, f"{entity} {current}->{new} rejected but table says legal"
        else:
            assert expected, f"{entity} {current}->{new} accepted but table says illegal"

    @given(
        current=_arbitrary,
        new=_arbitrary,
        leaving=st.booleans(),
        retry=st.booleans(),
    )
    @settings(max_examples=100)
    def test_unknown_states_are_always_rejected(
        self, current: str, new: str, leaving: bool, retry: bool
    ) -> None:
        # unknown states never collide with the enums' vocabulary
        import hypothesis

        known = {str(state) for enum in _ENUMS for state in _states(enum)}
        hypothesis.assume(current not in known or new not in known)
        with_labels = [
            (validate_member_transition, dict(leaving=leaving)),
            (validate_task_transition, dict(retry_allowed=retry)),
            (validate_step_transition, dict(retry_allowed=retry, reason="why")),
            (validate_chain_run_transition, {}),
        ]
        for validator, kwargs in with_labels:
            try:
                validator(current, new, **kwargs)
            except InvalidTransition:
                continue
            raise AssertionError(
                f"unknown-state pair {current!r}->{new!r} accepted by {validator.__name__}"
            )


class TestTerminality:
    """Terminal states have no outgoing edges — nothing leaves them."""

    @given(entity=_entity, target=_state)
    @settings(max_examples=100)
    def test_no_transition_out_of_a_terminal_state(self, entity: str, target: str) -> None:
        enum = {
            "member": MemberEligibility,
            "task": TaskStatus,
            "step": StepStatus,
            "chain_run": ChainRunStatus,
        }[entity]
        table = _table(enum)
        terminals = {state for state, targets in table.items() if not targets}
        validators = {
            "member": lambda c, n: validate_member_transition(c, n, leaving=True),
            "task": lambda c, n: validate_task_transition(c, n, retry_allowed=True),
            "step": lambda c, n: validate_step_transition(c, n, retry_allowed=True, reason="r"),
            "chain_run": validate_chain_run_transition,
        }
        for terminal in sorted(terminals):
            try:
                validators[entity](terminal, target)
            except InvalidTransition:
                continue
            raise AssertionError(f"terminal {terminal} can move to {target}")
