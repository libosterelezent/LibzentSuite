"""Unit tests for adapters.simulator.client.SimClient (offline, synthetic)."""

from __future__ import annotations

import unittest
from typing import Any

from libzentsuite.adapters.base import DiscordMessage
from libzentsuite.adapters.simulator import client as client_module
from libzentsuite.adapters.simulator.client import (
    LATENCY_MAX_MS,
    LATENCY_MIN_MS,
    SimClient,
)
from libzentsuite.adapters.simulator.world import (
    SYNTHETIC_ALPHA_ID,
    SYNTHETIC_BETA_ID,
    SYNTHETIC_BOT_ID,
    SYNTHETIC_GUILD_CHANNEL,
    SYNTHETIC_OWNER_ID,
    SimWorld,
)
from libzentsuite.core.errors import AccessDenied, ServerRateLimit, TargetGone


def _world() -> SimWorld:
    world = SimWorld()
    world.add_user(SYNTHETIC_OWNER_ID, "owner")
    world.add_user(SYNTHETIC_ALPHA_ID, "alpha")
    world.add_user(SYNTHETIC_BETA_ID, "beta")
    world.add_user(SYNTHETIC_BOT_ID, "bot")
    world.add_channel(SYNTHETIC_GUILD_CHANNEL, "guild-channel")
    return world


async def _connected(world: SimWorld, user_id: int, **kwargs: Any) -> SimClient:
    """A client that already joined the world."""
    client = SimClient(world, user_id, **kwargs)
    await client.connect()
    return client


class TestLifecycle(unittest.IsolatedAsyncioTestCase):
    """connect/disconnect idempotence and the unexpected-drop path."""

    async def test_connect_disconnect_idempotent(self) -> None:
        world = _world()
        client = SimClient(world, SYNTHETIC_ALPHA_ID)
        await client.connect()
        await client.connect()  # second connect must not double-subscribe
        self.assertEqual(world.subscribers.count(client), 1)
        self.assertTrue(client.connected)

        await client.disconnect()
        await client.disconnect()  # second disconnect stays quiet
        self.assertFalse(client.connected)
        self.assertNotIn(client, world.subscribers)
        self.assertEqual(world.subscribers.count(client), 0)

    async def test_drop_fires_on_disconnect_once(self) -> None:
        world = _world()
        client = await _connected(world, SYNTHETIC_ALPHA_ID)
        reasons: list[str] = []
        client.on_disconnect = reasons.append
        client.drop("simulated network drop")
        self.assertEqual(reasons, ["simulated network drop"])
        self.assertFalse(client.connected)
        client.drop("again")  # already offline: no second callback
        self.assertEqual(reasons, ["simulated network drop"])

    async def test_receive_skips_own_messages(self) -> None:
        world = _world()
        client = await _connected(world, SYNTHETIC_ALPHA_ID)
        seen: list[DiscordMessage] = []
        client.on_message = seen.append
        world.deliver(SYNTHETIC_GUILD_CHANNEL, SYNTHETIC_ALPHA_ID, "mine")
        world.deliver(SYNTHETIC_GUILD_CHANNEL, SYNTHETIC_OWNER_ID, "theirs")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].content, "theirs")
        self.assertIsInstance(seen[0], DiscordMessage)

    async def test_fail_connect_mode_raises(self) -> None:
        world = _world()
        client = SimClient(world, SYNTHETIC_ALPHA_ID, fail_connect=True)
        with self.assertRaises(ConnectionError):
            await client.connect()
        self.assertFalse(client.connected)


class TestSends(unittest.IsolatedAsyncioTestCase):
    """All send paths: offline, 429, vanished channel, success."""

    async def test_send_while_not_connected_raises(self) -> None:
        world = _world()
        client = SimClient(world, SYNTHETIC_ALPHA_ID)  # never connected
        with self.assertRaises(ConnectionError):
            await client.send_message(SYNTHETIC_GUILD_CHANNEL, "hi")
        with self.assertRaises(ConnectionError):
            await client.send_dm(SYNTHETIC_OWNER_ID, "hi")

    async def test_connection_guard_beats_channel_guard(self) -> None:
        """Live parity: a disconnected client classifies as ConnectionError
        even when the target channel is ALSO gone (the sim used to check
        the channel first, so retry-classification tests lied)."""
        world = _world()
        client = SimClient(world, SYNTHETIC_ALPHA_ID)  # never connected
        client.delete_channel(SYNTHETIC_GUILD_CHANNEL)
        with self.assertRaises(ConnectionError):
            await client.send_message(SYNTHETIC_GUILD_CHANNEL, "ghost")
        with self.assertRaises(ConnectionError):
            await client.send_dm(SYNTHETIC_BOT_ID, "ghost-dm")
        # the offline dm guard runs before any channel resolution, so the
        # attempt must not even create the pair's DM channel
        pair = (SYNTHETIC_ALPHA_ID, SYNTHETIC_BOT_ID)
        self.assertNotIn(pair, world._dm_pairs)

    async def test_offline_send_does_not_consume_one_shot_limit(self) -> None:
        world = _world()
        client = SimClient(world, SYNTHETIC_ALPHA_ID)  # never connected
        world.server_limit_next(channel_id=SYNTHETIC_GUILD_CHANNEL, retry_after=0.5)
        with self.assertRaises(ConnectionError):
            await client.send_message(SYNTHETIC_GUILD_CHANNEL, "offline")
        self.assertEqual(world.blocked_sends, [])  # 429 armed for a live send
        client2 = await _connected(world, SYNTHETIC_ALPHA_ID)
        with self.assertRaises(ServerRateLimit):
            await client2.send_message(SYNTHETIC_GUILD_CHANNEL, "now live")

    async def test_pending_server_limit_raises_then_consumed(self) -> None:
        world = _world()
        client = await _connected(world, SYNTHETIC_ALPHA_ID)
        world.server_limit_next(channel_id=SYNTHETIC_GUILD_CHANNEL, retry_after=0.7, global_=True)
        with self.assertRaises(ServerRateLimit) as caught:
            await client.send_message(SYNTHETIC_GUILD_CHANNEL, "blocked")
        self.assertEqual(caught.exception.retry_after, 0.7)
        self.assertTrue(caught.exception.global_)
        # one-shot: the same send now goes through
        sent = await client.send_message(SYNTHETIC_GUILD_CHANNEL, "through")
        self.assertEqual(sent.content, "through")
        self.assertEqual(world.messages_of(SYNTHETIC_GUILD_CHANNEL)[-1], "through")

    async def test_send_to_vanished_channel_raises_target_gone(self) -> None:
        world = _world()
        client = await _connected(world, SYNTHETIC_ALPHA_ID)
        client.delete_channel(SYNTHETIC_GUILD_CHANNEL)
        with self.assertRaises(TargetGone) as caught:
            await client.send_message(SYNTHETIC_GUILD_CHANNEL, "ghost")
        self.assertIn("vanished", str(caught.exception.reason))
        # DM path: a deleted DM channel is equally gone (and the deliberate
        # resurrection divergence is logged loudly by the world)
        dm = world.dm_channel_for(SYNTHETIC_ALPHA_ID, SYNTHETIC_BOT_ID)
        with self.assertLogs("libzent.simulator", level="WARNING"):
            world.channel_gone(dm)
        with self.assertRaises(TargetGone):
            await client.send_dm(SYNTHETIC_BOT_ID, "ghost-dm")

    async def test_vanished_dm_channel_does_not_consume_one_shot_limit(self) -> None:
        world = _world()
        client = await _connected(world, SYNTHETIC_ALPHA_ID)
        dm = world.dm_channel_for(SYNTHETIC_ALPHA_ID, SYNTHETIC_BOT_ID)
        world.server_limit_next(channel_id=dm, retry_after=0.4)
        with self.assertLogs("libzent.simulator", level="WARNING"):
            world.channel_gone(dm)
        with self.assertRaises(TargetGone):
            await client.send_dm(SYNTHETIC_BOT_ID, "ghost-dm")
        self.assertEqual(world.blocked_sends, [])  # 429 not spent on a dead send
        world.add_channel(dm, "dm-restored", dm=True)
        with self.assertRaises(ServerRateLimit):  # still armed for a live send
            await client.send_message(dm, "later")

    async def test_armed_limit_with_live_channel_fires_on_send_dm(self) -> None:
        """Reverse of the ordering guard: channel exists, 429 armed on it ->
        ServerRateLimit fires (channel-first must not starve the 429)."""
        world = _world()
        client = await _connected(world, SYNTHETIC_ALPHA_ID)
        dm = world.dm_channel_for(SYNTHETIC_ALPHA_ID, SYNTHETIC_BOT_ID)
        self.assertTrue(world.channel_exists(dm))  # channel fine...
        world.server_limit_next(channel_id=dm, retry_after=0.6, global_=False)
        with self.assertRaises(ServerRateLimit) as caught:  # ...429 fires
            await client.send_dm(SYNTHETIC_BOT_ID, "blocked-dm")
        self.assertEqual(caught.exception.retry_after, 0.6)
        self.assertFalse(caught.exception.global_)
        self.assertEqual(len(world.blocked_sends), 1)  # recorded with evidence
        self.assertEqual(world.blocked_sends[0]["channel_id"], dm)
        self.assertEqual(world.messages_of(dm), [])  # nothing leaked through
        sent = await client.send_dm(SYNTHETIC_BOT_ID, "after")  # one-shot
        self.assertEqual(sent.content, "after")

    async def test_armed_limit_with_live_channel_fires_on_send_message(self) -> None:
        world = _world()
        client = await _connected(world, SYNTHETIC_ALPHA_ID)
        world.server_limit_next(channel_id=SYNTHETIC_GUILD_CHANNEL, retry_after=0.5)
        with self.assertRaises(ServerRateLimit):
            await client.send_message(SYNTHETIC_GUILD_CHANNEL, "blocked")
        self.assertEqual(len(world.blocked_sends), 1)
        await client.send_message(SYNTHETIC_GUILD_CHANNEL, "through")

    async def test_send_message_success_shape(self) -> None:
        world = _world()
        client = await _connected(world, SYNTHETIC_ALPHA_ID)
        sent = await client.send_message(SYNTHETIC_GUILD_CHANNEL, "payload")
        self.assertIsInstance(sent, DiscordMessage)
        self.assertEqual(sent.channel_id, SYNTHETIC_GUILD_CHANNEL)
        self.assertEqual(sent.author_id, SYNTHETIC_ALPHA_ID)
        self.assertEqual(sent.content, "payload")
        self.assertFalse(sent.dm)

    async def test_send_dm_success_shape(self) -> None:
        world = _world()
        client = await _connected(world, SYNTHETIC_ALPHA_ID)
        sent = await client.send_dm(SYNTHETIC_BOT_ID, "psst")
        self.assertTrue(sent.dm)
        expected_channel = world.dm_channel_for(SYNTHETIC_ALPHA_ID, SYNTHETIC_BOT_ID)
        self.assertEqual(sent.channel_id, expected_channel)
        self.assertIn("psst", world.messages_of(expected_channel))


class TestDmAndUsers(unittest.IsolatedAsyncioTestCase):
    """open_dm symmetry and fetch_user lookups."""

    async def test_open_dm_symmetric_between_clients(self) -> None:
        world = _world()
        alpha = await _connected(world, SYNTHETIC_ALPHA_ID)
        bot_client = await _connected(world, SYNTHETIC_BOT_ID)
        from_alpha = await alpha.open_dm(SYNTHETIC_BOT_ID)
        from_bot = await bot_client.open_dm(SYNTHETIC_ALPHA_ID)
        self.assertEqual(from_alpha, from_bot)

    async def test_offline_typing_and_open_dm_raise(self) -> None:
        """Live parity: a disconnected client raises ConnectionError from
        typing/open_dm (no phantom REST-touch evidence is recorded)."""
        world = _world()
        client = SimClient(world, SYNTHETIC_ALPHA_ID)  # never connected
        with self.assertRaises(ConnectionError):
            await client.send_typing(SYNTHETIC_GUILD_CHANNEL)
        with self.assertRaises(ConnectionError):
            await client.open_dm(SYNTHETIC_BOT_ID)
        self.assertEqual(client.typing_calls, [])
        self.assertEqual(client.open_dm_calls, [])
        pair = (SYNTHETIC_ALPHA_ID, SYNTHETIC_BOT_ID)
        self.assertNotIn(pair, world._dm_pairs)  # no DM channel resolved

    async def test_typing_skips_unknown_channel_like_live(self) -> None:
        """Live skips unknown channels silently (never fetches to type)."""
        world = _world()
        client = await _connected(world, SYNTHETIC_ALPHA_ID)
        await client.send_typing(424242)  # unknown channel: quiet no-op
        self.assertEqual(client.typing_calls, [])
        await client.send_typing(SYNTHETIC_GUILD_CHANNEL)
        self.assertEqual(len(client.typing_calls), 1)

    async def test_fetch_user_known_and_unknown(self) -> None:
        world = _world()
        client = await _connected(world, SYNTHETIC_ALPHA_ID)
        user = await client.fetch_user(SYNTHETIC_OWNER_ID)
        assert user is not None
        self.assertEqual(user.id, SYNTHETIC_OWNER_ID)
        self.assertEqual(user.name, "owner")
        self.assertIsNone(await client.fetch_user(123456789))


class TestSnapshotAndLatency(unittest.IsolatedAsyncioTestCase):
    """cached_snapshot (DM filtering!) and the synthetic latency."""

    async def test_snapshot_unavailable_before_connect(self) -> None:
        world = _world()
        client = SimClient(world, SYNTHETIC_ALPHA_ID)
        self.assertEqual(client.cached_snapshot(), {"available": False})

    async def test_snapshot_filters_dms_to_this_account(self) -> None:
        world = _world()
        alpha = await _connected(world, SYNTHETIC_ALPHA_ID)
        await _connected(world, SYNTHETIC_BETA_ID)  # the other account
        alpha_dm = world.dm_channel_for(SYNTHETIC_ALPHA_ID, SYNTHETIC_BOT_ID)
        beta_dm = world.dm_channel_for(SYNTHETIC_BETA_ID, SYNTHETIC_BOT_ID)

        snapshot = alpha.cached_snapshot()
        self.assertTrue(snapshot["available"])
        self.assertEqual(snapshot["user"]["id"], SYNTHETIC_ALPHA_ID)
        dm_ids = [entry["id"] for entry in snapshot["dm_channels"]]
        self.assertIn(alpha_dm, dm_ids)  # own DM visible...
        self.assertNotIn(beta_dm, dm_ids)  # ...foreign DM filtered out
        guild_channel_ids = [
            channel["id"] for guild in snapshot["guilds"] for channel in guild["channels"]
        ]
        self.assertIn(SYNTHETIC_GUILD_CHANNEL, guild_channel_ids)
        self.assertNotIn(alpha_dm, guild_channel_ids)
        recipient = next(
            entry["recipient"] for entry in snapshot["dm_channels"] if entry["id"] == alpha_dm
        )
        self.assertEqual(recipient, SYNTHETIC_BOT_ID)

    async def test_snapshot_dm_entries_match_live_contract(self) -> None:
        """DM entries carry EXACTLY {id, recipient} — the sim-only "name"
        key was shape drift against the live adapter's snapshot."""
        world = _world()
        alpha = await _connected(world, SYNTHETIC_ALPHA_ID)
        world.dm_channel_for(SYNTHETIC_ALPHA_ID, SYNTHETIC_BOT_ID)
        for entry in alpha.cached_snapshot()["dm_channels"]:
            self.assertEqual(sorted(entry), ["id", "recipient"])

    async def test_snapshot_stops_listing_deleted_channel(self) -> None:
        world = _world()
        client = await _connected(world, SYNTHETIC_ALPHA_ID)
        self.assertTrue(client.delete_channel(SYNTHETIC_GUILD_CHANNEL))
        snapshot = client.cached_snapshot()
        listed = [channel["id"] for guild in snapshot["guilds"] for channel in guild["channels"]]
        self.assertNotIn(SYNTHETIC_GUILD_CHANNEL, listed)

    async def test_latency_deterministic_and_in_band(self) -> None:
        world = _world()
        pinned = SimClient(world, SYNTHETIC_ALPHA_ID, seed=42)
        first, second = pinned.latency_ms, pinned.latency_ms
        self.assertTrue(LATENCY_MIN_MS <= first <= LATENCY_MAX_MS, first)
        self.assertTrue(LATENCY_MIN_MS <= second <= LATENCY_MAX_MS, second)
        replay = SimClient(world, SYNTHETIC_ALPHA_ID, seed=42)
        self.assertEqual(replay.latency_ms, first)  # same seed, same sequence
        snapshot = (await _connected(world, SYNTHETIC_ALPHA_ID)).cached_snapshot()
        self.assertTrue(LATENCY_MIN_MS <= snapshot["latency_ms"] <= LATENCY_MAX_MS)

    async def test_latency_band_constants_sane(self) -> None:
        self.assertLess(client_module.LATENCY_MIN_MS, client_module.LATENCY_MAX_MS)


class TestReads(unittest.IsolatedAsyncioTestCase):
    """Track A read surface: pagination parity, pins, search, guards."""

    async def _seeded(self) -> tuple[SimWorld, SimClient, list[Any]]:
        world = _world()
        client = SimClient(world, SYNTHETIC_ALPHA_ID)
        await client.connect()
        sent = [
            world.deliver(SYNTHETIC_GUILD_CHANNEL, SYNTHETIC_BOT_ID, text)
            for text in ("one", "two", "three")
        ]
        return world, client, sent

    async def test_history_default_is_newest_first(self) -> None:
        _, client, _ = await self._seeded()
        rows = await client.channel_history(SYNTHETIC_GUILD_CHANNEL, 10)
        self.assertEqual([r.content for r in rows], ["three", "two", "one"])

    async def test_history_limit_takes_newest_window(self) -> None:
        _, client, _ = await self._seeded()
        rows = await client.channel_history(SYNTHETIC_GUILD_CHANNEL, 2)
        self.assertEqual([r.content for r in rows], ["three", "two"])

    async def test_history_before_is_exclusive(self) -> None:
        _, client, sent = await self._seeded()
        rows = await client.channel_history(SYNTHETIC_GUILD_CHANNEL, 10, before=sent[1].id)
        self.assertEqual([r.content for r in rows], ["one"])

    async def test_history_after_pages_forward_oldest_first(self) -> None:
        """Live parity: the library flips to oldest-first when an ``after``
        cursor is given (its ``oldest_first`` default)."""
        _, client, sent = await self._seeded()
        rows = await client.channel_history(SYNTHETIC_GUILD_CHANNEL, 10, after=sent[0].id)
        self.assertEqual([r.content for r in rows], ["two", "three"])

    async def test_history_returns_rich_dto(self) -> None:
        _, client, _ = await self._seeded()
        rows = await client.channel_history(SYNTHETIC_GUILD_CHANNEL, 10)
        dto = rows[0]
        self.assertIsInstance(dto, DiscordMessage)
        self.assertEqual(dto.author_id, SYNTHETIC_BOT_ID)
        self.assertEqual(dto.channel_id, SYNTHETIC_GUILD_CHANNEL)
        self.assertEqual(dto.content, "three")

    async def test_reads_offline_raise_connection_error(self) -> None:
        """Live parity: the real adapter resolves the session before any
        read, so an offline client raises instead of answering world state."""
        world = _world()
        client = SimClient(world, SYNTHETIC_ALPHA_ID)  # never connected
        with self.assertRaises(ConnectionError):
            await client.channel_history(SYNTHETIC_GUILD_CHANNEL, 10)
        with self.assertRaises(ConnectionError):
            await client.channel_pins(SYNTHETIC_GUILD_CHANNEL)
        with self.assertRaises(ConnectionError):
            await client.search_messages("x", channel_id=SYNTHETIC_GUILD_CHANNEL)

    async def test_reads_vanished_channel_raise_target_gone(self) -> None:
        world, client, _ = await self._seeded()
        world.channel_gone(SYNTHETIC_GUILD_CHANNEL)
        with self.assertRaises(TargetGone):
            await client.channel_history(SYNTHETIC_GUILD_CHANNEL, 10)
        with self.assertRaises(TargetGone):
            await client.channel_pins(SYNTHETIC_GUILD_CHANNEL)
        with self.assertRaises(TargetGone):
            await client.search_messages("x", channel_id=SYNTHETIC_GUILD_CHANNEL)

    async def test_pins_newest_pinned_first(self) -> None:
        world, client, sent = await self._seeded()
        world.pin(SYNTHETIC_GUILD_CHANNEL, sent[0].id)
        world.pin(SYNTHETIC_GUILD_CHANNEL, sent[1].id)
        rows = await client.channel_pins(SYNTHETIC_GUILD_CHANNEL)
        self.assertEqual([r.id for r in rows], [sent[1].id, sent[0].id])

    async def test_pins_empty_when_none_pinned(self) -> None:
        _, client, _ = await self._seeded()
        self.assertEqual(await client.channel_pins(SYNTHETIC_GUILD_CHANNEL), [])

    async def test_unpin_removes_pin(self) -> None:
        world, client, sent = await self._seeded()
        world.pin(SYNTHETIC_GUILD_CHANNEL, sent[0].id)
        world.unpin(SYNTHETIC_GUILD_CHANNEL, sent[0].id)
        self.assertEqual(await client.channel_pins(SYNTHETIC_GUILD_CHANNEL), [])

    async def test_search_channel_scope_content_match_newest_first(self) -> None:
        world, client, _ = await self._seeded()
        world.deliver(SYNTHETIC_GUILD_CHANNEL, SYNTHETIC_ALPHA_ID, "snake karma")
        world.deliver(SYNTHETIC_GUILD_CHANNEL, SYNTHETIC_ALPHA_ID, "plain text")
        rows = await client.search_messages("karma", channel_id=SYNTHETIC_GUILD_CHANNEL)
        self.assertEqual([r.content for r in rows], ["snake karma"])

    async def test_search_author_filter_and_limit(self) -> None:
        world, client, _ = await self._seeded()
        for i in range(4):
            world.deliver(SYNTHETIC_GUILD_CHANNEL, SYNTHETIC_BOT_ID, f"karma {i}")
            world.deliver(SYNTHETIC_GUILD_CHANNEL, SYNTHETIC_ALPHA_ID, f"karma {i}")
        rows = await client.search_messages(
            "karma", channel_id=SYNTHETIC_GUILD_CHANNEL, limit=2, author_id=SYNTHETIC_BOT_ID
        )
        self.assertEqual([r.author_id for r in rows], [SYNTHETIC_BOT_ID, SYNTHETIC_BOT_ID])
        self.assertEqual([r.content for r in rows], ["karma 3", "karma 2"])

    async def test_search_guild_scope_scans_non_dm_channels(self) -> None:
        world, client, _ = await self._seeded()
        world.add_channel(777001, "second")
        world.deliver(777001, SYNTHETIC_BOT_ID, "karma elsewhere")
        dm = world.dm_channel_for(SYNTHETIC_ALPHA_ID, SYNTHETIC_BOT_ID)
        world.deliver(dm, SYNTHETIC_BOT_ID, "karma secret", dm=True)
        rows = await client.search_messages("karma", guild_id=1)
        self.assertEqual([r.content for r in rows], ["karma elsewhere"])

    async def test_search_scope_validation(self) -> None:
        _, client, _ = await self._seeded()
        with self.assertRaises(ValueError):
            await client.search_messages("karma")
        with self.assertRaises(ValueError):
            await client.search_messages("karma", channel_id=1, guild_id=2)

    async def test_history_limit_zero_returns_empty(self) -> None:
        """Review round: ``messages[-0:]`` slices the whole history — a
        zero limit must answer nothing, like the library's retrieve<1."""
        _, client, _ = await self._seeded()
        self.assertEqual(await client.channel_history(SYNTHETIC_GUILD_CHANNEL, 0), [])

    async def test_history_before_and_after_both_apply(self) -> None:
        """Review round: both cursors bound the window (the library's
        after-strategy applies its before-predicate too)."""
        world = _world()
        client = SimClient(world, SYNTHETIC_ALPHA_ID)
        await client.connect()
        sent = [
            world.deliver(SYNTHETIC_GUILD_CHANNEL, SYNTHETIC_BOT_ID, text)
            for text in ("one", "two", "three", "four")
        ]
        rows = await client.channel_history(
            SYNTHETIC_GUILD_CHANNEL, 10, after=sent[0].id, before=sent[3].id
        )
        self.assertEqual([r.content for r in rows], ["two", "three"])

    async def test_reads_of_foreign_dm_raise_target_gone(self) -> None:
        """Review round (isolation): a foreign DM pair is invisible live
        (never in the account's cache), so the sim must refuse it too."""
        world, client, _ = await self._seeded()
        dm = world.dm_channel_for(SYNTHETIC_BOT_ID, SYNTHETIC_BETA_ID)  # pair without alpha
        world.deliver(dm, SYNTHETIC_BOT_ID, "secret", dm=True)
        with self.assertRaises(TargetGone):
            await client.channel_history(dm, 10)
        with self.assertRaises(TargetGone):
            await client.channel_pins(dm)
        with self.assertRaises(TargetGone):
            await client.search_messages("secret", channel_id=dm)

    async def test_reads_of_own_dm_are_allowed(self) -> None:
        """Positive side of the isolation guard: the account's own pair
        stays readable."""
        world, client, _ = await self._seeded()
        dm = world.dm_channel_for(SYNTHETIC_ALPHA_ID, SYNTHETIC_BOT_ID)
        world.deliver(dm, SYNTHETIC_BOT_ID, "psst", dm=True)
        rows = await client.channel_history(dm, 10)
        self.assertEqual([r.content for r in rows], ["psst"])

    async def test_search_nonpositive_limit_returns_empty(self) -> None:
        """Review round: a negative slice drops matches from the END — the
        library answers nothing for a nonpositive limit."""
        world, client, _ = await self._seeded()
        world.deliver(SYNTHETIC_GUILD_CHANNEL, SYNTHETIC_BOT_ID, "karma hit")
        self.assertEqual(await client.search_messages("karma", channel_id=SYNTHETIC_GUILD_CHANNEL, limit=0), [])
        self.assertEqual(await client.search_messages("karma", channel_id=SYNTHETIC_GUILD_CHANNEL, limit=-1), [])


class TestMessageLifecycle(unittest.IsolatedAsyncioTestCase):
    """Track A message lifecycle: edit/delete/reply/forward, acks, unreact.

    Named apart from the module's connection ``TestLifecycle`` — a
    duplicate class name would shadow it and silently drop its tests
    from discovery (review round finding).
    """

    async def _seeded(self) -> tuple[SimWorld, SimClient, list[Any]]:
        world = _world()
        client = SimClient(world, SYNTHETIC_ALPHA_ID)
        await client.connect()
        sent = [
            world.deliver(SYNTHETIC_GUILD_CHANNEL, SYNTHETIC_BOT_ID, text)
            for text in ("one", "two")
        ]
        return world, client, sent

    async def test_edit_rewrites_and_returns_shape(self) -> None:
        world, client, _ = await self._seeded()
        own = world.deliver(SYNTHETIC_GUILD_CHANNEL, SYNTHETIC_ALPHA_ID, "mine")
        dto = await client.edit_message(SYNTHETIC_GUILD_CHANNEL, own.id, "edited")
        self.assertIsInstance(dto, DiscordMessage)
        self.assertEqual(dto.content, "edited")
        self.assertEqual(world.history[SYNTHETIC_GUILD_CHANNEL][-1].content, "edited")

    async def test_delete_removes_message(self) -> None:
        world, client, _ = await self._seeded()
        own = world.deliver(SYNTHETIC_GUILD_CHANNEL, SYNTHETIC_ALPHA_ID, "mine")
        await client.delete_message(SYNTHETIC_GUILD_CHANNEL, own.id)
        self.assertNotIn(own.id, [m.id for m in world.history[SYNTHETIC_GUILD_CHANNEL]])

    async def test_reply_references_target_in_same_channel(self) -> None:
        world, client, sent = await self._seeded()
        dto = await client.reply_message(SYNTHETIC_GUILD_CHANNEL, sent[0].id, "answer")
        reply = world.history[SYNTHETIC_GUILD_CHANNEL][-1]
        self.assertEqual(reply.reference_message_id, sent[0].id)
        self.assertEqual(reply.author_id, SYNTHETIC_ALPHA_ID)
        self.assertEqual(dto.id, reply.id)

    async def test_edit_and_delete_reject_foreign_authors(self) -> None:
        """Review round: live answers Forbidden (-> AccessDenied) for another
        author's message — the sim refuses the mutation, untouched state."""
        world, client, sent = await self._seeded()  # bot-authored
        with self.assertRaises(AccessDenied):
            await client.edit_message(SYNTHETIC_GUILD_CHANNEL, sent[0].id, "hijack")
        with self.assertRaises(AccessDenied):
            await client.delete_message(SYNTHETIC_GUILD_CHANNEL, sent[0].id)
        self.assertEqual(world.history[SYNTHETIC_GUILD_CHANNEL][0].content, "one")

    async def test_reply_consumes_queued_server_limit(self) -> None:
        """Review round: lifecycle sends consume the queued one-shot 429 like
        ordinary sends — the limit must not leak to a later message."""
        world, client, sent = await self._seeded()
        world.server_limit_next(channel_id=SYNTHETIC_GUILD_CHANNEL, retry_after=0.5)
        with self.assertRaises(ServerRateLimit):
            await client.reply_message(SYNTHETIC_GUILD_CHANNEL, sent[0].id, "answer")
        self.assertEqual(len(world.blocked_sends), 1)  # consumed by the reply
        dto = await client.reply_message(SYNTHETIC_GUILD_CHANNEL, sent[0].id, "answer")
        self.assertEqual(dto.content, "answer")  # the one-shot is spent

    async def test_reply_rejected_target_leaves_limit_pending(self) -> None:
        world, client, _ = await self._seeded()
        world.server_limit_next(channel_id=SYNTHETIC_GUILD_CHANNEL, retry_after=0.5)
        with self.assertRaises(TargetGone):  # validation fires before the limit
            await client.reply_message(SYNTHETIC_GUILD_CHANNEL, 424242, "answer")
        self.assertEqual(len(world.blocked_sends), 0)  # still armed

    async def test_forward_consumes_limit_on_delivery_channel(self) -> None:
        world, client, sent = await self._seeded()
        world.add_channel(777004, "relay")
        world.server_limit_next(channel_id=777004, retry_after=0.5)
        with self.assertRaises(ServerRateLimit):
            await client.forward_message(SYNTHETIC_GUILD_CHANNEL, sent[0].id, 777004)
        self.assertEqual(len(world.blocked_sends), 1)

    async def test_forward_copies_content_to_target_channel(self) -> None:
        world, client, sent = await self._seeded()
        world.add_channel(777002, "relay")
        dto = await client.forward_message(SYNTHETIC_GUILD_CHANNEL, sent[0].id, 777002)
        forwarded = world.history[777002][-1]
        self.assertEqual(forwarded.content, "one")
        self.assertEqual(dto.channel_id, 777002)

    async def test_forward_vanished_target_channel_raises_target_gone(self) -> None:
        _, client, sent = await self._seeded()
        with self.assertRaises(TargetGone):
            await client.forward_message(SYNTHETIC_GUILD_CHANNEL, sent[0].id, 990009)

    async def test_ack_message_records_read_state(self) -> None:
        _, client, sent = await self._seeded()
        await client.ack_message(SYNTHETIC_GUILD_CHANNEL, sent[0].id)
        self.assertEqual(client.acked, {SYNTHETIC_GUILD_CHANNEL: sent[0].id})

    async def test_ack_channel_takes_last_message(self) -> None:
        _, client, sent = await self._seeded()
        await client.ack_channel(SYNTHETIC_GUILD_CHANNEL)
        self.assertEqual(client.acked, {SYNTHETIC_GUILD_CHANNEL: sent[1].id})

    async def test_ack_channel_noop_on_empty_channel(self) -> None:
        world = _world()
        client = SimClient(world, SYNTHETIC_ALPHA_ID)
        await client.connect()
        await client.ack_channel(SYNTHETIC_GUILD_CHANNEL)
        self.assertEqual(client.acked, {})

    async def test_remove_reaction_clears_own_reaction(self) -> None:
        world, client, sent = await self._seeded()
        world.react(SYNTHETIC_ALPHA_ID, sent[0].id, "heart")
        self.assertEqual(world.history[SYNTHETIC_GUILD_CHANNEL][0].reactions[0].count, 1)
        await client.remove_reaction(SYNTHETIC_GUILD_CHANNEL, sent[0].id, "heart")
        self.assertEqual(world.history[SYNTHETIC_GUILD_CHANNEL][0].reactions, ())

    async def test_remove_reaction_preserves_foreign_reactions(self) -> None:
        """Review round: a removal may only consume its own owner's add —
        alpha cannot burn beta's reaction."""
        world, client, sent = await self._seeded()
        world.react(SYNTHETIC_BETA_ID, sent[0].id, "heart")  # beta's reaction
        await client.remove_reaction(SYNTHETIC_GUILD_CHANNEL, sent[0].id, "heart")
        self.assertEqual(world.history[SYNTHETIC_GUILD_CHANNEL][0].reactions[0].count, 1)
        world.react(SYNTHETIC_ALPHA_ID, sent[0].id, "heart")  # alpha joins (count 2)
        await client.remove_reaction(SYNTHETIC_GUILD_CHANNEL, sent[0].id, "heart")
        self.assertEqual(world.history[SYNTHETIC_GUILD_CHANNEL][0].reactions[0].count, 1)

    async def test_gone_message_raises_target_gone(self) -> None:
        _, client, _ = await self._seeded()
        with self.assertRaises(TargetGone):
            await client.delete_message(SYNTHETIC_GUILD_CHANNEL, 424242)
        with self.assertRaises(TargetGone):
            await client.edit_message(SYNTHETIC_GUILD_CHANNEL, 424242, "x")

    async def test_lifecycle_offline_raise_connection_error(self) -> None:
        world = _world()
        client = SimClient(world, SYNTHETIC_ALPHA_ID)  # never connected
        with self.assertRaises(ConnectionError):
            await client.delete_message(SYNTHETIC_GUILD_CHANNEL, 1)
        with self.assertRaises(ConnectionError):
            await client.ack_channel(SYNTHETIC_GUILD_CHANNEL)
        with self.assertRaises(ConnectionError):
            await client.fetch_user_profile(SYNTHETIC_BOT_ID)

    async def test_lifecycle_vanished_channel_raises_target_gone(self) -> None:
        world, client, _ = await self._seeded()
        world.channel_gone(SYNTHETIC_GUILD_CHANNEL)
        with self.assertRaises(TargetGone):
            await client.reply_message(SYNTHETIC_GUILD_CHANNEL, 1, "x")

    async def test_profile_known_and_unknown_user(self) -> None:
        _, client, _ = await self._seeded()
        profile = await client.fetch_user_profile(SYNTHETIC_BOT_ID)
        assert profile is not None
        self.assertEqual(profile.user.id, SYNTHETIC_BOT_ID)
        self.assertEqual(profile.user.name, "bot")
        self.assertIsNone(await client.fetch_user_profile(424242))

    async def test_mutual_friends_from_seeded_graph(self) -> None:
        world, client, _ = await self._seeded()
        world.friendships[SYNTHETIC_BOT_ID] = [SYNTHETIC_ALPHA_ID]
        friends = await client.mutual_friends(SYNTHETIC_BOT_ID)
        self.assertEqual([f.id for f in (friends or [])], [SYNTHETIC_ALPHA_ID])
        self.assertIsNone(await client.mutual_friends(424242))

    async def test_reply_dto_carries_reference(self) -> None:
        """Review round: lifecycle returns carry the rich projection — a
        reply's DTO keeps the reference, like the live adapter's."""
        _, client, sent = await self._seeded()
        dto = await client.reply_message(SYNTHETIC_GUILD_CHANNEL, sent[0].id, "answer")
        assert dto.reference is not None
        self.assertEqual(dto.reference.message_id, sent[0].id)

    async def test_lifecycle_of_foreign_dm_raises_target_gone(self) -> None:
        """Review round (isolation): lifecycle verbs refuse a foreign DM
        pair, and forwards refuse a foreign DM destination."""
        world, client, sent = await self._seeded()
        dm = world.dm_channel_for(SYNTHETIC_BOT_ID, SYNTHETIC_BETA_ID)
        foreign = world.deliver(dm, SYNTHETIC_BOT_ID, "secret", dm=True)
        with self.assertRaises(TargetGone):
            await client.edit_message(dm, foreign.id, "x")
        with self.assertRaises(TargetGone):
            await client.ack_message(dm, foreign.id)
        with self.assertRaises(TargetGone):
            await client.forward_message(SYNTHETIC_GUILD_CHANNEL, sent[0].id, dm)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
