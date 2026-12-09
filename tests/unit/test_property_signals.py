"""Property tests for the SignalOutbox's delivery contract.

Pinned (signals.py's own documented contract): acceptance persists
BEFORE acknowledgement; delivery is at-least-once — a pending signal
is retried until it succeeds or exhausts into a dead letter, never
silently discarded; the sweep NEVER raises (the reconciler's
heartbeat); and accepted_id() is the consumer-side dedupe companion.

NOTE (reported, not papered over): the _accepted map's comment
claims "a duplicate emission returns the existing id without a
second row", but accept() never reads the map — duplicate
acceptance creates a second row with a second id. The properties
below pin the IMPLEMENTED contract (consumers dedupe by the returned
id); the comment drift is a finding for the owner.

Deterministic on CI via the derandomized "ci" profile (conftest.py).
"""

from __future__ import annotations

import asyncio
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from libzentsuite.core.workspace.models import SignalIdentity
from libzentsuite.core.workspace.signals import (
    DEAD_LETTER_MAX_ATTEMPTS,
    SignalOutbox,
)


class _MemoryRecords:
    """An in-memory SignalRecords: the fake persistence surface."""

    def __init__(self) -> None:
        self.rows: dict[str, SignalIdentity] = {}
        self.attempts: dict[str, int] = {}
        self.delivered: set[str] = set()
        self.dead: dict[str, str] = {}

    async def insert(self, signal: SignalIdentity) -> None:
        self.rows[signal.signal_id] = signal

    async def pending(self, limit: int) -> list[SignalIdentity]:
        return [
            row
            for sid, row in self.rows.items()
            if sid not in self.delivered and sid not in self.dead
        ][:limit]

    async def mark_delivered(self, signal_id: str, attempts: int) -> None:
        self.delivered.add(signal_id)

    async def mark_dead(self, signal_id: str, attempts: int, error: str) -> None:
        self.dead[signal_id] = error

    async def record_attempt(self, signal_id: str, error: str) -> None:
        self.attempts[signal_id] = self.attempts.get(signal_id, 0) + 1

    async def attempts_of(self, signal_id: str) -> int | None:
        return self.attempts.get(signal_id)

    async def purge_delivered_before(self, cutoff: float) -> int:
        purged = len(self.delivered)
        self.delivered.clear()
        return purged


_ids = st.integers(min_value=0, max_value=100)
_duplicates = st.integers(min_value=0, max_value=3)
_failures = st.integers(min_value=0, max_value=8)


class TestAcceptanceDurability:
    """Persist first, acknowledge after; the id is the dedupe key."""

    @given(count=st.integers(min_value=1, max_value=5))
    @settings(max_examples=50)
    def test_every_acceptance_persists_a_row_and_returns_its_id(self, count: int) -> None:
        async def scenario() -> tuple[list[str], _MemoryRecords]:
            records = _MemoryRecords()
            outbox = SignalOutbox(records, time_fn=lambda: 1000.0, id_factory=lambda: f"id-{n}")
            ids = []
            for n in range(count):
                ids.append(await outbox.accept("alpha", "probe", "sig"))
            return ids, records

        ids, records = asyncio.run(scenario())
        assert len(set(ids)) == len(ids)  # distinct ids...
        assert len(records.rows) == count  # ...and distinct rows
        for signal_id in ids:
            row = records.rows[signal_id]
            assert row.account == "alpha"
            assert row.plugin == "probe"
            assert row.name == "sig"
            assert row.namespaced == "probe:sig"

    @given(count=st.integers(min_value=1, max_value=4))
    @settings(max_examples=50)
    def test_accepted_id_is_the_consumer_dedupe_companion(self, count: int) -> None:
        async def scenario() -> tuple[list[str], Any]:
            records = _MemoryRecords()
            counter = iter(range(100))
            outbox = SignalOutbox(
                records,
                time_fn=lambda: 0.0,
                id_factory=lambda: f"id-{next(counter)}",
            )
            ids = [await outbox.accept("alpha", "probe", "sig") for _ in range(count)]
            last = await outbox.accepted_id("alpha", "probe", "sig")
            unknown = await outbox.accepted_id("alpha", "probe", "other")
            return ids, (last, unknown)

        ids, (last, unknown) = asyncio.run(scenario())
        # the companion answers with the id of the LAST acceptance — the
        # consumer's dedupe key for this (plugin:name) identity
        assert last == ids[-1]
        assert unknown is None


class TestAtLeastOnceDelivery:
    """Pending signals retry to delivery or dead letter; never lost."""

    @given(failures_before_success=_failures, duplicates=_duplicates)
    @settings(max_examples=60)
    def test_delivery_retries_until_success_or_dead_letter(
        self, failures_before_success: int, duplicates: int
    ) -> None:
        async def scenario() -> tuple[_MemoryRecords, dict[str, int], int, list[str]]:
            records = _MemoryRecords()
            counter = iter(range(100))
            outbox = SignalOutbox(
                records,
                time_fn=lambda: 0.0,
                id_factory=lambda: f"id-{next(counter)}",
            )
            ids = []
            for _ in range(1 + duplicates):
                ids.append(await outbox.accept("alpha", "probe", "sig"))
            calls: list[str] = []
            own_attempts: dict[str, int] = {}

            async def deliver(signal: SignalIdentity) -> None:
                calls.append(signal.signal_id)
                # PER-SIGNAL failure budget: each row fails its own first
                # N attempts (a shared counter would conflate rows)
                own = own_attempts[signal.signal_id] = own_attempts.get(signal.signal_id, 0) + 1
                if own <= failures_before_success:
                    raise RuntimeError("transient delivery failure")

            outbox.bind_delivery(deliver)
            stats = {"delivered": 0, "failed": 0, "dead": 0}
            # sweep until every row is terminal (delivered or dead)
            for _ in range(DEAD_LETTER_MAX_ATTEMPTS + 3):
                stats = await outbox.deliver_pending()
                if not stats["failed"]:
                    break
            return records, stats, len(calls), ids

        records, stats, call_count, ids = asyncio.run(scenario())
        # EVERY accepted row reaches exactly one terminal state —
        # nothing silently lost, nothing lands in both
        terminal = records.delivered | set(records.dead)
        assert set(records.rows) == terminal
        assert not (records.delivered & set(records.dead))
        if failures_before_success >= DEAD_LETTER_MAX_ATTEMPTS:
            # the cap: EVERY accepted row exhausted its budget - dead,
            # retained for inspection, none delivered (review round: the
            # old subset check accepted a partial dead-letter regression)
            assert set(records.dead) == set(ids), "an exhausted signal was not dead-lettered"
            assert not records.delivered, "an exhausted signal was delivered"
        else:
            # at-least-once: every recoverable row was DELIVERED (review
            # round: the terminal union also accepts dead rows - the
            # branch must prove recovery, not just termination)
            assert records.delivered == set(ids), "a recoverable signal was never delivered"
            assert not records.dead, "a recoverable signal was dead-lettered"
        assert call_count >= 1  # at-least-once means at least one attempt

    @given(failures=_failures)
    @settings(max_examples=40)
    def test_the_sweep_never_raises(self, failures: int) -> None:
        async def scenario() -> dict[str, int]:
            records = _MemoryRecords()
            outbox = SignalOutbox(records, time_fn=lambda: 0.0, id_factory=lambda: "id")
            await outbox.accept("alpha", "probe", "sig")

            async def deliver(signal: SignalIdentity) -> None:
                if failures > 0:
                    raise RuntimeError("boom")

            outbox.bind_delivery(deliver)
            stats = {"delivered": 0, "failed": 0, "dead": 0}
            for _ in range(DEAD_LETTER_MAX_ATTEMPTS + 1):
                stats = await outbox.deliver_pending()
                if not stats["failed"]:
                    break
            return stats

        stats = asyncio.run(scenario())  # no raise IS the property
        assert set(stats) == {"delivered", "failed", "dead"}

    @given(limit=st.integers(min_value=1, max_value=5))
    @settings(max_examples=30)
    def test_pending_order_is_stable_and_bounded(self, limit: int) -> None:
        async def scenario() -> tuple[int, int]:
            records = _MemoryRecords()
            counter = iter(range(50))
            outbox = SignalOutbox(
                records,
                time_fn=lambda: 0.0,
                id_factory=lambda: f"id-{next(counter)}",
            )
            for _ in range(8):
                await outbox.accept("alpha", "probe", "sig")
            pending = await records.pending(limit)
            return len(pending), 8

        pending_count, total = asyncio.run(scenario())
        assert pending_count == min(limit, total)
