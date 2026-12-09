"""Task Runtime Stage-2 tests: the plugin-facing task facade.

The integration addendum section 11 contract over
:class:`RunnerTaskFacade` — the seam the toolbox exposes as
``ctx.tasks``:

* the authenticated context pins the plugin id (11.1): submit carries
  the FACADE's identity, never a caller-supplied one — proven by two
  plugins registering the same task id with distinct callables, where
  the facade's plugin must resolve its own callable;
* the account scope defaults to the facade's account when the call
  names none; a named account overrides it;
* the gentler await contract: wait returns the terminal outcome,
  returns None — not a raise — when its timeout expires, and still
  raises KeyError for an id the runner never issued (awaiting asserts
  a submission of your own);
* get is a query: the live execution's state, None for an unknown id;
* cancel delegates: True while the execution can still stop, False
  once terminal;
* the response/exception split holds through the facade (11.2): an
  unknown task id is a REJECTED submission, and a malformed payload
  raises TypeError at the runner's boundary.

Deterministic and offline (the runner suite's precedent): the real
in-memory TaskRegistry with fake callables, a recording fake bus,
asyncio events as gates — a parked callable never moves until the
test releases it. The one wall-clock wait is the timeout mechanism
under test itself (the facade's None-on-timeout contract); it asserts
the outcome, never the timing.
"""

from __future__ import annotations

import asyncio
import unittest
from typing import TYPE_CHECKING

from libzentsuite.core.task_runtime.definitions import TaskDefinition, TaskExecutionPolicy
from libzentsuite.core.task_runtime.events import TaskExecutionStarted
from libzentsuite.core.task_runtime.execution import TaskExecutionState
from libzentsuite.core.task_runtime.plugin_api import RunnerTaskFacade
from libzentsuite.core.task_runtime.registry import TaskRegistry
from libzentsuite.core.task_runtime.runner import TaskRunner

if TYPE_CHECKING:
    from typing import Any

    from libzentsuite.core.event_bus import Event
    from libzentsuite.core.task_runtime.context import TaskContext
    from libzentsuite.core.task_runtime.plugin_api import PluginTaskService


class FakeBus:
    """The runner's bus seam (14): publish_nowait, recorded."""

    def __init__(self) -> None:
        self.events: list[Event] = []

    def publish_nowait(self, event: Event) -> asyncio.Task[None] | None:
        self.events.append(event)
        return None


async def _ok(ctx: TaskContext, payload: Any) -> Any:
    """A stand-in plugin callable."""
    return "done"


def _definition(
    plugin_id: str = "example_plugin",
    task_id: str = "collect_data",
    fn: Any = _ok,
    policy: TaskExecutionPolicy | None = None,
) -> TaskDefinition:
    """A registered-definition stand-in; the default policy is permissive."""
    return TaskDefinition(
        id=task_id,
        name=f"Task {task_id}",
        callable=fn,
        plugin_id=plugin_id,
        execution_policy=policy if policy is not None else TaskExecutionPolicy(),
    )


class FacadeTestCase(unittest.IsolatedAsyncioTestCase):
    """Common scaffolding (the runner suite's precedent): a fresh
    registry and recording bus per test, a facade pinned to the
    account-scoped context the account tests exercise, and every
    test's runner stopped on teardown so no dispatch worker or
    execution task outlives its loop."""

    def setUp(self) -> None:
        self.bus = FakeBus()
        self.registry = TaskRegistry()
        self.runner: TaskRunner | None = None
        self.addAsyncCleanup(self._stop_runner)

    def make_facade(
        self,
        *definitions: TaskDefinition,
        plugin_id: str = "example_plugin",
        account_id: str | None = "acct",
        **config: Any,
    ) -> RunnerTaskFacade:
        for definition in definitions:
            self.registry.register(definition)
        self.runner = TaskRunner(self.registry, self.bus, **config)
        return RunnerTaskFacade(self.runner, plugin_id=plugin_id, account_id=account_id)

    async def _stop_runner(self) -> None:
        if self.runner is not None:
            await self.runner.stop(timeout=0.0)


class ContextPinningTests(FacadeTestCase):
    """Addendum 11.1: ownership resolves from the authenticated context."""

    async def test_submit_carries_the_facades_plugin_id(self) -> None:
        async def plugin_a(ctx: TaskContext, payload: Any) -> Any:
            return "from-a"

        async def plugin_b(ctx: TaskContext, payload: Any) -> Any:
            return "from-b"

        # the SAME task id under two owners: whichever plugin id the
        # submission carried decides which callable runs — the facade
        # for "plugin_a" must resolve "plugin_a"'s, proving the pinned
        # identity reached the runner (a wrong or missing id would
        # reject or run the other owner's callable)
        facade = self.make_facade(
            _definition(plugin_id="plugin_a", fn=plugin_a),
            _definition(plugin_id="plugin_b", fn=plugin_b),
            plugin_id="plugin_a",
        )
        submission = await facade.submit("collect_data", payload={})
        self.assertIs(submission.status, TaskExecutionState.QUEUED)
        outcome = await facade.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.SUCCEEDED)
        self.assertEqual(outcome.result, "from-a")
        started = next(e for e in self.bus.events if isinstance(e, TaskExecutionStarted))
        self.assertEqual(started.plugin_id, "plugin_a")


class AccountScopeTests(FacadeTestCase):
    """The account scope defaults to the facade's; a call may name another."""

    async def test_the_call_names_no_account_so_the_facades_applies(self) -> None:
        captured: list[TaskContext] = []

        async def collect(ctx: TaskContext, payload: Any) -> Any:
            captured.append(ctx)
            return None

        facade = self.make_facade(_definition(fn=collect))
        # the default policy requires an account, so the submission
        # being QUEUED at all proves the facade's scope reached the
        # runner; the context records which one
        submission = await facade.submit("collect_data", payload={"target": "x"})
        self.assertIs(submission.status, TaskExecutionState.QUEUED)
        await facade.wait(submission.execution_id)
        (ctx,) = captured
        self.assertEqual(ctx.account_id, "acct")

    async def test_an_explicit_none_is_still_the_unnamed_case(self) -> None:
        # None on the call does not CLEAR the facade's scope — it is
        # the unnamed case, and the default applies
        captured: list[str | None] = []

        async def collect(ctx: TaskContext, payload: Any) -> Any:
            captured.append(ctx.account_id)
            return None

        facade = self.make_facade(_definition(fn=collect))
        submission = await facade.submit("collect_data", payload={}, account_id=None)
        self.assertIs(submission.status, TaskExecutionState.QUEUED)
        await facade.wait(submission.execution_id)
        self.assertEqual(captured, ["acct"])

    async def test_a_named_account_overrides_the_default(self) -> None:
        captured: list[str | None] = []

        async def collect(ctx: TaskContext, payload: Any) -> Any:
            captured.append(ctx.account_id)
            return None

        facade = self.make_facade(_definition(fn=collect))
        submission = await facade.submit("collect_data", payload={}, account_id="other")
        self.assertIs(submission.status, TaskExecutionState.QUEUED)
        await facade.wait(submission.execution_id)
        self.assertEqual(captured, ["other"])


class WaitTests(FacadeTestCase):
    """The protocol's gentler await contract."""

    async def test_wait_returns_the_terminal_outcome(self) -> None:
        facade = self.make_facade(_definition())
        submission = await facade.submit("collect_data", payload={})
        outcome = await facade.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.SUCCEEDED)
        self.assertEqual(outcome.result, "done")
        # a completed execution's wait returns immediately: the same
        # terminal outcome, never a second run
        again = await facade.wait(submission.execution_id)
        self.assertIs(again, outcome)

    async def test_wait_returns_none_when_the_timeout_expires(self) -> None:
        release = asyncio.Event()

        async def parked(ctx: TaskContext, payload: Any) -> Any:
            await release.wait()
            return "late"

        facade = self.make_facade(_definition(fn=parked))
        submission = await facade.submit("collect_data", payload={})
        for _ in range(4):
            await asyncio.sleep(0)
        self.assertIs(await facade.get(submission.execution_id), TaskExecutionState.RUNNING)

        # the budget expires quietly: None, not a raised TimeoutError
        # (the runner's own wait raises; the plugin-facing one must not)
        self.assertIsNone(await facade.wait(submission.execution_id, timeout=0.01))

        release.set()
        outcome = await facade.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.SUCCEEDED)
        self.assertEqual(outcome.result, "late")

    async def test_wait_on_an_unknown_execution_still_raises(self) -> None:
        # awaiting an id asserts a submission of your own: the miss is
        # a bug (KeyError), not a query — the opposite of get
        facade = self.make_facade()
        with self.assertRaises(KeyError):
            await facade.wait("no-such-execution")


class GetTests(FacadeTestCase):
    """get is a query: the runner's state for live ids, None for unknown."""

    async def test_get_reflects_the_live_state(self) -> None:
        release = asyncio.Event()

        async def parked(ctx: TaskContext, payload: Any) -> Any:
            await release.wait()
            return None

        facade = self.make_facade(_definition(fn=parked))
        submission = await facade.submit("collect_data", payload={})
        for _ in range(4):
            await asyncio.sleep(0)
        self.assertIs(await facade.get(submission.execution_id), TaskExecutionState.RUNNING)

        release.set()
        await facade.wait(submission.execution_id)
        self.assertIs(await facade.get(submission.execution_id), TaskExecutionState.SUCCEEDED)

    async def test_get_on_an_unknown_id_returns_none(self) -> None:
        # a query, not a bug: the runner's KeyError becomes None here
        facade = self.make_facade()
        self.assertIsNone(await facade.get("no-such-execution"))


class CancelTests(FacadeTestCase):
    """cancel delegates to the runner's cooperative cancellation (12)."""

    async def test_cancel_is_true_while_running_and_false_once_terminal(self) -> None:
        async def cooperative(ctx: TaskContext, payload: Any) -> Any:
            await ctx.cancellation.wait()
            ctx.cancellation.raise_if_requested()
            return "unreachable"

        facade = self.make_facade(_definition(fn=cooperative))
        submission = await facade.submit("collect_data", payload={})
        for _ in range(4):
            await asyncio.sleep(0)
        self.assertIs(await facade.get(submission.execution_id), TaskExecutionState.RUNNING)

        self.assertTrue(await facade.cancel(submission.execution_id))
        outcome = await facade.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.CANCELLED)

        # terminal work has nothing left to cancel
        self.assertFalse(await facade.cancel(submission.execution_id))


class ResponseShapeTests(FacadeTestCase):
    """Addendum 11.2: rejection is a response; malformed input is an exception."""

    async def test_an_unknown_task_id_is_rejected_through_the_facade(self) -> None:
        facade = self.make_facade(_definition())
        submission = await facade.submit("nope", payload={})
        self.assertIs(submission.status, TaskExecutionState.REJECTED)
        outcome = await facade.wait(submission.execution_id)
        self.assertIs(outcome.state, TaskExecutionState.REJECTED)
        self.assertEqual(outcome.attempts, 0)

    async def test_a_malformed_payload_raises_through_the_facade(self) -> None:
        # the boundary holds: a list is a programmer error wherever it
        # enters — the runner's TypeError propagates, not a rejection
        facade = self.make_facade(_definition())
        with self.assertRaises(TypeError):
            await facade.submit("collect_data", payload=[1, 2])


class ProtocolConformanceTests(FacadeTestCase):
    """The facade's relationship to the toolbox seam it implements."""

    async def test_the_facade_is_assignable_as_the_plugin_task_service(self) -> None:
        facade = self.make_facade(_definition())
        # the annotation is the statement: the assignment type-checks
        # only when RunnerTaskFacade satisfies PluginTaskService
        # structurally; at runtime it proves the seam imports and the
        # facade is the service the plugin holds
        service: PluginTaskService = facade
        self.assertIs(service, facade)


if __name__ == "__main__":
    unittest.main()
