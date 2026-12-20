"""PluginServices implementation for the account manager (A6).

Implements the :class:`core.plugin_base.PluginServices` protocol by duck
typing (no import of ``core.plugin_manager`` — that package is built in
parallel and is never needed here at runtime).

DESIGN — how sends await task completion (the lead asked for this):
    ``send_message``/``send_dm`` submit a task into the scheduler and then
    AWAIT its completion through a shared :class:`TaskAckRegistry`:

      * the AccountManager builds ONE registry per process and hands it to
        every services instance (the registry subscribes ONCE to
        ``TaskCompleted`` / ``TaskFailed`` / ``TaskCancelled`` on the bus),
      * ``send_*`` registers a future under ``task.id`` and waits with a
        bounded timeout (``task_ack_timeout``, default 30s),
      * ``TaskCompleted`` resolves the future with the event's summary,
        ``TaskFailed``/``TaskCancelled`` raise :class:`core.errors.SchedulerError`
        carrying the reason, a timeout raises ``SchedulerError`` too. A
        terminal failure whose ``error_kind`` names a FlowBlocked subclass
        or a transient transport error (``ConnectionError`` /
        ``TimeoutError``) is re-raised as THAT exception type across the
        seam — the flow-abort contract and transient handling survive the
        ack boundary,

    ``scheduler.submit`` is synchronous, so the future is registered in the
    same event-loop step as the submit — a completion event can never arrive
    between the two (the bus only dispatches across an ``await``).

    RETURN VALUE CONTRACT (documented deviation): the pinned protocol
    declares ``send_* -> DiscordMessage`` but the pipeline only produces a
    human summary string (the DiscordMessage never round-trips the bus).
    ``send_*`` therefore returns ``None`` on success and RAISES on failure —
    plugins treat the calls as fire-and-await-ack. Callers wanting the
    message shape can use ``scheduler.get(task_id)`` / history.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar

from ..credentials import PluginCredentialsView
from ..errors import (
    AccessDenied,
    AccountError,
    CacheInvalid,
    FetchRequired,
    FlowBlocked,
    PluginError,
    SchedulerError,
    ServerRateLimit,
    TargetGone,
)
from ..event_bus import (
    Event,
    EventBus,
    MessageReceived,
    TaskCancelled,
    TaskCompleted,
    TaskFailed,
)
from ..expect import ExpectWindow
from ..priority import Priority
from .cache import DiscordCache, resolve_dm_channel

if TYPE_CHECKING:
    from collections.abc import Callable

    from libzentsuite.core.cooldowns import CooldownService
    from libzentsuite.core.plugin_state import PluginStateService
    from libzentsuite.core.workspace.signals import SignalOutbox
    from libzentsuite.database.plugin_data import PluginDataStore
    from libzentsuite.database.repositories.account_plugin_profiles import (
        AccountPluginProfilesRepository,
    )

LOG = logging.getLogger("libzent.services")


class TaskAckRegistry:
    """task_id -> future map fed by the bus Task* events (one subscription)."""

    def __init__(self, bus: EventBus, scheduler: Any = None) -> None:
        """Subscribe the three completion events on ``bus`` (idempotent per bus).

        ``scheduler`` (optional) enables best-effort cancellation when a
        waiter times out — a plugin must never see a failure for a send
        that still executes later.
        """
        self._bus = bus
        self._scheduler = scheduler
        self._futures: dict[int, asyncio.Future[Any]] = {}
        bus.subscribe(TaskCompleted, self._on_completed)
        bus.subscribe(TaskFailed, self._on_failed)
        bus.subscribe(TaskCancelled, self._on_cancelled)

    # ------------------------------------------------------------- handlers
    def _on_completed(self, event: TaskCompleted) -> None:
        future = self._futures.pop(event.task_id, None)
        if future is not None and not future.done():
            future.set_result(event.summary)

    #: FlowBlocked family, reconstructed across the task-ack seam so the
    #: plugin-side catch (the flow-abort contract) actually fires
    _FLOW_CLASSES: ClassVar[dict[str, type[Exception]]] = {
        "FlowBlocked": FlowBlocked,
        "CacheInvalid": CacheInvalid,
        "TargetGone": TargetGone,
        "AccessDenied": AccessDenied,
        "FetchRequired": FetchRequired,
    }

    #: Transient transport errors reconstructed as their BUILTIN types. The
    #: scheduler retries ConnectionError/TimeoutError internally; once those
    #: retries are exhausted the terminal TaskFailed carries the class name
    #: in ``error_kind`` — without this map the waiting plugin would get an
    #: opaque SchedulerError and flow code would have to substring-match
    #: English error text to guess transience (fragile, round-3 finding).
    #: Constructed with a single message string (not the (account, reason)
    #: FlowBlocked shape). ``ServerRateLimit`` stays UNMAPPED: the scheduler
    #: always retries it at least once, so it stays retried-invisible here.
    _TRANSIENT_CLASSES: ClassVar[dict[str, type[Exception]]] = {
        "ConnectionError": ConnectionError,
        "TimeoutError": TimeoutError,
        # stdlib subclasses: reconstructed as their own type so plugins
        # catching the base still match (isinstance holds for all of these)
        "ConnectionResetError": ConnectionResetError,
        "ConnectionAbortedError": ConnectionAbortedError,
        "ConnectionRefusedError": ConnectionRefusedError,
        "BrokenPipeError": BrokenPipeError,
    }

    def _on_failed(self, event: TaskFailed) -> None:
        future = self._futures.pop(event.task_id, None)
        if future is None or future.done():
            return
        kind = getattr(event, "error_kind", "") or ""
        blocked = self._FLOW_CLASSES.get(kind)
        if blocked is not None:
            future.set_exception(blocked(event.account, self._flow_reason(event.error)))
            return
        transient = self._TRANSIENT_CLASSES.get(kind)
        if transient is not None:
            future.set_exception(transient(self._flow_reason(event.error)))
            return
        future.set_exception(SchedulerError(f"task {event.task_id} failed: {event.error}"))

    @staticmethod
    def _flow_reason(error: str) -> str:
        """'"TargetGone: [alpha] flow blocked: channel 500 vanished"' -> reason."""
        text = error or ""
        # drop the leading "ClassName: " (the scheduler's error format)
        if ": " in text:
            text = text.split(": ", 1)[1]
        # drop the "[account] flow blocked: " wrapper FlowBlocked adds
        match = re.match(r"^\[[^\]]*\] flow blocked: (.*)$", text, flags=re.DOTALL)
        return match.group(1) if match else text

    def _on_cancelled(self, event: TaskCancelled) -> None:
        future = self._futures.pop(event.task_id, None)
        if future is not None and not future.done():
            future.set_exception(SchedulerError(f"task {event.task_id} was cancelled"))

    # --------------------------------------------------------------- await
    def register(self, task_id: int) -> asyncio.Future[Any]:
        """Create + register the future for ``task_id`` (loop-safe).

        Raises SchedulerError when a LIVE future already exists for the
        id: silently replacing it would orphan the first waiter (it hangs
        for its full timeout and then cancels a task another waiter is
        consuming).
        """
        existing = self._futures.get(task_id)
        if existing is not None and not existing.done():
            raise SchedulerError(f"task {task_id} is already being awaited")
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._futures[task_id] = future
        return future

    async def wait_for_task(self, task_id: int, timeout: float) -> Any:
        """Await one task's completion event; returns the TaskCompleted summary.

        Raises:
            ConnectionError / TimeoutError: the task failed terminally with
            that transient transport error (typed across the ack seam — the
            scheduler already exhausted its retries).
            SchedulerError: the task failed with anything else, was
            cancelled, or did not
            produce a completion event within ``timeout`` seconds (in the
            timeout case the task is CANCELLED first — a plugin must never
            observe a failure for a send that still executes minutes later).
        """
        future = self.register(task_id)
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.CancelledError:
            # the CALLER was cancelled (not a timeout): drop the entry or
            # it lingers until a terminal event that may never come
            self._futures.pop(task_id, None)
            raise
        except TimeoutError:
            # 3.13 unified asyncio.TimeoutError (the deadline signal)
            # with builtin TimeoutError (the seam's typed transport
            # failure, reconstructed by _on_failed): on 3.10 they were
            # distinct classes and this handler matched only the
            # deadline. The future's state discriminates — wait_for
            # CANCELS it on deadline expiry; a terminal failure leaves
            # it done-with-exception.
            if future.done() and not future.cancelled():
                # the task failed terminally with a typed transient —
                # the exception crossed the ack seam; the documented
                # contract re-raises it unchanged
                raise
            self._futures.pop(task_id, None)
            cancel = getattr(self._scheduler, "cancel", None)
            # best-effort: queued tasks die now instead of delivering a
            # surprise duplicate later
            if callable(cancel):
                with contextlib.suppress(Exception):
                    cancel(task_id)
            raise SchedulerError(
                f"task {task_id} did not complete within {timeout:.0f}s (cancelled)"
            ) from None

    def pending(self) -> list[int]:
        """Task ids currently awaited (introspection/tests)."""
        return sorted(self._futures)


class MessageWaiterRegistry:
    """Per-account waiter index (FINAL-PHASE F1-b′).

    Replaces the old unfiltered per-waiter bus subscriptions — where M
    concurrent waiters each evaluated EVERY message on EVERY account
    (M×E handler invocations, measured 75% waste at 4 accounts) — with
    ONE broadcast subscription dispatching only to the owning account's
    waiters. A waiter for account A structurally never runs for B's
    events (the account key IS the routing), preserving the isolation
    invariant while cutting waiter fan-out from M to M/A per event.

    One instance per AccountManager (mirroring TaskAckRegistry); the
    per-plugin facades receive it and route their wait_for_message /
    collect_messages handlers through it. Handlers are invoked sync, in
    registration order, each isolated (a raising waiter sets its own
    future's exception; the registry never propagates).
    """

    def __init__(self, bus: EventBus) -> None:
        self._by_account: dict[str, list[Callable[[MessageReceived], None]]] = {}
        self._unsub: Callable[[], None] | None = bus.subscribe(MessageReceived, self._on_message)

    def _on_message(self, event: Event) -> None:
        if not isinstance(event, MessageReceived):
            return
        handlers = self._by_account.get(event.account)
        if not handlers:
            return
        for handler in list(handlers):
            try:
                handler(event)
            except Exception:  # isolation: the waiter owns its failure
                LOG.debug("message waiter raised", exc_info=True)

    def add(self, account: str, handler: Callable[[MessageReceived], None]) -> Callable[[], None]:
        """Register one waiter; returns the idempotent unsubscribe."""
        self._by_account.setdefault(account, []).append(handler)

        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._by_account.get(account, []).remove(handler)

        return _remove

    def forget_account(self, account: str) -> None:
        """Removal cascade: a re-created same-named account starts clean."""
        self._by_account.pop(account, None)

    def close(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    def pending(self) -> dict[str, int]:
        return {name: len(hs) for name, hs in self._by_account.items()}


class AccountPluginServices:
    """Per-(account, plugin) facade implementing the PluginServices protocol.

    Built by :meth:`core.account_manager.AccountManager.services_for`. Two
    optional keyword arguments extend the pinned constructor (defaults keep
    the pinned signature fully usable):

      * ``ack_registry`` — shared TaskAckRegistry (the manager passes its
        own so the bus is subscribed exactly once),
      * ``client_getter`` — zero-arg callable returning the account's LIVE
        client (or None); needed for cache-miss DM opens,
      * ``cooldowns`` — the framework's shared CooldownService; enables the
        account+plugin-scoped ``cooldown_*`` plugin API below,
      * ``plugin_state`` — the framework's shared PluginStateService;
        enables the pair-scoped ``state_*`` plugin API below.
    """

    def __init__(
        self,
        account: str,
        plugin: str,
        *,
        bus: EventBus,
        scheduler: Any,
        credentials: Any,
        cache: DiscordCache,
        settings_dict: dict[str, Any] | None = None,
        ack_registry: TaskAckRegistry | None = None,
        waiter_registry: MessageWaiterRegistry | None = None,
        client_getter: Callable[[], Any] | None = None,
        api_cache_repo: Any = None,
        cooldowns: CooldownService | None = None,
        plugin_state: PluginStateService | None = None,
        plugin_data: PluginDataStore | None = None,
        signals: SignalOutbox | None = None,  # core.workspace.signals (W4)
        profile_store: AccountPluginProfilesRepository | None = None,  # P3 profiles
        rate_limiter: Any = None,  # Track A read pacing (duck-typed limiter)
    ) -> None:
        self._account = account
        self._plugin = plugin
        self._bus = bus
        self._scheduler = scheduler
        self._credentials = credentials
        #: the plugin-facing owner-ids view, built lazily once (audit S4)
        self._credentials_view: Any = None
        self._cache = cache
        #: live settings view — the plugin manager refreshes this dict IN PLACE
        self._settings_dict: dict[str, Any] = (
            settings_dict if isinstance(settings_dict, dict) else {}
        )
        self._ack_registry = ack_registry
        self._waiter_registry = waiter_registry
        self._client_getter = client_getter
        #: per-account persistent entity cache (database.cache repository)
        self._api_cache = api_cache_repo
        #: shared cooldown service (None = cooldown API unavailable here)
        self._cooldowns = cooldowns
        #: shared plugin-state service (None = state API unavailable here)
        self._plugin_state = plugin_state
        #: PHASE 10 (B3): shared PluginDataStore (None = data API
        #: unavailable here); exposes the pair+scope-scoped data_* API
        self._plugin_data = plugin_data
        self._signals = signals
        self._profile_store = profile_store
        #: shared rate limiter; None = reads run unpaced (the manager wires it)
        self._rate_limiter = rate_limiter
        #: bounded wait for a task completion ack (seconds; configurable)
        self.task_ack_timeout: float = 30.0

    # ------------------------------------------------------------- registry
    @property
    def _acks(self) -> TaskAckRegistry:
        """The shared registry, lazily building a private one if unbound."""
        if self._ack_registry is None:
            self._ack_registry = TaskAckRegistry(self._bus)
        if self._ack_registry._scheduler is None and self._scheduler is not None:
            self._ack_registry._scheduler = self._scheduler  # timeout cancels
        return self._ack_registry

    def _client(self) -> Any:
        """The account's live client (None before start / after stop)."""
        return self._client_getter() if self._client_getter is not None else None

    @property
    def account_username(self) -> str | None:
        """The account's own Discord username (None offline/pre-connect).

        Used to attribute per-user limit messages in shared channels — one
        account must not act on another user's limit. Read defensively through the
        adapter's underlying library client.
        """
        client = self._client()
        user = getattr(client, "user", None)
        if user is None:
            user = getattr(getattr(client, "_client", None), "user", None)
        return getattr(user, "name", None)

    # ---------------------------------------------------------------- sends
    async def send_message(
        self, channel_id: int, content: str, *, priority: Priority = Priority.LOW
    ) -> None:
        """Send to a guild channel through the task pipeline (fire-and-ack).

        Returns ``None`` on success (see module docstring); raises
        :class:`SchedulerError` when the task fails, is cancelled, exceeds
        ``task_ack_timeout``, or when ``scheduler.submit`` rejects the task.
        """
        task = self._scheduler.submit(
            self._account,
            self._plugin,
            "message",
            channel_id=int(channel_id),
            content=content,
            priority=priority,
        )
        await self._acks.wait_for_task(task.id, self.task_ack_timeout)
        return None

    async def send_dm(
        self, user_id: int, content: str, *, priority: Priority = Priority.LOW
    ) -> None:
        """Send a DM through the task pipeline (fire-and-ack; see send_message)."""
        task = self._scheduler.submit(
            self._account,
            self._plugin,
            "dm",
            user_id=int(user_id),
            content=content,
            priority=priority,
        )
        await self._acks.wait_for_task(task.id, self.task_ack_timeout)
        return None

    async def open_dm(self, user_id: int) -> int:
        """Resolve (opening if needed) the DM channel id for a user.

        Cache-first across THREE layers: live memory -> the account's
        persistent api_cache row -> ONE client.open_dm (then recorded in
        both, so a DM is resolved once per account lifetime, not per boot).
        """
        return await resolve_dm_channel(
            self._cache,
            self._client(),
            int(user_id),
            self._account,
            self._api_cache,
        )

    async def add_reaction(
        self, channel_id: int, message_id: int, emoji: str, *, priority: Priority = Priority.NORMAL
    ) -> None:
        """React to a message through the paced pipeline (kakerareact).

        The emoji is the task payload; pacing/floor/lane/audit apply exactly
        like a send (safety first — reaction claim races are precisely where
        robotic timing gets flagged).
        """
        task = self._scheduler.submit(
            self._account,
            self._plugin,
            "reaction",
            channel_id=int(channel_id),
            message_id=int(message_id),
            content=str(emoji),
            priority=priority,
        )
        await self._acks.wait_for_task(task.id, self.task_ack_timeout)

    async def click_button(
        self,
        channel_id: int,
        message_id: int,
        custom_id: str,
        *,
        priority: Priority = Priority.NORMAL,
    ) -> None:
        """Click a message component by custom_id (kakeraloot) — paced,
        audited, with the adapter resolving the live message on demand."""
        task = self._scheduler.submit(
            self._account,
            self._plugin,
            "button",
            channel_id=int(channel_id),
            message_id=int(message_id),
            content=str(custom_id),
            priority=priority,
        )
        await self._acks.wait_for_task(task.id, self.task_ack_timeout)

    async def fetch_user(self, user_id: int) -> Any:
        """Resolve a user, cached per account in the database.

        Resolution order: the account's persistent api_cache 'user' row ->
        the client's fetch (then cached forever for this account). Returns a
        small namespace with ``id``/``name`` (or the raw client object when
        no repo is wired), None when the client cannot resolve the user.
        """
        user_id = int(user_id)
        if self._api_cache is not None:
            try:
                stored = await self._api_cache.get(self._account, "user", str(user_id))
            except Exception:
                stored = None
            if isinstance(stored, dict) and stored.get("id") == user_id:
                return SimpleNamespace(id=stored["id"], name=stored.get("name", ""))
        client = self._client()
        if client is None:
            return None
        user = await client.fetch_user(user_id)
        if user is not None and self._api_cache is not None:
            # UPSERT the fresh row (stale-start audit): the repository's
            # set() is INSERT .. ON CONFLICT DO UPDATE, so every
            # successful LIVE fetch refreshes the persisted row — a
            # renamed user heals on the next live fetch instead of
            # serving the stale name forever. (The read-through fast
            # path above is unchanged: a hit still costs zero API calls.)
            if isinstance(user, dict):
                fresh_name = str(user.get("name") or "")
            else:
                fresh_name = str(getattr(user, "name", "") or "")
            with contextlib.suppress(Exception):
                await self._api_cache.set(
                    self._account,
                    "user",
                    str(user_id),
                    {
                        "id": user_id,
                        "name": fresh_name,
                    },
                )
        return user

    # ---------------------------------------------------------- Track A reads
    async def _acquire_read_grant(self) -> None:
        """Wait for this account's next read slot (the ``read`` class).

        Reads pace per account like sends but on their OWN class: a read
        grant never queues behind the send lane and vice versa.
        """
        if self._rate_limiter is None:
            return
        await self._rate_limiter.acquire("read", self._account, self._plugin)

    def _report_read_limit(self, exc: ServerRateLimit) -> None:
        """Teach the limiter a read 429 so the NEXT read waits it out.

        The read contract returns data, not a task id, so the caller owns
        the retry; the reported cooldown makes that retry honest.
        """
        report = getattr(self._rate_limiter, "report_server_limit", None)
        if callable(report):
            report(self._account, "read", exc.retry_after, exc.global_)

    def _live_client(self) -> Any:
        """The account's client; ConnectionError while offline.

        Reads return data — unlike fire-and-ack sends, which the scheduler
        retries through reconnects — so an offline read must fail loudly
        instead of answering a silent empty list.
        """
        client = self._client()
        if client is None:
            raise ConnectionError(f"account {self._account!r} is not running")
        return client

    async def _read_ready_client(self) -> Any:
        """Fail fast, wait for the read grant, then re-check the client.

        An account that stops while the grant wait parks must not run
        its read on the discarded client, and a client REPLACED under the
        same account name (stop + recreate) must not answer the old
        caller's read: the re-check compares the client OBJECT, so either
        change raises ConnectionError. A reconnect that swaps the session
        mid-read rejects the read too — the conservative, honest outcome
        (the caller's retry lands on the fresh client); the exposure
        window is the grant's jitter pause.
        """
        before = self._live_client()
        await self._acquire_read_grant()
        after = self._live_client()
        if after is not before:
            raise ConnectionError(
                f"account {self._account!r} changed sessions during the read; retry"
            )
        return after

    async def channel_history(
        self, channel_id: int, limit: int, *, before: int | None = None, after: int | None = None
    ) -> list[Any]:
        """Read a channel's message history (paced, library page order).

        Newest-first by default and with ``before``; an ``after`` cursor
        pages forward oldest-first. Each entry is the frozen rich DTO —
        the same surface the message events carry. Raises ConnectionError
        while the account is offline, TargetGone when the channel is
        unusable (call ``validate_channel`` first for flow safety).
        """
        client = await self._read_ready_client()
        try:
            return await client.channel_history(
                int(channel_id),
                int(limit),
                before=None if before is None else int(before),
                after=None if after is None else int(after),
            )
        except ServerRateLimit as exc:
            self._report_read_limit(exc)
            raise

    async def channel_pins(self, channel_id: int) -> list[Any]:
        """The channel's pinned messages, newest first (paced Track A read).

        Same offline/TargetGone contract as ``channel_history``.
        """
        client = await self._read_ready_client()
        try:
            return await client.channel_pins(int(channel_id))
        except ServerRateLimit as exc:
            self._report_read_limit(exc)
            raise

    async def search_messages(
        self,
        query: str,
        *,
        channel_id: int | None = None,
        guild_id: int | None = None,
        limit: int = 25,
        author_id: int | None = None,
    ) -> list[Any]:
        """Server-side message search, newest first (paced Track A read).

        Exactly one of ``channel_id`` / ``guild_id`` must scope the search
        (ValueError otherwise, raised before a pacing grant is consumed);
        ``author_id`` optionally filters to one author. Same
        offline/TargetGone contract as the other reads.
        """
        if (channel_id is None) == (guild_id is None):
            raise ValueError("search needs exactly one of channel_id / guild_id")
        client = await self._read_ready_client()
        try:
            return await client.search_messages(
                str(query),
                channel_id=None if channel_id is None else int(channel_id),
                guild_id=None if guild_id is None else int(guild_id),
                limit=int(limit),
                author_id=None if author_id is None else int(author_id),
            )
        except ServerRateLimit as exc:
            self._report_read_limit(exc)
            raise

    # ------------------------------------------------ Track A lifecycle writes
    async def _submit_lifecycle(
        self,
        action: str,
        channel_id: int,
        message_id: int | None,
        content: str | None = None,
        target_channel_id: int | None = None,
        *,
        priority: Priority = Priority.LOW,
    ) -> None:
        """Submit one lifecycle task and await its ack (fire-and-await-ack,
        exactly like ``send_message``: None on success, raises on failure)."""
        task = self._scheduler.submit(
            self._account,
            self._plugin,
            action,
            channel_id=int(channel_id),
            message_id=None if message_id is None else int(message_id),
            content=content,
            target_channel_id=None if target_channel_id is None else int(target_channel_id),
            priority=priority,
        )
        await self._acks.wait_for_task(task.id, self.task_ack_timeout)

    async def edit_message(
        self, channel_id: int, message_id: int, content: str, *, priority: Priority = Priority.LOW
    ) -> None:
        """Edit a message's content (paced lifecycle write).

        Raises SchedulerError when the task fails (a gone message surfaces
        as TargetGone through the ack seam)."""
        await self._submit_lifecycle("edit", channel_id, message_id, content, priority=priority)

    async def delete_message(
        self, channel_id: int, message_id: int, *, priority: Priority = Priority.LOW
    ) -> None:
        """Delete a message (paced lifecycle write)."""
        await self._submit_lifecycle("delete", channel_id, message_id, priority=priority)

    async def reply_message(
        self, channel_id: int, message_id: int, content: str, *, priority: Priority = Priority.LOW
    ) -> None:
        """Reply to a message (paced lifecycle write — a send with a
        reference, typing included)."""
        await self._submit_lifecycle("reply", channel_id, message_id, content, priority=priority)

    async def forward_message(
        self,
        channel_id: int,
        message_id: int,
        target_channel_id: int,
        *,
        priority: Priority = Priority.LOW,
    ) -> None:
        """Forward a message to another channel (paced lifecycle write)."""
        await self._submit_lifecycle(
            "forward", channel_id, message_id, None, target_channel_id, priority=priority
        )

    async def ack_message(
        self, channel_id: int, message_id: int, *, priority: Priority = Priority.LOW
    ) -> None:
        """Ack one message — read-state realism (paced lifecycle write)."""
        await self._submit_lifecycle("ack", channel_id, message_id, priority=priority)

    async def ack_channel(self, channel_id: int, *, priority: Priority = Priority.LOW) -> None:
        """Ack the channel's last message (paced lifecycle write)."""
        await self._submit_lifecycle("ack", channel_id, None, priority=priority)

    async def remove_reaction(
        self, channel_id: int, message_id: int, emoji: str, *, priority: Priority = Priority.LOW
    ) -> None:
        """Remove this account's own reaction (paced lifecycle write)."""
        await self._submit_lifecycle(
            "remove_reaction", channel_id, message_id, emoji, priority=priority
        )

    # ---------------------------------------------- Track A social reads
    async def fetch_user_profile(self, user_id: int) -> Any:
        """The user's profile (paced Track A read); None when Discord
        refuses (unknown user, no shared guild)."""
        client = await self._read_ready_client()
        try:
            return await client.fetch_user_profile(int(user_id))
        except ServerRateLimit as exc:
            self._report_read_limit(exc)
            raise

    async def mutual_friends(self, user_id: int) -> list[Any] | None:
        """The user's mutual friends (paced Track A read); None when the
        user cannot be resolved, [] when there are none."""
        client = await self._read_ready_client()
        try:
            return await client.mutual_friends(int(user_id))
        except ServerRateLimit as exc:
            self._report_read_limit(exc)
            raise

    # ------------------------------------------------------------- cooldowns
    def _require_cooldowns(self) -> CooldownService:
        """The shared CooldownService, or a clear error when unwired."""
        if self._cooldowns is None:
            raise PluginError(
                f"cooldown service is not wired for {self._account}/{self._plugin} "
                "(cooldowns require the framework's CooldownService)"
            )
        return self._cooldowns

    async def cooldown_set(
        self,
        key: str,
        duration_s: float,
        *,
        source: str = "plugin",
        reason: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Start (or replace) a cooldown for THIS (account, plugin) pair.

        ``duration_s`` seconds from NOW; the absolute expiry is persisted,
        so the cooldown survives restarts with the correct remaining time.
        Returns the cooldown row (never contains token material).
        """
        return await self._require_cooldowns().set(
            self._account,
            self._plugin,
            key,
            duration_s,
            source=source,
            reason=reason,
            metadata=metadata,
        )

    async def cooldown_remaining(self, key: str) -> float:
        """Seconds left on a cooldown (0.0 when none/expired)."""
        return await self._require_cooldowns().remaining(self._account, self._plugin, key)

    async def cooldown_active(self, key: str) -> bool:
        """True when a cooldown is currently active for this key."""
        return await self._require_cooldowns().is_active(self._account, self._plugin, key)

    async def cooldown_clear(self, key: str) -> bool:
        """Remove one cooldown (memory + database); True when it existed."""
        return await self._require_cooldowns().clear(self._account, self._plugin, key)

    async def cooldown_list(self) -> list[dict[str, Any]]:
        """Every ACTIVE cooldown of this (account, plugin) pair, soonest
        expiry first."""
        return await self._require_cooldowns().active_for(self._account, plugin=self._plugin)

    # ----------------------------------------------------------- plugin state
    def _require_plugin_state(self) -> PluginStateService:
        """The shared PluginStateService, or a clear error when unwired."""
        if self._plugin_state is None:
            raise PluginError(
                f"plugin-state service is not wired for "
                f"{self._account}/{self._plugin} (state persistence requires "
                "the framework's PluginStateService)"
            )
        return self._plugin_state

    async def state_get(self, key: str, default: Any = None) -> Any:
        """Read one persisted value from this (account, plugin) scope."""
        return await self._require_plugin_state().get_pair(
            self._account, self._plugin, key, default
        )

    async def state_set(self, key: str, value: Any) -> None:
        """Persist one value in this (account, plugin) scope (JSON value)."""
        await self._require_plugin_state().set_pair(self._account, self._plugin, key, value)

    async def state_delete(self, key: str) -> bool:
        """Delete one value from this (account, plugin) scope; True when it
        existed."""
        return await self._require_plugin_state().delete_pair(self._account, self._plugin, key)

    # -------------------------------------------- plugin data (PHASE 10/B3)

    # ------------------------------------------------- plugin profiles (P3)
    # The profile lifecycle is PLUGIN-MANAGED by construction: these
    # methods carry no account/plugin parameters — every operation is
    # bound to THIS facade's (account, plugin), so a plugin cannot even
    # express a cross-scope access. Defaults and validation are the
    # plugin's own code (its cog commands call these store methods with
    # values the plugin itself computed and checked); the core never
    # interprets the settings body.
    def _require_profiles(self) -> AccountPluginProfilesRepository:
        """The account-owned profile store, or an honest error unwired."""
        if self._profile_store is None:
            raise RuntimeError(f"profile store is not wired for {self._account}/{self._plugin}")
        return self._profile_store

    async def profile_create(
        self,
        name: str,
        description: str = "",
        settings: dict[str, Any] | None = None,
        *,
        schema_version: int = 1,
    ) -> dict[str, Any]:
        """Create THIS plugin's profile on THIS account (opaque body).

        Raises:
            PluginError: the name already exists in this scope.
        """
        from libzentsuite.core.api import _account_profile_dict
        from libzentsuite.core.errors import DatabaseError

        try:
            record = await self._require_profiles().create(
                self._account,
                self._plugin,
                name,
                description,
                settings,
                schema_version=schema_version,
            )
        except DatabaseError as exc:
            raise PluginError(str(exc)) from exc  # the store's duplicate report
        return _account_profile_dict(record)

    async def profile_get(self, name: str) -> dict[str, Any] | None:
        """One of THIS scope's profiles (None when absent)."""
        from libzentsuite.core.api import _account_profile_dict

        record = await self._require_profiles().get(self._account, self._plugin, name)
        return _account_profile_dict(record) if record is not None else None

    async def profile_update(
        self,
        name: str,
        *,
        description: str | None = None,
        settings: dict[str, Any] | None = None,
        schema_version: int | None = None,
    ) -> dict[str, Any]:
        """Update named fields of THIS scope's profile.

        Raises:
            PluginError: the profile does not exist (update never creates).
        """
        from libzentsuite.core.api import _account_profile_dict

        updated = await self._require_profiles().update(
            self._account,
            self._plugin,
            name,
            description=description,
            settings=settings,
            schema_version=schema_version,
        )
        if updated is None:
            raise PluginError(f"no profile {name!r} for {self._plugin!r} on {self._account!r}")
        return _account_profile_dict(updated)

    async def profile_delete(self, name: str) -> bool:
        """Delete THIS scope's profile; True when it existed.

        A pointer at it clears atomically with the delete.
        """
        return await self._require_profiles().delete(self._account, self._plugin, name)

    async def profile_list(self) -> list[dict[str, Any]]:
        """Every profile of THIS scope (name order)."""
        from libzentsuite.core.api import _account_profile_dict

        records = await self._require_profiles().list_for(self._account, self._plugin)
        return [_account_profile_dict(r) for r in records]

    async def profile_set_active(self, name: str) -> None:
        """Point THIS scope at one of ITS profiles (fail-closed)."""
        store = self._require_profiles()
        if not await store.exists(self._account, self._plugin, name):
            raise PluginError(
                f"cannot activate unknown profile {name!r}"
                f" for {self._plugin!r} on {self._account!r}"
            )
        await store.set_active(self._account, self._plugin, name)

    async def profile_active(self) -> str | None:
        """THIS scope's active profile name (None when unset)."""
        return await self._require_profiles().get_active(self._account, self._plugin)

    async def profile_settings(self) -> dict[str, Any] | None:
        """THE runtime resolution seam (P4): the ACTIVE profile's body.

        The documented task-start pattern — resolve BEFORE the work:

            settings = await ctx.services.profile_settings() or {}

        Returns None when no profile is active (the caller's own
        defaults apply). Switching the active profile changes what the
        NEXT resolution returns; running work keeps what it resolved.
        """
        name = await self.profile_active()
        if name is None:
            return None
        record = await self._require_profiles().get(self._account, self._plugin, name)
        return dict(record.settings) if record is not None else None

    def _require_plugin_data(self) -> PluginDataStore:
        """The shared PluginDataStore, or an honest error when unwired."""
        if self._plugin_data is None:
            raise PluginError(
                f"plugin-data API is not wired for "
                f"{self._account}/{self._plugin} (AccountPluginData requires "
                "the framework's PluginDataStore)"
            )
        return self._plugin_data

    async def data_get(self, guild_id: str = "0", channel_id: str = "0") -> dict[str, Any] | None:
        """Read ONE AccountPluginData document from the FIXED scope
        lattice (account -> plugin -> guild -> channel; "0" = the
        plugin-global/guild-level sentinel). Returns the document dict
        ({"data", "version", "updated_at"}) or None — STANDALONE COPIES
        never fall through to a parent scope."""
        return await self._require_plugin_data().get(
            self._account, self._plugin, guild_id=guild_id, channel_id=channel_id
        )

    async def data_put(
        self, guild_id: str, channel_id: str, data: Any, *, expected_version: int | None = None
    ) -> dict[str, Any]:
        """Write one document in this (account, plugin) scope. The
        optimistic guard: pass the version you READ (VersionConflict on
        a racing writer — refetch and re-apply); omit for the simple
        last-writer-wins path."""
        return await self._require_plugin_data().put(
            self._account,
            self._plugin,
            guild_id,
            channel_id,
            data,
            expected_version=expected_version,
        )

    async def data_list(
        self, *, guild_id: str | None = None, channel_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Every document this (account, plugin) pair stored (optionally
        filtered by scope dimensions) — the UI's universal browser."""
        return await self._require_plugin_data().list(
            self._account, self._plugin, guild_id=guild_id, channel_id=channel_id
        )

    async def data_delete(self, guild_id: str = "0", channel_id: str = "0") -> bool:
        """Remove one document (True when it existed)."""
        return await self._require_plugin_data().delete(
            self._account, self._plugin, guild_id=guild_id, channel_id=channel_id
        )

    # -------------------------------------------------------------- inbound
    async def wait_for_message(
        self, check: Callable[[MessageReceived], bool], timeout: float
    ) -> MessageReceived | None:
        """Wait for ONE matching inbound message; ``None`` on timeout.

        Fast-returns on the FIRST match (ported audit fix — it must not sit
        out the full window). ``check`` raising is surfaced as
        :class:`AccountError` with the cause instead of vanishing into the
        bus logger.
        """
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            raise AccountError(f"wait_for_message timeout must be > 0, got {timeout!r}")
        loop = asyncio.get_running_loop()
        future: asyncio.Future[MessageReceived] = loop.create_future()

        def _handler(event: Event) -> None:
            if not isinstance(event, MessageReceived) or event.account != self._account:
                return
            try:
                match = bool(check(event))
            except Exception as exc:  # surface raising checks to the waiter
                if not future.done():
                    future.set_exception(
                        AccountError(
                            f"wait_for_message check failed on account "
                            f"{self._account!r} plugin {self._plugin!r}: "
                            f"{type(exc).__name__}: {exc}"
                        )
                    )
                return
            if match and not future.done():
                future.set_result(event)

        unsubscribe = self._subscribe_waits(_handler)
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError:
            return None
        finally:
            unsubscribe()

    async def collect_messages(
        self, check: Callable[[MessageReceived], bool], idle_timeout: float
    ) -> list[MessageReceived]:
        """Collect matching messages until ``idle_timeout`` passes unmatched.

        Idle-window semantics ported from the audited container: EVERY match
        resets the window, so a chatty sender keeps the collector alive while
        a quiet one ends it. A raising ``check`` raises :class:`AccountError`
        with the cause (ported audit fix — previously it silently looked like
        "no messages").
        """
        if not isinstance(idle_timeout, (int, float)) or idle_timeout <= 0:
            raise AccountError(f"collect_messages idle_timeout must be > 0, got {idle_timeout!r}")
        # MessageReceived | None: the teardown sentinel wakes parked getters
        queue: asyncio.Queue[MessageReceived | None] = asyncio.Queue()
        failure: list[BaseException] = []

        def _handler(event: Event) -> None:
            if not isinstance(event, MessageReceived) or event.account != self._account:
                return
            try:
                match = bool(check(event))
            except Exception as exc:
                if not failure:
                    failure.append(exc)
                    # stale-start audit: wake the collector NOW — it is
                    # parked inside queue.get() and would otherwise sit
                    # out the full idle window despite the failure. The
                    # sentinel is discarded by the post-get failure check.
                    queue.put_nowait(None)
                return
            if match:
                queue.put_nowait(event)

        unsubscribe = self._subscribe_waits(_handler)
        collected: list[MessageReceived] = []
        try:
            while True:
                if failure:
                    # stale-start audit: checked BEFORE parking on
                    # queue.get — a raising check must surface
                    # immediately, not after the idle window.
                    break
                try:  # each match restarts the idle window
                    event = await asyncio.wait_for(queue.get(), timeout=idle_timeout)
                except TimeoutError:
                    break
                if failure:
                    break  # woken by the failure sentinel, not a match
                if event is None:
                    break  # the sentinel itself (its failure flag races us)
                collected.append(event)
            if failure:
                exc = failure[0]
                raise AccountError(
                    f"collect_messages check failed on account "
                    f"{self._account!r} plugin {self._plugin!r}: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
            return collected
        finally:
            unsubscribe()

    def _subscribe_waits(self, handler: Callable[[MessageReceived], None]) -> Callable[[], None]:
        """Register one per-account message waiter (FINAL-PHASE F1-b′).

        The shared per-account waiter index when wired (one broadcast
        subscription at the manager; waiters are invoked only for
        their own account's events — M/A fan-out), else the unfiltered
        bus subscription (direct-construction tests, unwired stacks).
        ``wait_for_message``, ``collect_messages`` and the expect
        window all route through this one seam.
        """
        if self._waiter_registry is not None:
            return self._waiter_registry.add(self._account, handler)
        return self._bus.subscribe(MessageReceived, handler)

    def expect(
        self,
        check: Callable[[MessageReceived], bool],
        timeout: float,
    ) -> ExpectWindow:
        """Open a send-coupled reactive window (client-capability Track B).

        ``async with ctx.services.expect(check, timeout) as window:`` —
        entering subscribes BEFORE the send runs inside the block, so
        a reply landing during the send's queue wait matches exactly
        like one landing after: the wait_for-after-send race is closed
        by construction, and the framework owns and unwires the waiter
        (no dangling plugin task). ``timeout`` is a total budget from
        entry shared by every await; the window keeps observing the
        account's events until the block exits. See
        :class:`libzentsuite.core.expect.ExpectWindow` for the await
        surface (``match`` / ``collect`` / ``first_of``).
        """
        if not callable(check):
            raise AccountError(
                f"expect check must be callable, got {check!r} (account"
                f" {self._account!r} plugin {self._plugin!r})"
            )
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            raise AccountError(
                f"expect timeout must be > 0, got {timeout!r} (account"
                f" {self._account!r} plugin {self._plugin!r})"
            )
        return ExpectWindow(
            account=self._account,
            plugin=self._plugin,
            check=check,
            timeout=timeout,
            subscribe=self._subscribe_waits,
        )

    # -------------------------------------------------------------- passthru
    def publish(self, event: Event) -> None:
        """Fire-and-forget publish on the shared bus (safe from sync code in a loop)."""
        self._bus.publish_nowait(event)

    async def emit_signal(self, name: str, payload: dict[str, Any] | None = None) -> str:
        """Emit a workspace chain signal (W4, decision 12).

        DURABLE BEFORE RETURN: the outbox row persists first, then this
        acknowledges with the stable ``signal_id`` (consumers dedupe by
        it). The name is BARE — ``<plugin>:<name>`` namespacing is
        added at consumption, so one plugin cannot spoof another's
        signal. Unwired stacks raise honestly (a lost trigger is worse
        than a loud error)."""
        if self._signals is None:
            raise RuntimeError(
                f"signal emission is not configured (plugin {self._plugin!r}"
                " on this stack) — chain triggers need the outbox"
            )
        return await self._signals.accept(self._account, self._plugin, name, payload or {})

    def validate_channel(self, channel_id: int) -> None:
        """Raise :class:`core.errors.TargetGone` when the channel is unusable."""
        self._cache.validate_channel(int(channel_id))

    def describe_channel(self, channel_id: int) -> str:
        """Human-readable channel label (never raises)."""
        return self._cache.describe(int(channel_id))

    # ------------------------------------------------------------ properties
    @property
    def credentials(self) -> Any:
        """Fleet credentials — the OWNER-IDS VIEW, cached on first read.

        The raw .env-holding object never crosses the plugin boundary
        (multi-account isolation: a plugin scoped to account A has no
        business reading account B's DISCORD_TOKEN or the dashboard
        token — audit S4, 2026-12-09). Unwired stays None."""
        if self._credentials_view is None and self._credentials is not None:
            if isinstance(self._credentials, PluginCredentialsView):
                self._credentials_view = self._credentials
            else:
                self._credentials_view = PluginCredentialsView(
                    frozenset(getattr(self._credentials, "owner_user_ids", ()) or ())
                )
        return self._credentials_view

    @property
    def account(self) -> str:
        """Account name this facade belongs to."""
        return self._account

    @property
    def plugin(self) -> str:
        """Plugin name this facade was created for."""
        return self._plugin

    @property
    def settings(self) -> dict[str, Any]:
        """LIVE resolved settings dict — refreshed in place by the plugin manager."""
        return self._settings_dict

    def __repr__(self) -> str:  # debug rendering
        return f"<AccountPluginServices {self._account}:{self._plugin}>"


__all__ = ["AccountPluginServices", "TaskAckRegistry"]
