"""Task Runtime phase-E tests: the workspace step types.

Deterministic and offline — pure type construction, fan-out, and
aggregation: no registry, no runner, no event loop. The §19
workspace plan's type-level slice: step construction and validation,
the failure-policy set, account expansion (section 10.6), and
aggregate verdicts (section 10.7). The orchestrator and runner
integration lands with the later phases.
"""

from __future__ import annotations

import unittest
from typing import Any

from libzentsuite.core.task_runtime.definitions import TaskReference
from libzentsuite.core.task_runtime.steps import (
    StepExpansion,
    StepFailurePolicy,
    StepOutcome,
    StepOverall,
    StepSummary,
    WorkspaceTaskStep,
    aggregate_step_outcomes,
    expand_step,
)


def _reference(
    plugin_id: str = "example_plugin",
    task_id: str = "collect_data",
    version: int = 1,
) -> TaskReference:
    """The canonical task reference a step points at."""
    return TaskReference(plugin_id=plugin_id, task_id=task_id, version=version)


def _step(
    step_id: str = "step_collect",
    targets: tuple[str, ...] | list[str] = ("account_a",),
    **overrides: Any,
) -> WorkspaceTaskStep:
    """A minimal valid step, overridable per test."""
    return WorkspaceTaskStep(
        id=step_id,
        task=overrides.pop("task", _reference()),
        targets=targets,
        **overrides,
    )


class WorkspaceTaskStepTests(unittest.TestCase):
    """Section 10.2: a step references a definition over chosen targets."""

    def test_the_canonical_shape_round_trips(self) -> None:
        step = WorkspaceTaskStep(
            id="step_collect",
            task=_reference(),
            targets=("account_a", "account_b"),
            input_template={"query": "daily"},
        )
        self.assertEqual(step.id, "step_collect")
        self.assertEqual(step.task, _reference())
        self.assertEqual(step.targets, ("account_a", "account_b"))
        self.assertEqual(step.input_template, {"query": "daily"})

    def test_defaults_are_conservative_and_explicit(self) -> None:
        step = _step()
        self.assertIs(step.failure_policy, StepFailurePolicy.FAIL_FAST)
        self.assertEqual(step.input_template, {})
        self.assertEqual(step.depends_on, ())

    def test_the_contract_example_passes_targets_as_a_list(self) -> None:
        # section 10.2's example passes a list; the step stores the tuple
        step = _step(targets=["account_a", "account_b"])
        self.assertEqual(step.targets, ("account_a", "account_b"))

    def test_the_step_id_is_a_reference_key(self) -> None:
        for bad in ("", "   ", "has space", "tab\tid"):
            with self.subTest(step_id=bad), self.assertRaises(ValueError):
                _step(step_id=bad)

    def test_targets_must_name_at_least_one_account(self) -> None:
        with self.assertRaises(ValueError):
            _step(targets=())

    def test_a_target_list_is_not_a_plain_string(self) -> None:
        with self.assertRaises(TypeError):
            _step(targets="account_a")  # type: ignore[arg-type]

    def test_duplicate_targets_are_an_authoring_bug(self) -> None:
        with self.assertRaises(ValueError):
            _step(targets=("account_a", "account_a"))

    def test_the_task_must_be_a_reference(self) -> None:
        with self.assertRaises(TypeError):
            _step(task="example_plugin.collect_data")

    def test_input_template_must_be_a_mapping(self) -> None:
        with self.assertRaises(TypeError):
            _step(input_template=["not", "a", "mapping"])

    def test_the_input_template_is_read_only(self) -> None:
        step = _step(input_template={"query": "daily"})
        with self.assertRaises(TypeError):
            step.input_template["query"] = "mutated"  # type: ignore[index]

    def test_failure_policy_must_be_the_enum(self) -> None:
        with self.assertRaises(TypeError):
            _step(failure_policy="fail_fast")

    def test_depends_on_normalizes_and_rejects_duplicates(self) -> None:
        step = _step(depends_on=["step_a", "step_b"])
        self.assertEqual(step.depends_on, ("step_a", "step_b"))
        with self.assertRaises(ValueError):
            _step(depends_on=("step_a", "step_a"))
        with self.assertRaises(ValueError):
            _step(depends_on=(" bad id",))

    def test_a_step_cannot_depend_on_itself(self) -> None:
        with self.assertRaises(ValueError):
            _step(depends_on=("step_collect",))


class StepFailurePolicyTests(unittest.TestCase):
    """Section 10.7: the three contract policies."""

    def test_the_values_are_the_three_contract_policies(self) -> None:
        self.assertEqual(
            {policy.value for policy in StepFailurePolicy},
            {"fail_fast", "continue_independent", "continue_all_targets"},
        )


class ExpandStepTests(unittest.TestCase):
    """Section 10.6: one expansion per target account, in target order."""

    def test_a_single_target_step_expands_once(self) -> None:
        expansions = expand_step(_step(), {"account_a": {"query": "daily"}})
        self.assertEqual(len(expansions), 1)
        self.assertEqual(
            expansions[0],
            StepExpansion(
                step_id="step_collect",
                task=_reference(),
                account_id="account_a",
                input={"query": "daily"},
            ),
        )

    def test_three_targets_expand_to_three_executions_in_target_order(self) -> None:
        step = _step(targets=("account_a", "account_b", "account_c"))
        inputs = {"account_a": {"batch": 0}, "account_b": {"batch": 1}, "account_c": {"batch": 2}}
        expansions = expand_step(step, inputs)
        self.assertEqual(
            [(expansion.account_id, expansion.input) for expansion in expansions],
            [("account_a", {"batch": 0}), ("account_b", {"batch": 1}), ("account_c", {"batch": 2})],
        )

    def test_each_expansion_carries_its_own_account(self) -> None:
        step = _step(targets=("account_a", "account_b"))
        expansions = expand_step(step, {"account_a": {"query": "a"}, "account_b": {"query": "b"}})
        self.assertEqual(
            {expansion.account_id for expansion in expansions}, {"account_a", "account_b"}
        )
        self.assertEqual(
            [expansion.step_id for expansion in expansions], ["step_collect", "step_collect"]
        )
        self.assertTrue(all(expansion.task == _reference() for expansion in expansions))

    def test_a_missing_resolved_input_is_rejected(self) -> None:
        step = _step(targets=("account_a", "account_b"))
        with self.assertRaises(ValueError) as ctx:
            expand_step(step, {"account_a": {}})
        self.assertIn("account_b", str(ctx.exception))

    def test_an_extra_resolved_input_is_rejected(self) -> None:
        step = _step(targets=("account_a",))
        with self.assertRaises(ValueError) as ctx:
            expand_step(step, {"account_a": {}, "account_z": {}})
        self.assertIn("account_z", str(ctx.exception))

    def test_expansions_snapshot_their_input(self) -> None:
        # section 10.5: no shared mutable mappings between steps —
        # the expansion holds its own snapshot
        resolved: dict[str, dict[str, str]] = {"account_a": {"query": "daily"}}
        (expansion,) = expand_step(_step(), resolved)
        resolved["account_a"] = {"query": "mutated"}
        self.assertEqual(expansion.input, {"query": "daily"})

    def test_the_expansion_input_is_read_only(self) -> None:
        (expansion,) = expand_step(_step(), {"account_a": {"query": "daily"}})
        with self.assertRaises(TypeError):
            expansion.input["query"] = "mutated"  # type: ignore[index]


class StepOutcomeTests(unittest.TestCase):
    """Section 10.7's per-target records: construction and normalization."""

    def test_outcome_construction_round_trips(self) -> None:
        outcome = StepOutcome(
            step_id="step_collect",
            account_id="account_a",
            state="succeeded",
            result={"records": ["r1"]},
        )
        self.assertEqual(outcome.step_id, "step_collect")
        self.assertEqual(outcome.account_id, "account_a")
        self.assertEqual(outcome.state, "succeeded")
        self.assertEqual(outcome.result, {"records": ["r1"]})
        self.assertIsNone(outcome.error)

    def test_a_failure_carries_its_message(self) -> None:
        outcome = StepOutcome(
            step_id="step_collect",
            account_id="account_b",
            state="failed",
            error="rate limited after 3 attempts",
        )
        self.assertEqual(outcome.error, "rate limited after 3 attempts")
        self.assertIsNone(outcome.result)

    def test_the_terminal_state_is_canonicalized(self) -> None:
        # section 11.1's title-case names and section 14's lowercase
        # event names are the same state; comparison stays exact
        for form in ("Succeeded", "SUCCEEDED", " succeeded "):
            with self.subTest(state=form):
                outcome = StepOutcome("step_collect", "account_a", form)
                self.assertEqual(outcome.state, "succeeded")

    def test_outcome_ids_and_state_are_validated(self) -> None:
        with self.assertRaises(ValueError):
            StepOutcome("", "account_a", "succeeded")
        with self.assertRaises(ValueError):
            StepOutcome("step_collect", "account_b", "   ")


class AggregateStepOutcomesTests(unittest.TestCase):
    """Section 10.7: the aggregate verdict across a step's targets."""

    @staticmethod
    def _outcomes(
        states: tuple[str, ...],
        step_id: str = "step_collect",
    ) -> tuple[StepOutcome, ...]:
        """One outcome per state, each on its own account."""
        return tuple(
            StepOutcome(step_id=step_id, account_id=f"account_{index}", state=state)
            for index, state in enumerate(states)
        )

    def _targets(self, count: int) -> tuple[str, ...]:
        """The declared targets matching ``_outcomes``' account ids."""
        return tuple(f"account_{index}" for index in range(count))

    def test_all_succeeded_means_the_step_succeeded(self) -> None:
        summary = aggregate_step_outcomes(
            "step_collect",
            self._targets(3),
            self._outcomes(("succeeded", "succeeded", "succeeded")),
        )
        self.assertEqual(
            summary,
            StepSummary(
                step_id="step_collect",
                total=3,
                succeeded=3,
                failed=0,
                overall=StepOverall.SUCCEEDED,
            ),
        )

    def test_a_failure_under_fail_fast_fails_the_step(self) -> None:
        outcomes = self._outcomes(("succeeded", "failed", "succeeded"))
        summary = aggregate_step_outcomes("step_collect", self._targets(3), outcomes)
        self.assertEqual((summary.total, summary.succeeded, summary.failed), (3, 2, 1))
        self.assertIs(summary.overall, StepOverall.FAILED)

    def test_a_failure_under_continue_all_targets_is_partial(self) -> None:
        outcomes = self._outcomes(("succeeded", "failed", "succeeded"))
        summary = aggregate_step_outcomes(
            "step_collect",
            self._targets(3),
            outcomes,
            failure_policy=StepFailurePolicy.CONTINUE_ALL_TARGETS,
        )
        self.assertEqual((summary.succeeded, summary.failed), (2, 1))
        self.assertIs(summary.overall, StepOverall.PARTIAL)

    def test_a_failure_under_continue_independent_is_partial(self) -> None:
        outcomes = self._outcomes(("failed", "succeeded"))
        summary = aggregate_step_outcomes(
            "step_collect",
            self._targets(2),
            outcomes,
            failure_policy=StepFailurePolicy.CONTINUE_INDEPENDENT,
        )
        self.assertIs(summary.overall, StepOverall.PARTIAL)

    def test_all_targets_failed_is_failed_even_when_continuation_is_allowed(self) -> None:
        outcomes = self._outcomes(("failed", "timed_out"))
        summary = aggregate_step_outcomes(
            "step_collect",
            self._targets(2),
            outcomes,
            failure_policy=StepFailurePolicy.CONTINUE_ALL_TARGETS,
        )
        self.assertEqual((summary.succeeded, summary.failed), (0, 2))
        self.assertIs(summary.overall, StepOverall.FAILED)

    def test_a_target_without_an_outcome_is_rejected(self) -> None:
        outcomes = self._outcomes(("succeeded", "succeeded"))
        with self.assertRaises(ValueError):
            aggregate_step_outcomes("step_collect", (*self._targets(2), "account_9"), outcomes)

    def test_an_outcome_for_an_undeclared_target_is_rejected(self) -> None:
        outcomes = (*self._outcomes(("succeeded",)), StepOutcome(
            step_id="step_collect", account_id="account_9", state="succeeded"
        ))
        with self.assertRaises(ValueError):
            aggregate_step_outcomes("step_collect", self._targets(2), outcomes)

    def test_a_duplicate_outcome_cannot_inflate_the_verdict(self) -> None:
        outcomes = self._outcomes(("succeeded", "succeeded")) + self._outcomes(("succeeded",))
        with self.assertRaises(ValueError):
            aggregate_step_outcomes("step_collect", self._targets(2), outcomes)

    def test_a_failed_target_never_lifts_the_step_to_success(self) -> None:
        # the section 10.7 rule itself: one failure blocks overall
        # success, no matter how many other targets completed
        for policy in StepFailurePolicy:
            with self.subTest(policy=policy):
                outcomes = self._outcomes(("succeeded",) * 5 + ("failed",))
                summary = aggregate_step_outcomes(
                    "step_collect", self._targets(6), outcomes, failure_policy=policy
                )
                self.assertIsNot(summary.overall, StepOverall.SUCCEEDED)
                self.assertEqual(summary.succeeded, 5)
                self.assertEqual(summary.failed, 1)

    def test_empty_outcomes_are_refused(self) -> None:
        with self.assertRaises(ValueError):
            aggregate_step_outcomes("step_collect", self._targets(1), ())

    def test_outcomes_from_another_step_are_refused(self) -> None:
        outcomes = self._outcomes(("succeeded",), step_id="step_other")
        with self.assertRaises(ValueError):
            aggregate_step_outcomes("step_collect", self._targets(1), outcomes)


if __name__ == "__main__":
    unittest.main()
