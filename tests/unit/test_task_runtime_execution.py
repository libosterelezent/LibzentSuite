"""Task Runtime phase-C tests: the execution contract.

The section 19 lifecycle plan over the phase-C types: every legal and
illegal state transition (the expected table is pinned here
independently, not derived from the implementation), request /
submission / outcome construction and validation, cooperative
cancellation semantics, TaskContext wiring, and the retry policy's
declaration and backoff arithmetic.

Deterministic and offline: real asyncio events on an
IsolatedAsyncioTestCase loop (one cooperative yield per test, never a
wall-clock sleep), plain dataclasses, no plugins, no database, no
runner.
"""

from __future__ import annotations

import asyncio
import unittest
from dataclasses import FrozenInstanceError
from types import MappingProxyType
from typing import Any

from libzentsuite.core.task_runtime.context import (
    CancellationToken,
    TaskCancelledError,
    TaskContext,
)
from libzentsuite.core.task_runtime.execution import (
    LEGAL_TRANSITIONS,
    SUBMISSION_STATES,
    TERMINAL_STATES,
    TaskExecutionState,
    TaskOutcome,
    TaskRequest,
    TaskSubmission,
)
from libzentsuite.core.task_runtime.retry import RetryPolicy


class TransientError(Exception):
    """A stand-in retryable failure class."""


class AnotherTransient(Exception):
    """A second retryable class (set membership)."""


#: the expected transition table, pinned independently of the
#: implementation: the section 11 diagram plus the cooperative
#: cancellation completions of CANCEL_REQUESTED (the execution.py
#: docstring records why those exist). Every legal and every illegal
#: transition below is asserted against this map, never derived from
#: LEGAL_TRANSITIONS itself.
_EXPECTED_TRANSITIONS: dict[TaskExecutionState, set[TaskExecutionState]] = {
    TaskExecutionState.SUBMITTED: {
        TaskExecutionState.QUEUED,
        TaskExecutionState.REJECTED,
    },
    TaskExecutionState.QUEUED: {
        TaskExecutionState.RUNNING,
        TaskExecutionState.CANCELLED,
        TaskExecutionState.REJECTED,
    },
    TaskExecutionState.RUNNING: {
        TaskExecutionState.SUCCEEDED,
        TaskExecutionState.FAILED,
        TaskExecutionState.TIMED_OUT,
        TaskExecutionState.CANCEL_REQUESTED,
        TaskExecutionState.INTERRUPTED,
    },
    TaskExecutionState.CANCEL_REQUESTED: {
        TaskExecutionState.CANCELLED,
        TaskExecutionState.SUCCEEDED,
        TaskExecutionState.FAILED,
        TaskExecutionState.TIMED_OUT,
        TaskExecutionState.INTERRUPTED,
    },
    TaskExecutionState.REJECTED: set(),
    TaskExecutionState.CANCELLED: set(),
    TaskExecutionState.SUCCEEDED: set(),
    TaskExecutionState.FAILED: set(),
    TaskExecutionState.TIMED_OUT: set(),
    TaskExecutionState.INTERRUPTED: set(),
}

_NON_TERMINAL: tuple[TaskExecutionState, ...] = (
    TaskExecutionState.SUBMITTED,
    TaskExecutionState.QUEUED,
    TaskExecutionState.RUNNING,
    TaskExecutionState.CANCEL_REQUESTED,
)

_TERMINAL: tuple[TaskExecutionState, ...] = (
    TaskExecutionState.SUCCEEDED,
    TaskExecutionState.FAILED,
    TaskExecutionState.TIMED_OUT,
    TaskExecutionState.CANCELLED,
    TaskExecutionState.REJECTED,
    TaskExecutionState.INTERRUPTED,
)


class TransitionTableTests(unittest.TestCase):
    """The section 11 transition law, pinned pair by pair."""

    def test_the_table_is_the_expected_map(self) -> None:
        for state, expected in _EXPECTED_TRANSITIONS.items():
            with self.subTest(state=state):
                self.assertEqual(LEGAL_TRANSITIONS[state], expected)

    def test_every_state_declares_its_targets(self) -> None:
        self.assertEqual(set(LEGAL_TRANSITIONS), set(TaskExecutionState))

    def test_every_legal_transition_is_allowed(self) -> None:
        for source, targets in _EXPECTED_TRANSITIONS.items():
            for target in targets:
                with self.subTest(source=source, target=target):
                    self.assertIn(target, LEGAL_TRANSITIONS[source])

    def test_every_illegal_transition_is_excluded(self) -> None:
        for source in TaskExecutionState:
            illegal = set(TaskExecutionState) - _EXPECTED_TRANSITIONS[source]
            for target in illegal:
                with self.subTest(source=source, target=target):
                    self.assertNotIn(target, LEGAL_TRANSITIONS[source])

    def test_terminal_states_have_no_outgoing_transitions(self) -> None:
        for state in _TERMINAL:
            with self.subTest(state=state):
                self.assertEqual(LEGAL_TRANSITIONS[state], frozenset())
                self.assertTrue(state.is_terminal)

    def test_the_birth_state_is_never_a_target(self) -> None:
        for source in TaskExecutionState:
            with self.subTest(source=source):
                self.assertNotIn(TaskExecutionState.SUBMITTED, LEGAL_TRANSITIONS[source])

    def test_is_terminal_partitions_the_states(self) -> None:
        self.assertEqual(set(_TERMINAL), set(TERMINAL_STATES))
        for state in TaskExecutionState:
            with self.subTest(state=state):
                self.assertIs(state.is_terminal, state in _TERMINAL)

    def test_the_wire_vocabulary_is_the_values(self) -> None:
        wire = {
            TaskExecutionState.SUBMITTED: "submitted",
            TaskExecutionState.REJECTED: "rejected",
            TaskExecutionState.QUEUED: "queued",
            TaskExecutionState.RUNNING: "running",
            TaskExecutionState.CANCEL_REQUESTED: "cancel_requested",
            TaskExecutionState.CANCELLED: "cancelled",
            TaskExecutionState.SUCCEEDED: "succeeded",
            TaskExecutionState.FAILED: "failed",
            TaskExecutionState.TIMED_OUT: "timed_out",
            TaskExecutionState.INTERRUPTED: "interrupted",
        }
        self.assertEqual(set(wire), set(TaskExecutionState))
        for state, value in wire.items():
            with self.subTest(state=state):
                self.assertEqual(state.value, value)
                self.assertEqual(str(state), value)  # StrEnum: the value IS the string


class TaskRequestTests(unittest.TestCase):
    """The immutable submission request (section 7.2)."""

    def test_the_canonical_request_round_trips(self) -> None:
        request = TaskRequest(
            plugin_id="example_plugin",
            task_id="collect_data",
            payload={"target": "guild-1"},
            account_id="primary",
            requested_by="plugin:collector",
            correlation_id="corr-42",
            idempotency_key="collect:guild-1",
        )
        self.assertEqual(request.plugin_id, "example_plugin")
        self.assertEqual(request.task_id, "collect_data")
        self.assertEqual(request.payload, {"target": "guild-1"})
        self.assertEqual(request.account_id, "primary")
        self.assertEqual(request.requested_by, "plugin:collector")
        self.assertEqual(request.correlation_id, "corr-42")
        self.assertEqual(request.idempotency_key, "collect:guild-1")

    def test_optional_fields_default_to_none(self) -> None:
        request = TaskRequest(plugin_id="p", task_id="t", payload={})
        self.assertIsNone(request.account_id)
        self.assertIsNone(request.requested_by)
        self.assertIsNone(request.correlation_id)
        self.assertIsNone(request.idempotency_key)

    def test_identity_ids_reject_emptiness_and_whitespace(self) -> None:
        for bad in ("", "   ", "has space", "tab\tid"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    TaskRequest(plugin_id=bad, task_id="t", payload={})
                with self.assertRaises(ValueError):
                    TaskRequest(plugin_id="p", task_id=bad, payload={})

    def test_account_id_is_none_or_a_non_empty_string(self) -> None:
        with self.assertRaises(ValueError):
            TaskRequest(plugin_id="p", task_id="t", payload={}, account_id="   ")
        request = TaskRequest(plugin_id="p", task_id="t", payload={}, account_id=None)
        self.assertIsNone(request.account_id)

    def test_optional_keys_reject_empty_strings(self) -> None:
        for field_name in ("requested_by", "correlation_id", "idempotency_key"):
            with self.subTest(field=field_name), self.assertRaises(ValueError):
                TaskRequest(plugin_id="p", task_id="t", payload={}, **{field_name: "  "})

    def test_payload_must_be_a_mapping(self) -> None:
        for bad in (None, ["target"], "target", {"target"}, 42):
            with self.subTest(bad=type(bad).__name__), self.assertRaises(ValueError):
                TaskRequest(plugin_id="p", task_id="t", payload=bad)  # type: ignore[arg-type]

    def test_any_mapping_payload_is_accepted(self) -> None:
        for payload in ({}, {"target": "guild-1"}, MappingProxyType({"k": 1})):
            with self.subTest(payload=payload):
                request = TaskRequest(plugin_id="p", task_id="t", payload=payload)
                self.assertEqual(request.payload, payload)

    def test_requests_are_immutable(self) -> None:
        request = TaskRequest(plugin_id="p", task_id="t", payload={})
        with self.assertRaises(FrozenInstanceError):
            request.task_id = "other"  # type: ignore[misc]


class TaskSubmissionTests(unittest.TestCase):
    """The submission response (section 7.3): admission, not outcome."""

    def test_the_canonical_submission_round_trips(self) -> None:
        submission = TaskSubmission(execution_id="exec-1", status=TaskExecutionState.QUEUED)
        self.assertEqual(submission.execution_id, "exec-1")
        self.assertEqual(submission.status, TaskExecutionState.QUEUED)

    def test_every_submission_state_is_representable(self) -> None:
        for state in SUBMISSION_STATES:
            with self.subTest(state=state):
                submission = TaskSubmission(execution_id="exec-1", status=state)
                self.assertIs(submission.status, state)

    def test_rejection_is_representable_and_terminal(self) -> None:
        submission = TaskSubmission(execution_id="exec-1", status=TaskExecutionState.REJECTED)
        self.assertTrue(submission.status.is_terminal)  # 7.4: never dressed up as queued

    def test_execution_id_is_a_reference_key(self) -> None:
        for bad in ("", "   ", "has space"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                TaskSubmission(execution_id=bad, status=TaskExecutionState.QUEUED)

    def test_status_cannot_describe_life_after_admission(self) -> None:
        beyond_admission = set(TaskExecutionState) - set(SUBMISSION_STATES)
        for state in beyond_admission:
            with self.subTest(state=state), self.assertRaises(ValueError):
                TaskSubmission(execution_id="exec-1", status=state)

    def test_status_must_be_the_enum_not_a_wire_string(self) -> None:
        with self.assertRaises(ValueError):
            TaskSubmission(execution_id="exec-1", status="queued")  # type: ignore[arg-type]

    def test_submissions_are_immutable(self) -> None:
        submission = TaskSubmission(execution_id="exec-1", status=TaskExecutionState.QUEUED)
        with self.assertRaises(FrozenInstanceError):
            submission.status = TaskExecutionState.REJECTED  # type: ignore[misc]


class TaskOutcomeTests(unittest.TestCase):
    """The terminal result (sections 11 and 13.1)."""

    def test_a_succeeded_outcome_carries_the_result(self) -> None:
        outcome = TaskOutcome(
            execution_id="exec-1",
            state=TaskExecutionState.SUCCEEDED,
            result={"records": 3},
            attempts=1,
        )
        self.assertEqual(outcome.result, {"records": 3})
        self.assertEqual(outcome.error, "")
        self.assertEqual(outcome.attempts, 1)

    def test_a_failed_outcome_carries_the_error(self) -> None:
        outcome = TaskOutcome(
            execution_id="exec-1",
            state=TaskExecutionState.FAILED,
            error="collector raised ValueError",
            attempts=2,
        )
        self.assertIsNone(outcome.result)
        self.assertEqual(outcome.error, "collector raised ValueError")
        self.assertEqual(outcome.attempts, 2)

    def test_a_timed_out_outcome_may_carry_the_error(self) -> None:
        outcome = TaskOutcome(
            execution_id="exec-1",
            state=TaskExecutionState.TIMED_OUT,
            error="exceeded the 30s deadline",
        )
        self.assertEqual(outcome.error, "exceeded the 30s deadline")

    def test_outcomes_are_terminal_only(self) -> None:
        for state in _NON_TERMINAL:
            with self.subTest(state=state), self.assertRaises(ValueError):
                TaskOutcome(execution_id="exec-1", state=state)

    def test_result_is_carried_only_by_success(self) -> None:
        for state in (
            TaskExecutionState.FAILED,
            TaskExecutionState.CANCELLED,
            TaskExecutionState.REJECTED,
            TaskExecutionState.TIMED_OUT,
        ):
            with self.subTest(state=state), self.assertRaises(ValueError):
                TaskOutcome(execution_id="exec-1", state=state, result={"partial": 1})

    def test_error_is_carried_only_by_failure_or_timeout(self) -> None:
        for state in (
            TaskExecutionState.SUCCEEDED,
            TaskExecutionState.CANCELLED,
            TaskExecutionState.REJECTED,
            TaskExecutionState.INTERRUPTED,
        ):
            with self.subTest(state=state), self.assertRaises(ValueError):
                TaskOutcome(execution_id="exec-1", state=state, error="boom")

    def test_attempted_states_require_at_least_one_attempt(self) -> None:
        for state in (
            TaskExecutionState.SUCCEEDED,
            TaskExecutionState.FAILED,
            TaskExecutionState.TIMED_OUT,
        ):
            with self.subTest(state=state), self.assertRaises(ValueError):
                TaskOutcome(execution_id="exec-1", state=state, attempts=0)

    def test_rejected_never_ran_attempts(self) -> None:
        with self.assertRaises(ValueError):
            TaskOutcome(execution_id="exec-1", state=TaskExecutionState.REJECTED)
        outcome = TaskOutcome(execution_id="exec-1", state=TaskExecutionState.REJECTED, attempts=0)
        self.assertEqual(outcome.attempts, 0)

    def test_unstarted_terminal_states_allow_zero_attempts(self) -> None:
        for state in (TaskExecutionState.CANCELLED, TaskExecutionState.INTERRUPTED):
            with self.subTest(state=state):
                outcome = TaskOutcome(execution_id="exec-1", state=state, attempts=0)
                self.assertEqual(outcome.attempts, 0)

    def test_attempts_never_go_negative(self) -> None:
        for state in _TERMINAL:
            with self.subTest(state=state), self.assertRaises(ValueError):
                TaskOutcome(execution_id="exec-1", state=state, attempts=-1)

    def test_outcomes_are_immutable(self) -> None:
        outcome = TaskOutcome(execution_id="exec-1", state=TaskExecutionState.SUCCEEDED)
        with self.assertRaises(FrozenInstanceError):
            outcome.result = "rewritten"  # type: ignore[misc]


class CancellationTokenTests(unittest.IsolatedAsyncioTestCase):
    """Cooperative cancellation (section 12): a checkpoint, not a force-stop."""

    def test_a_fresh_token_is_not_requested(self) -> None:
        token = CancellationToken()
        self.assertFalse(token.is_requested)
        token.raise_if_requested()  # a no-op before any request

    def test_request_arms_the_checkpoints(self) -> None:
        token = CancellationToken()
        token.request()
        self.assertTrue(token.is_requested)
        with self.assertRaises(TaskCancelledError) as ctx:
            token.raise_if_requested()
        self.assertIsInstance(ctx.exception, Exception)  # catchable as plain Exception

    def test_request_is_idempotent(self) -> None:
        token = CancellationToken()
        token.request()
        token.request()
        self.assertTrue(token.is_requested)

    async def test_wait_returns_immediately_when_already_requested(self) -> None:
        token = CancellationToken()
        token.request()
        await token.wait()  # must not park: the flag is already set

    async def test_wait_parks_until_the_request_arrives(self) -> None:
        token = CancellationToken()
        waiter = asyncio.create_task(token.wait())
        await asyncio.sleep(0)  # one cooperative yield: the waiter reaches the event
        self.assertFalse(waiter.done())
        token.request()
        await waiter  # the request must release it, no timeout crutch
        self.assertTrue(waiter.done())

    async def test_every_waiter_releases_together(self) -> None:
        token = CancellationToken()
        waiters = [asyncio.create_task(token.wait()) for _ in range(3)]
        await asyncio.sleep(0)
        token.request()
        await asyncio.gather(*waiters)
        self.assertTrue(all(waiter.done() for waiter in waiters))


class TaskContextTests(unittest.TestCase):
    """The execution-scoped context (section 9)."""

    def _context(self, **overrides: Any) -> TaskContext:
        fields: dict[str, Any] = {
            "execution_id": "exec-1",
            "plugin_id": "example_plugin",
            "task_id": "collect_data",
            "cancellation": CancellationToken(),
        }
        fields.update(overrides)
        return TaskContext(**fields)

    def test_the_canonical_context_round_trips(self) -> None:
        token = CancellationToken()
        context = TaskContext(
            execution_id="exec-1",
            plugin_id="example_plugin",
            task_id="collect_data",
            cancellation=token,
            account_id="primary",
            correlation_id="corr-42",
            workspace_execution_id="ws-run-7",
        )
        self.assertEqual(context.execution_id, "exec-1")
        self.assertEqual(context.plugin_id, "example_plugin")
        self.assertEqual(context.task_id, "collect_data")
        self.assertIs(context.cancellation, token)
        self.assertEqual(context.account_id, "primary")
        self.assertEqual(context.correlation_id, "corr-42")
        self.assertEqual(context.workspace_execution_id, "ws-run-7")

    def test_optional_fields_default_to_none(self) -> None:
        context = self._context()
        self.assertIsNone(context.account_id)
        self.assertIsNone(context.correlation_id)
        self.assertIsNone(context.workspace_execution_id)

    def test_identity_ids_are_validated(self) -> None:
        for bad in ("", "   ", "has space"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self._context(execution_id=bad)
                with self.assertRaises(ValueError):
                    self._context(plugin_id=bad)
                with self.assertRaises(ValueError):
                    self._context(task_id=bad)

    def test_optional_keys_reject_empty_strings(self) -> None:
        for field_name in ("account_id", "correlation_id", "workspace_execution_id"):
            with self.subTest(field=field_name), self.assertRaises(ValueError):
                self._context(**{field_name: "  "})

    def test_the_cancellation_token_is_required_and_typed(self) -> None:
        with self.assertRaises(TypeError):
            TaskContext(execution_id="e", plugin_id="p", task_id="t")  # type: ignore[call-arg]
        with self.assertRaises(ValueError):
            self._context(cancellation="not a token")  # type: ignore[arg-type]

    def test_contexts_are_immutable(self) -> None:
        context = self._context()
        with self.assertRaises(FrozenInstanceError):
            context.task_id = "other"  # type: ignore[misc]

    def test_the_token_is_live_wiring_not_a_snapshot(self) -> None:
        token = CancellationToken()
        context = self._context(cancellation=token)
        self.assertFalse(context.cancellation.is_requested)
        token.request()  # the runner signal reaches the callable through the context
        self.assertTrue(context.cancellation.is_requested)
        with self.assertRaises(TaskCancelledError):
            context.cancellation.raise_if_requested()


class RetryPolicyTests(unittest.TestCase):
    """Retry is explicit, never automatic (section 13)."""

    def test_defaults_declare_no_retries(self) -> None:
        policy = RetryPolicy()
        self.assertEqual(policy.retry_on, frozenset())
        self.assertEqual(policy.max_attempts, 1)
        self.assertEqual(policy.backoff_base_s, 1.0)
        self.assertEqual(policy.backoff_multiplier, 2.0)
        self.assertFalse(policy.timeout_retryable)
        self.assertFalse(policy.cancellation_retryable)

    def test_the_switches_can_be_declared(self) -> None:
        policy = RetryPolicy(timeout_retryable=True, cancellation_retryable=True)
        self.assertTrue(policy.timeout_retryable)
        self.assertTrue(policy.cancellation_retryable)

    def test_max_attempts_starts_at_one(self) -> None:
        for bad in (0, -1):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                RetryPolicy(max_attempts=bad)

    def test_backoff_base_must_be_positive(self) -> None:
        for bad in (0, -0.5):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                RetryPolicy(backoff_base_s=bad)

    def test_backoff_multiplier_may_hold_but_not_shrink(self) -> None:
        with self.assertRaises(ValueError):
            RetryPolicy(backoff_multiplier=0.5)
        self.assertEqual(RetryPolicy(backoff_multiplier=1.0).backoff_multiplier, 1.0)

    def test_retry_on_holds_exception_types_only(self) -> None:
        with self.assertRaises(ValueError):
            RetryPolicy(retry_on=frozenset({int}))  # type: ignore[arg-type]  # not an Exception
        with self.assertRaises(ValueError):
            RetryPolicy(retry_on=frozenset({TransientError()}))  # type: ignore[arg-type]  # instance

    def test_retry_on_is_frozen_even_from_a_mutable_set(self) -> None:
        mutable = {TransientError, AnotherTransient}
        policy = RetryPolicy(retry_on=mutable)  # type: ignore[arg-type]
        self.assertIsInstance(policy.retry_on, frozenset)
        self.assertEqual(policy.retry_on, frozenset({TransientError, AnotherTransient}))
        mutable.clear()
        self.assertEqual(policy.retry_on, frozenset({TransientError, AnotherTransient}))

    def test_delay_for_attempt_is_geometric(self) -> None:
        policy = RetryPolicy()
        self.assertEqual([policy.delay_for_attempt(n) for n in (1, 2, 3)], [1.0, 2.0, 4.0])

    def test_delay_for_attempt_follows_the_declared_shape(self) -> None:
        policy = RetryPolicy(backoff_base_s=0.5, backoff_multiplier=3.0)
        delays = [policy.delay_for_attempt(n) for n in (1, 2, 3, 4)]
        self.assertEqual(delays, [0.5, 1.5, 4.5, 13.5])

    def test_delay_for_attempt_is_one_indexed(self) -> None:
        policy = RetryPolicy()
        for bad in (0, -1):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                policy.delay_for_attempt(bad)

    def test_policies_are_immutable(self) -> None:
        policy = RetryPolicy()
        with self.assertRaises(FrozenInstanceError):
            policy.max_attempts = 5  # type: ignore[misc]
    def test_non_finite_backoff_values_are_rejected(self) -> None:
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(field="base", bad=bad), self.assertRaises(ValueError):
                RetryPolicy(backoff_base_s=bad, max_attempts=2)
            with self.subTest(field="multiplier", bad=bad), self.assertRaises(ValueError):
                RetryPolicy(backoff_multiplier=bad, max_attempts=2)
            with self.subTest(field="cap", bad=bad), self.assertRaises(ValueError):
                RetryPolicy(max_backoff_s=bad, max_attempts=2)

    def test_delay_is_capped_and_never_overflows(self) -> None:
        policy = RetryPolicy(
            max_attempts=5000, backoff_base_s=1.0, backoff_multiplier=2.0, max_backoff_s=60.0
        )
        self.assertEqual(policy.delay_for_attempt(3), 4.0)  # below the cap: geometric
        self.assertEqual(policy.delay_for_attempt(2000), 60.0)  # no OverflowError
        self.assertEqual(policy.delay_for_attempt(5000), 60.0)


if __name__ == "__main__":
    unittest.main()
