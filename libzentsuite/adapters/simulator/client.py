"""SimClient — the simulated half of the adapter boundary (ported from the
audited ``core/simulator.py`` FakeClient, adapted to adapters.base).

One SimClient simulates ONE logged-in account living inside a
:class:`adapters.simulator.world.SimWorld`. It implements the full
:class:`adapters.base.DiscordClient` protocol so the account manager,
scheduler and plugins cannot tell it apart from the real client.

Behaviour highlights (audit-proven unless noted):
  * connect/disconnect are idempotent — no duplicate world subscriptions,
  * ``drop(reason)`` simulates an UNEXPECTED loss and fires on_disconnect,
  * ``send_message``/``send_dm`` mirror the real error contract:
    ConnectionError when offline, :class:`core.errors.ServerRateLimit` for a
    queued one-shot 429 (world-owned queue), :class:`core.errors.TargetGone`
    for a vanished channel,
  * ``cached_snapshot`` filters DM channels to pairs involving THIS account
    (audit fix: the world-level view used to leak other accounts' DMs),
  * ``latency_ms`` is synthetic but deterministic per client (seedable).
"""

from __future__ import annotations

import random
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from libzentsuite.adapters.base import DiscordMessage
from libzentsuite.adapters.simulator.world import SimWorld, WorldMessage, to_discord_message
from libzentsuite.core.errors import AccessDenied, ServerRateLimit, TargetGone

if TYPE_CHECKING:
    from collections.abc import Callable

#: synthetic latency band (milliseconds) — heartbeat stand-in
LATENCY_MIN_MS = 40.0
LATENCY_MAX_MS = 90.0


class SimClient:
    """DiscordClient protocol implementation over a SimWorld (per account)."""

    def __init__(
        self,
        world: SimWorld,
        user_id: int,
        *,
        seed: int | None = None,
        fail_connect: bool = False,
    ) -> None:
        """Bind the client to a world as one user.

        Args:
            world: the shared simulated Discord world.
            user_id: synthetic user id this client logs in as.
            seed: deterministic seed for the synthetic latency sequence
                (tests pin it; None uses OS entropy).
            fail_connect: when True, connect() always raises ConnectionError
                (failure-path testing of the account supervisor).
        """
        self._world = world
        self.user_id = user_id
        self.on_message: Callable[[DiscordMessage], None] | None = None
        self.on_disconnect: Callable[[str], None] | None = None
        self.on_reaction: Callable[..., None] | None = None
        self.on_message_edit: Callable[[DiscordMessage], None] | None = None
        self.on_message_delete: Callable[..., None] | None = None
        self.connected = False
        self.fail_connect = fail_connect
        self._rng = random.Random(seed)
        #: typing indicators fired (observable for anti-flag tests)
        self.typing_calls: list[tuple[int, float]] = []
        #: REST-touching DM opens (observable for API-trim tests)
        self.open_dm_calls: list[int] = []
        #: button clicks performed (observable for capability tests)
        self.button_clicks: list[tuple[int, str]] = []
        #: per-account read state (channel_id -> last acked message id;
        # observable for read-state realism tests)
        self.acked: dict[int, int] = {}

    # -------------------------------------------------------------- lifecycle
    async def connect(self) -> None:
        """Subscribe to the world (idempotent — no duplicate subscriptions).

        Raises ConnectionError in fail_connect mode (simulated bad start).
        """
        if self.fail_connect:
            raise ConnectionError(
                f"simulated connect failure for user {self.user_id} (fail_connect=True)"
            )
        if self.connected:  # AUDIT FIX: idempotent — no duplicate subscriptions
            return
        self._world.subscribers.append(self)
        self.connected = True

    async def disconnect(self) -> None:
        """Unsubscribe from the world (idempotent, never fires callbacks)."""
        if self in self._world.subscribers:
            self._world.subscribers.remove(self)
        self.connected = False

    def drop(self, reason: str = "simulated network drop") -> None:
        """Simulate an UNEXPECTED connection loss (fires on_disconnect)."""
        if not self.connected:
            return
        if self in self._world.subscribers:
            self._world.subscribers.remove(self)
        self.connected = False
        if self.on_disconnect is not None:
            self.on_disconnect(reason)

    def delete_channel(self, channel_id: int) -> bool:
        """Simulate a channel deletion (delegates to the world)."""
        return self._world.channel_gone(channel_id)

    # -------------------------------------------------------------- messaging
    def _guard_connection(self) -> None:
        """Raise ConnectionError when offline — checked FIRST.

        GUARD ORDER (audit round 3 fix, live parity): the live adapter's
        ``_require_client()`` runs before ANY channel state is resolved, so
        a send from a disconnected client classifies as ConnectionError
        even when the target channel is also gone. The sim used to check
        the channel first, so its retry-classification tests lied about
        which failure live code would see.
        """
        if not self.connected:
            raise ConnectionError("sim client not connected")

    def _guard_send(self, channel_id: int | None) -> ServerRateLimit | None:
        """Common send pre-checks: connection + queued one-shot server limit.

        Raises ConnectionError when not connected; returns a pending
        ServerRateLimit (already consumed + recorded by the world) when one
        matches this client/channel.
        """
        if not self.connected:
            raise ConnectionError("sim client not connected")
        return self._world.take_server_limit(self.user_id, channel_id)

    def _guard_channel(self, channel_id: int) -> None:
        """Raise TargetGone for a channel the world no longer knows."""
        if channel_id not in self._world.channels:
            raise TargetGone("", f"channel {channel_id} vanished")

    def _guard_visibility(self, channel_id: int) -> None:
        """Raise TargetGone for a DM channel of a foreign pair.

        Live parity: a foreign DM never enters the account's cache
        (get_channel -> None -> TargetGone), so the world's global state
        must not leak it through the reads and lifecycle verbs either —
        can_see is the same filter the event fan-out applies.
        """
        if not self.can_see(channel_id):
            raise TargetGone("", f"channel {channel_id} is a foreign DM pair")

    async def send_message(self, channel_id: int, content: str) -> DiscordMessage:
        """Deliver a guild-channel message through the world.

        Raises ConnectionError when offline, ServerRateLimit for a queued
        one-shot 429, TargetGone when the channel vanished — checked in
        that order, exactly like the live adapter (session first, channel
        resolution second, rate state last: a one-shot 429 is never
        consumed on a send whose target is already gone).
        """
        self._guard_connection()
        self._guard_channel(channel_id)
        limit = self._guard_send(channel_id)
        if limit is not None:
            raise limit
        sent = self._world.deliver(channel_id, self.user_id, content)
        return self._as_discord_message(sent, dm=False)

    async def send_dm(self, user_id: int, content: str) -> DiscordMessage:
        """Deliver a DM to a user through the world's deterministic DM channel."""
        self._guard_connection()
        channel_id = self._world.dm_channel_for(self.user_id, user_id)
        self._guard_channel(channel_id)
        limit = self._guard_send(channel_id)
        if limit is not None:
            raise limit
        sent = self._world.deliver(channel_id, self.user_id, content, dm=True)
        return self._as_discord_message(sent, dm=True)

    async def send_typing(self, channel_id: int) -> None:
        """Record a typing indicator (no world effect; observable in tests).

        Live parity (audit round 3): ConnectionError when offline, and a
        silent skip for channels the session does not know (the live
        adapter never fetches a channel just to type into it) — an
        offline client no longer leaves phantom typing evidence behind.
        """
        self._guard_connection()
        if channel_id not in self._world.channels:
            return
        self.typing_calls.append((channel_id, time.monotonic()))

    async def open_dm(self, user_id: int) -> int:
        """The (deterministic, symmetric) DM channel id for a user pair.

        Live parity: ConnectionError when offline (the live adapter
        resolves the session before any REST touch, so a disconnected
        client never opens — or records — a DM).
        """
        self._guard_connection()
        self.open_dm_calls.append(int(user_id))  # observable for API-trim tests
        return self._world.dm_channel_for(self.user_id, user_id)

    async def fetch_user(self, user_id: int) -> SimpleNamespace | None:
        """None when the world does not know the user, else id/name attrs."""
        if user_id not in self._world.users:
            return None
        return SimpleNamespace(id=user_id, name=self._world.users[user_id])

    async def channel_history(
        self, channel_id: int, limit: int, *, before: int | None = None, after: int | None = None
    ) -> list[Any]:
        """World-backed channel history, matching the live pagination contract.

        The world stores messages oldest-first. Default and ``before``
        reads come back newest-first; an ``after`` cursor pages forward
        oldest-first — both mirror the library's ``oldest_first``
        convention. Cursors are exclusive message ids. Each entry is the
        rich frozen DTO (the same ``_to_dto`` projection edit events carry).
        """
        self._guard_connection()
        self._guard_channel(channel_id)
        self._guard_visibility(channel_id)
        if limit <= 0:
            return []  # [-0:] would slice the WHOLE history otherwise
        messages = list(self._world.history.get(channel_id, []))
        if after is not None:
            bounded = [m for m in messages if m.id > after and (before is None or m.id < before)]
            return [self._world._to_dto(m) for m in bounded][:limit]
        if before is not None:
            messages = [m for m in messages if m.id < before]
        return [self._world._to_dto(m) for m in reversed(messages[-limit:])]

    async def channel_pins(self, channel_id: int) -> list[Any]:
        """The channel's pinned messages (newest-pinned-first, like the fork)."""
        self._guard_connection()
        self._guard_channel(channel_id)
        self._guard_visibility(channel_id)
        pins = self._world.pins.get(channel_id, [])
        return [self._world._to_dto(m) for m in reversed(pins)]

    async def search_messages(
        self,
        query: str,
        *,
        channel_id: int | None = None,
        guild_id: int | None = None,
        limit: int = 25,
        author_id: int | None = None,
    ) -> list[Any]:
        """World-backed server search: substring match, newest first.

        The world has no search index — the sim scans stored history in
        channel scope, or every non-DM channel in guild scope (the world
        is one implicit guild). Raises ValueError when neither or both
        scope ids are given, mirroring the live adapter's validation.
        """
        self._guard_connection()
        if (channel_id is None) == (guild_id is None):
            raise ValueError("search needs exactly one of channel_id / guild_id")
        if channel_id is not None:
            self._guard_channel(channel_id)
            self._guard_visibility(channel_id)
            channel_ids = [int(channel_id)]
        else:
            channel_ids = [cid for cid, is_dm in self._world.dm_channels.items() if not is_dm]
        needle = query.lower()
        matches = [
            m
            for cid in channel_ids
            for m in self._world.history.get(cid, [])
            if (not needle or needle in m.content.lower())
            and (author_id is None or m.author_id == int(author_id))
        ]
        matches.sort(key=lambda m: m.id, reverse=True)
        if int(limit) <= 0:
            return []  # a negative slice would drop matches from the END
        return [self._world._to_dto(m) for m in matches[: int(limit)]]

    # -------------------------------------------------- Track A lifecycle
    def _world_message(self, channel_id: int, message_id: int) -> Any:
        """A known message in the channel, TargetGone when it is gone."""
        for message in self._world.history.get(channel_id, []):
            if message.id == message_id:
                return message
        raise TargetGone("", f"message {message_id} not in channel {channel_id}")

    async def edit_message(self, channel_id: int, message_id: int, content: str) -> Any:
        """Edit a message (the world pushes the edit event to subscribers)."""
        self._guard_connection()
        self._guard_channel(channel_id)
        self._guard_visibility(channel_id)
        original = self._world_message(channel_id, message_id)
        if original.author_id != self.user_id:
            raise AccessDenied("", f"message {message_id} is not this account's to edit")
        edited = self._world.edit_message(message_id, str(content))
        return self._world._to_dto(edited)

    async def delete_message(self, channel_id: int, message_id: int) -> None:
        """Delete a message (the world pushes the delete event)."""
        self._guard_connection()
        self._guard_channel(channel_id)
        self._guard_visibility(channel_id)
        original = self._world_message(channel_id, message_id)
        if original.author_id != self.user_id:
            raise AccessDenied("", f"message {message_id} is not this account's to delete")
        self._world.delete_message(message_id)

    async def reply_message(self, channel_id: int, message_id: int, content: str) -> Any:
        """Reply: a new message in the same channel referencing the target."""
        self._guard_connection()
        self._guard_channel(channel_id)
        self._guard_visibility(channel_id)
        self._world_message(channel_id, message_id)
        limit = self._guard_send(channel_id)  # lifecycle sends consume queued 429s
        if limit is not None:
            raise limit
        replied = self._world.deliver(
            channel_id,
            self.user_id,
            str(content),
            dm=self._world.dm_channels.get(channel_id, False),
            reference_message_id=int(message_id),
        )
        return self._world._to_dto(replied)

    async def forward_message(
        self, channel_id: int, message_id: int, target_channel_id: int
    ) -> Any:
        """Forward: a plain content copy into the target channel.

        Stand-in fidelity: live forwarding posts an embed-wrapped snapshot;
        the world has no forward embed, so the sim delivers the raw content.
        """
        self._guard_connection()
        self._guard_channel(channel_id)
        self._guard_visibility(channel_id)
        self._guard_channel(int(target_channel_id))
        self._guard_visibility(int(target_channel_id))
        original = self._world_message(channel_id, message_id)
        limit = self._guard_send(int(target_channel_id))  # the delivery channel's 429
        if limit is not None:
            raise limit
        forwarded = self._world.deliver(
            int(target_channel_id),
            self.user_id,
            original.content,
            dm=self._world.dm_channels.get(int(target_channel_id), False),
        )
        return self._world._to_dto(forwarded)

    async def ack_message(self, channel_id: int, message_id: int) -> None:
        """Ack one message (per-account read state, observable in ``acked``)."""
        self._guard_connection()
        self._guard_channel(channel_id)
        self._guard_visibility(channel_id)
        self._world_message(channel_id, message_id)
        self.acked[int(channel_id)] = int(message_id)

    async def ack_channel(self, channel_id: int) -> None:
        """Ack the channel's last message (no-op when it has none, like live)."""
        self._guard_connection()
        self._guard_channel(channel_id)
        self._guard_visibility(channel_id)
        messages = self._world.history.get(channel_id, [])
        if messages:
            self.acked[int(channel_id)] = messages[-1].id

    async def remove_reaction(self, channel_id: int, message_id: int, emoji: str) -> None:
        """Remove this account's reaction from a message (world.react remove)."""
        self._guard_connection()
        self._guard_channel(channel_id)
        self._guard_visibility(channel_id)
        message = self._world_message(channel_id, message_id)
        self._world.react(self.user_id, message.id, str(emoji), kind="remove")

    async def fetch_user_profile(self, user_id: int) -> Any:
        """A profile namespace for a known user; None when unknown.

        The namespace mirrors the fork's ``UserProfile`` attribute names
        (user/bio/premium_type/mutual_guilds/mutual_friends) so sim and
        live duck-type the same surface.
        """
        self._guard_connection()
        if int(user_id) not in self._world.users:
            return None
        name = self._world.users[int(user_id)]
        return SimpleNamespace(
            user=SimpleNamespace(id=int(user_id), name=name),
            bio="",
            premium_type=None,
            mutual_guilds=(),
            mutual_friends=[
                SimpleNamespace(id=fid, name=self._world.users.get(fid, ""))
                for fid in self._world.friendships.get(int(user_id), [])
            ],
        )

    async def mutual_friends(self, user_id: int) -> list[Any] | None:
        """The user's friends as namespaces (None when the user is unknown)."""
        self._guard_connection()
        if int(user_id) not in self._world.users:
            return None
        return [
            SimpleNamespace(id=fid, name=self._world.users.get(fid, ""))
            for fid in self._world.friendships.get(int(user_id), [])
        ]

    # ---------------------------------------------------------- observability
    @property
    def latency_ms(self) -> float:
        """Synthetic heartbeat latency: deterministic 40-90ms per seed."""
        return round(self._rng.uniform(LATENCY_MIN_MS, LATENCY_MAX_MS), 1)

    def cached_snapshot(self) -> dict[str, Any]:
        """World-backed equivalent of the live client's in-memory cache.

        AUDIT FIX (ported): DM channels are filtered to pairs involving THIS
        account — the world-level view used to leak other accounts' DMs.
        Shape per adapters.base (incl. latency_ms); ``{"available": False}``
        when not connected.
        """
        if not self.connected:
            return {"available": False}
        guild_channels = [
            {"id": cid, "name": name}
            for cid, name in self._world.channels.items()
            if not self._world.dm_channels.get(cid, False)
        ]
        # DM entries carry EXACTLY the live contract {id, recipient} — the
        # extra "name" key was sim-only shape drift (audit round 3)
        dm_channels = [
            {
                "id": cid,
                "recipient": self._dm_recipient(cid),
            }
            for cid in self._world.channels
            if self._world.dm_channels.get(cid, False)
            and any(self.user_id in pair for pair in self._world.dm_pairs_of(cid))
        ]
        return {
            "available": True,
            "user": {"id": self.user_id, "name": self._world.users.get(self.user_id, "?")},
            "guilds": [{"id": 0, "name": "sim-guild", "channels": guild_channels}],
            "dm_channels": dm_channels,
            "latency_ms": self.latency_ms,
        }

    def _dm_recipient(self, channel_id: int) -> int | None:
        """The OTHER member of a DM channel pair, as seen by this account."""
        for pair in self._world.dm_pairs_of(channel_id):
            other = pair[0] if pair[1] == self.user_id else pair[1]
            return other
        return None

    # --------------------------------------------------------------- internal
    @staticmethod
    def _as_discord_message(sent: WorldMessage, *, dm: bool) -> DiscordMessage:
        """World message -> protocol message shape."""
        return DiscordMessage(
            id=sent.id,
            channel_id=sent.channel_id,
            author_id=sent.author_id,
            content=sent.content,
            dm=dm,
        )

    def receive(self, message: WorldMessage) -> None:
        """World push -> framework callback (ignores our own messages).

        Rich boundary: whatever the world row carries (embeds, components,
        attachments, reactions, author/guild, reference) crosses into the
        DTO untouched — same contract as the live adapter, and now the
        SAME builder the world uses for edit events (to_discord_message)
        so every sim crossing is shape-identical.

        DM parity: a DM is delivered only to the two members of its pair
        (non-creating world lookup) — every client used to receive every
        DM, so account B's on_message fired for pages between A and the primary bot.
        """
        if message.author_id == self.user_id:
            return
        if message.dm:
            pairs = self._world.dm_pairs_of(message.channel_id)
            if pairs and self.user_id not in pairs[0]:
                return  # someone else's DM conversation
        if self.on_message is not None:
            self.on_message(to_discord_message(self._world, message))

    def reaction_event(
        self,
        kind: str,
        message_id: int,
        channel_id: int,
        guild_id: int | None,
        user_id: int,
        emoji: str,
        raw: Any,
    ) -> None:
        """World reaction dispatch -> on_reaction. The world pushes EVERY
        reaction (gateway truth, reactor included); the CLIENT drops the
        session's own reactions — mirroring the live adapter's
        _publish_raw_reaction self-filter (adapters/discord/client.py)."""
        if self.on_reaction is None or user_id == self.user_id:
            return
        if not self.can_see(channel_id):
            return  # a DM conversation between other accounts
        self.on_reaction(kind, message_id, channel_id, guild_id, user_id, emoji, raw)

    def can_see(self, channel_id: int) -> bool:
        """Gateway-truth visibility: a client only ever sees channels it
        participates in — foreign DM pairs are invisible live, so the
        sim must not leak them either (reactions/edits/deletes used to
        fan out to EVERY subscriber)."""
        if channel_id not in self._world.dm_channels:
            return True  # guild channels are public
        pairs = self._world.dm_pairs_of(channel_id)
        return not pairs or self.user_id in pairs[0]

    # ------------------------------------------------- capability actions
    async def add_reaction(self, channel_id: int, message_id: int, emoji: str) -> Any:
        """React via the world (echoes a ReactionAdded to other subscribers).

        Raises ConnectionError when offline, ServerRateLimit for a queued
        one-shot 429 (consumed exactly like send_message — an armed limit
        now BLOCKS the reaction instead of being silently spent by an
        unrelated later message), TargetGone for a vanished channel or
        message — matching the live adapter's contract (a generic error
        cannot be reconstructed into FlowBlocked by the services layer).
        """
        if not self.connected:
            raise ConnectionError("client not connected")
        if channel_id not in self._world.channels:
            raise TargetGone("", f"channel {channel_id} vanished")
        if not any(
            m.id == message_id for messages in self._world.history.values() for m in messages
        ):
            # resolve the target BEFORE consuming the one-shot limit (a
            # 429 is never spent on a send whose target is already gone)
            raise TargetGone("", f"message {message_id} vanished")
        limit = self._world.take_server_limit(self.user_id, channel_id)
        if limit is not None:
            raise limit
        try:
            self._world.react(self.user_id, message_id, emoji, kind="add")
        except KeyError:
            raise TargetGone("", f"message {message_id} vanished") from None
        return None

    async def click_button(self, channel_id: int, message_id: int, custom_id: str) -> Any:
        """Click a button the world still holds (TargetGone when vanished).

        ServerRateLimit for a queued one-shot 429, consumed exactly like
        send_message — only after the target (message + custom_id) is
        resolved, never on a dead click.
        """
        from libzentsuite.adapters.model import DiscordComponent

        if not self.connected:
            raise ConnectionError("client not connected")
        for messages in self._world.history.values():
            for message in messages:
                if message.id == message_id:
                    for top in message.components:
                        for component in top.walk() if isinstance(top, DiscordComponent) else ():
                            if component.custom_id == custom_id:
                                limit = self._world.take_server_limit(self.user_id, channel_id)
                                if limit is not None:
                                    raise limit
                                self.button_clicks.append((message_id, custom_id))
                                return None
                    raise TargetGone("", f"custom_id {custom_id!r} not on message {message_id}")
        raise TargetGone("", f"message {message_id} vanished")


__all__ = ["LATENCY_MAX_MS", "LATENCY_MIN_MS", "SimClient"]
