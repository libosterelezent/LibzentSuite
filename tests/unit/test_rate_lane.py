"""Unit tests for core/rate_limit_manager/lane.py (the GlobalSendLane).

Deterministic via the engine-test idiom: a ManualClock plus a
wait_either double that ADVANCES the clock instead of blocking (with a
yield so concurrent waiters interleave), and a gated variant for the
parked-waiter paths. The gated harness clears its gate after every
setup notify AND after the first grant: enter()'s finally-wake fires
on_change, and a stale gate set acts as a spurious wake - the waiter
consumes it, advances the clock a full spacing, and self-grants (the
first drafts of these tests learned that the hard way).

Covers: disabled pass-through, immediate first grant, grant spacing
with the jitter-stamped expected wire instant, priority ordering of
concurrent waiters, pause/hold/release, disable-mid-wait draining,
cancelled waiters never blocking successors, prefixrate validation,
and the status shape.
"""

from __future__ import annotations

import asyncio
import unittest

from libzentsuite.core.errors import RatePolicyError
from libzentsuite.core.priority import Priority
from libzentsuite.core.rate_limit_manager.engine import ManualClock
from libzentsuite.core.rate_limit_manager.lane import MAX_PREFIXRATE, GlobalSendLane


class LaneHarness:
    """The lane on a ManualClock with an advancing wait double.

    ``wait_either`` records the requested wait, advances the clock by
    it (virtual time - no blocking), then yields so concurrent waiters
    interleave deterministically.
    """

    def __init__(self) -> None:
        self.clock = ManualClock()
        self.sleeps: list[float] = []
        self.wakes = 0
        self.lane = GlobalSendLane(
            clock=self.clock,
            wait_either=self._wait_either,
            on_change=self._on_change,
        )

    def _on_change(self) -> None:
        self.wakes += 1

    async def _wait_either(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.clock.advance(seconds)
        await asyncio.sleep(0)


class GatedHarness(LaneHarness):
    """wait_either parks on a gate; on_change opens it - mirroring the
    real wake-racing wait_either for tests that need a PARKED waiter."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    def _on_change(self) -> None:
        self.wakes += 1
        self.gate.set()

    async def _wait_either(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        await asyncio.wait_for(self.gate.wait(), timeout=5.0)
        self.gate.clear()
        self.clock.advance(seconds)

    def settle(self) -> None:
        """Drop every pending gate set (setup notifies, grant wakes)."""
        while self.gate.is_set():
            self.gate.clear()


class GlobalSendLaneTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_passes_through_without_queueing(self) -> None:
        h = LaneHarness()
        waited = await h.lane.enter(Priority.NORMAL)
        self.assertEqual(waited, 0.0)
        self.assertEqual(h.lane.grants, 0)
        self.assertEqual(h.lane.status()["waiting"], 0)

    async def test_first_grant_is_immediate(self) -> None:
        h = LaneHarness()
        h.lane.set_enabled(True)
        waited = await h.lane.enter(Priority.NORMAL)
        self.assertEqual(waited, 0.0)
        self.assertEqual(h.lane.grants, 1)

    async def test_second_grant_waits_the_spacing(self) -> None:
        h = LaneHarness()
        h.lane.set_enabled(True)
        h.lane.set_prefixrate(1.5)
        first = await h.lane.enter(Priority.NORMAL)
        self.assertEqual(first, 0.0)
        second = await h.lane.enter(Priority.NORMAL)
        # the advancing double moved the clock exactly one spacing
        self.assertAlmostEqual(second, 1.5, places=5)
        self.assertEqual(h.lane.grants, 2)

    async def test_jitter_stamps_the_expected_wire_instant(self) -> None:
        h = LaneHarness()
        h.lane.set_enabled(True)
        h.lane.set_prefixrate(2.0)
        await h.lane.enter(Priority.NORMAL, jitter=0.5)
        h.sleeps.clear()
        await h.lane.enter(Priority.NORMAL)
        # the spacing clock was stamped at admission + 0.5: the
        # successor waits a full 2.0 after THAT expected wire instant
        self.assertEqual(h.sleeps, [2.5])

    async def test_concurrent_waiters_grant_in_priority_order(self) -> None:
        h = LaneHarness()
        h.lane.set_enabled(True)
        h.lane.set_prefixrate(1.0)
        await h.lane.enter(Priority.NORMAL)  # stamps the spacing clock
        order: list[str] = []

        async def waiter(tag: str, priority: Priority) -> None:
            await h.lane.enter(priority)
            order.append(tag)

        # both tasks created back-to-back: LOW runs first and parks;
        # HIGH then enters the heap and the (priority, seq) ordering
        # makes it the grantable head
        low = asyncio.create_task(waiter("low", Priority.LOW))
        high = asyncio.create_task(waiter("high", Priority.HIGH))
        await asyncio.gather(low, high)
        self.assertEqual(order, ["high", "low"])

    async def test_pause_holds_then_resumes(self) -> None:
        h = GatedHarness()
        h.lane.set_enabled(True)
        h.lane.set_prefixrate(0)  # PAUSED: submissions hold
        self.assertTrue(h.lane.paused())
        h.settle()
        task = asyncio.create_task(h.lane.enter(Priority.NORMAL))
        await asyncio.sleep(0)  # the waiter parks on the gate
        self.assertEqual(h.lane.status()["waiting"], 1)
        self.assertEqual(h.lane.grants, 0)
        h.lane.set_prefixrate(1.0)  # resume: the notify wakes the gate
        waited = await asyncio.wait_for(task, 5.0)
        self.assertEqual(h.lane.grants, 1)
        self.assertGreaterEqual(waited, 0.0)
        # the waiter held at a poll pass while paused: the hold time
        # accumulated (the field existed but was never exercised) -
        # exactly one poll advance of 2.0s before the resume wake
        self.assertAlmostEqual(h.lane.held_off_seconds, 2.0, places=5)

    async def test_disable_drains_parked_waiters(self) -> None:
        h = GatedHarness()
        h.lane.set_enabled(True)
        await h.lane.enter(Priority.NORMAL)  # grant #1 (immediate)
        h.settle()  # the grant's finally-wake set the gate: drop it
        task = asyncio.create_task(h.lane.enter(Priority.NORMAL))
        await asyncio.sleep(0)  # parks on the spacing wait
        h.lane.set_enabled(False)  # DRAINS every waiter
        await asyncio.wait_for(task, 5.0)
        self.assertEqual(h.lane.grants, 1)  # the drained waiter was not granted
        self.assertEqual(h.lane.status()["waiting"], 0)

        h = GatedHarness()
        h.lane.set_enabled(True)
        await h.lane.enter(Priority.NORMAL)  # grant #1
        h.settle()  # the grant's finally-wake set the gate: drop it
        doomed = asyncio.create_task(h.lane.enter(Priority.NORMAL))
        await asyncio.sleep(0)  # the head parks on the spacing wait
        successor = asyncio.create_task(h.lane.enter(Priority.NORMAL))
        await asyncio.sleep(0)  # the successor parks behind the head
        doomed.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await doomed
        # PHASE-4 (S7-P2): the cancellation's finally-wake ALONE releases
        # the successor - no config change. The successor's poll advance
        # carries the clock past the spacing and the grant fires on
        # the recheck
        await asyncio.wait_for(successor, 5.0)
        self.assertEqual(h.lane.grants, 2)
        self.assertEqual(h.lane.status()["waiting"], 0)

    async def test_prefixrate_validation(self) -> None:
        h = LaneHarness()
        for bad in ("fast", None, float("nan"), float("inf"), -1.0, MAX_PREFIXRATE + 1):
            with self.assertRaises(RatePolicyError):
                h.lane.set_prefixrate(bad)
        self.assertEqual(h.lane.set_prefixrate(1.5), 1.5)
        self.assertEqual(h.lane.set_prefixrate(0), 0.0)

    async def test_status_shape(self) -> None:
        h = LaneHarness()
        h.lane.set_enabled(True)
        await h.lane.enter(Priority.NORMAL)
        status = h.lane.status()
        self.assertEqual(
            sorted(status),
            [
                "enabled",
                "grants",
                "held_off_seconds",
                "last_grant_age_s",
                "paused",
                "prefixrate",
                "waiting",
            ],
        )
        self.assertEqual(status["enabled"], True)
        self.assertEqual(status["grants"], 1)
        self.assertIsNotNone(status["last_grant_age_s"])
        self.assertEqual(status["waiting"], 0)


if __name__ == "__main__":
    unittest.main()
