"""Real Discord client adapter (ported from the audited core/discord_adapter.py).

Bridges the :class:`adapters.base.DiscordClient` protocol to a live
user-account-capable Discord client library (e.g. ``discord.py-self``).

Ported, audit-proven behaviour:
  * the library import is LAZY (inside :meth:`RealDiscordClient.connect`) so
    tests, simulations and CLI dry-runs never require the library;
  * startup errors FAIL the connect instead of silently yielding a session
    with ``user_id=None`` (audit round 2 fix);
  * a client that reports ready without a user id is treated as a bad token;
  * ``cached_snapshot()`` builds EXACTLY from what the live client already
    holds in cache after READY — never a network fetch.

New in the rewrite:
  * library HTTP errors are translated into the shared domain vocabulary
    (:class:`core.errors.ServerRateLimit` / ``AccessDenied`` / ``TargetGone``)
    so the scheduler can react without knowing the library;
  * ``latency_ms`` and the ``Retry-After`` / ``X-RateLimit-Global`` header
    intake required by the send pipeline (INTEGRATION.md).

NOTE: selfbots violate Discord ToS; the framework keeps pacing conservative.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import json
import logging
import math
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from libzentsuite.adapters.base import DiscordMessage
from libzentsuite.adapters.model import _emoji_repr, convert_message
from libzentsuite.core._asyncutil import outer_cancel_pending
from libzentsuite.core.access_manager import DEFAULT_PREFIX_CONFIG
from libzentsuite.core.errors import (
    AccessDenied,
    AccountError,
    CredentialsError,
    ServerRateLimit,
    TargetGone,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    import discord
    from discord.ext import commands as ext_commands

    from libzentsuite.core.credentials import Credentials

LOG = logging.getLogger("libzent.adapter")

#: how long connect() waits for READY before failing (the library's own
#: connect loop retries forever — a black-holed gateway must not hang boot)
CONNECT_TIMEOUT_S = 90.0

#: round-3 F4-1: hard ceiling handed to the library for in-request 429
#: sleeps. UNSET (None — the default, client.py:377) makes HTTPClient sleep
#: ANY ``retry_after`` inside the request (http.py:991-1018) and pre-request
#: bucket sleeps (http.py:521-546), so one pathological 429 could park a
#: scheduler slot for minutes while the adapter's RateLimited mapping stays
#: dead code (it only fires when the cap is set). 30.0 is the fork's own
#: minimum clamp: http.py:637 ``max(30.0, max_ratelimit_timeout)``.
MAX_RATELIMIT_TIMEOUT_S = 30.0


def _library_message_cursor(message_id: int) -> Any:
    """A library Object carrying just the id (the history cursor form).

    The fork's Channel.history accepts before/after as Object(id=N); a
    bare int does not carry the attribute the library reads. Constructed
    INSIDE the function so the lazy discord import boundary is respected.
    """
    import discord

    return discord.Object(id=message_id)


#: round-3 F4-6: the fork's interaction path retries 202s with code
#: 110000-119999 by sleeping ``retry_after`` with NO cap and exempt from
#: max_ratelimit_timeout (http.py:936-948); _wrapped_interaction also waits
#: on the gateway (interactions.py:210-214). Bound one click's total await.
CLICK_TIMEOUT_S = 30.0


# ------------------------------------------------- per-process headers cache
#: M3 (isolation audit S3-3.3/S7-A2): discord.py-self fetches its client
#: properties from a third-party API (cordapi.dolfi.es) on EVERY
#: HTTPClient.startup() — once per account start AND once per reconnect
#: (we build a fresh client per attempt). Under a reconnect cycle that
#: hammers cordapi (which then throttles us onto the STATIC fallback
#: fingerprint — more detectable) and adds up to 3s of latency per attempt.
#: We cache the fetched property DATA process-wide with a TTL; the Headers
#: INSTANCE stays per-client. Round-3 F4-7: every cache HIT is deep-copied
#: and its per-client identity UUIDs (client_launch_id /
#: client_heartbeat_session_id — regenerated per request by the fork's own
#: fallback path, utils.py:1804-1806) are re-rolled so two accounts can
#: never share one fingerprint; the encoded super-properties header is
#: re-encoded to stay consistent with the fresh UUIDs.
_HEADERS_CACHE_TTL = 600.0
#: keys in super_properties that identify ONE client instance (fork:
#: utils.py:1804-1806)
_HEADERS_IDENTITY_KEYS = ("client_launch_id", "client_heartbeat_session_id")
_headers_cache: dict[
    tuple[Any, Any], tuple[float, Any]
] = {}  # (proxy, proxy_auth) -> (monotonic, result)
_headers_cache_lock: asyncio.Lock | None = None
_headers_cache_loop: Any = None  # the loop _headers_cache_lock is bound to
_headers_patch_installed = False


def _headers_lock_for(loop: Any) -> asyncio.Lock:
    """A cache lock bound to the CURRENT loop (round-3 F4-7).

    An asyncio.Lock binds to the first loop that uses it; a module-level
    lock reused from a second ``asyncio.run`` raises RuntimeError inside
    connect(). Recreate the primitive whenever the running loop changes.
    """
    global _headers_cache_lock, _headers_cache_loop
    if _headers_cache_lock is None or _headers_cache_loop is not loop:
        _headers_cache_lock = asyncio.Lock()
        _headers_cache_loop = loop
    return _headers_cache_lock


def _encode_super_properties(properties: dict[str, Any], fallback: str, discord: Any) -> str:
    """b64(JSON) exactly like the fork (utils.py:1813 b64encode(_to_json)).

    Falls back to the cached encoding when anything unexpected happens —
    a re-encode failure must never break connect().
    """
    to_json = getattr(getattr(discord, "utils", None), "_to_json", None)  # pyright: ignore[reportArgumentType,reportGeneralTypeIssues,reportAttributeAccessIssue,reportAssignmentType,reportCallIssue,reportIndexIssue,reportOperatorIssue,reportOptionalMemberAccess,reportOptionalOperand,reportReturnType]  # dynamic boundary
    if to_json is None:

        def to_json(obj: Any) -> str:
            return json.dumps(obj, separators=(",", ":"), ensure_ascii=True)

    try:
        return base64.b64encode(to_json(properties).encode("utf-8")).decode("utf-8")
    except Exception:
        return fallback


def _reidentified_copy(result: tuple[Any, ...], discord: Any) -> tuple[Any, ...]:
    """Deep-copy a cached headers result + re-roll per-client identity.

    The stored dicts are NEVER handed to a second account as-is (fork
    parity: the fallback path regenerates these UUIDs per request,
    utils.py:1804-1806). Non-deepcopyable payloads pass through unchanged
    rather than failing the caller.
    """
    try:
        properties, extra, encoded = result
        properties = copy.deepcopy(properties)
        extra = copy.deepcopy(extra)
    except Exception:
        return result
    fresh = False
    if isinstance(properties, dict):
        for key in _HEADERS_IDENTITY_KEYS:
            if key in properties:
                properties[key] = str(uuid.uuid4())
                fresh = True
    if fresh:
        encoded = _encode_super_properties(properties, encoded, discord)
    return (properties, extra, encoded)


def _install_headers_fetch_cache(discord: Any, ttl: float = _HEADERS_CACHE_TTL) -> None:
    """Wrap ``Headers.get_api_properties`` with a process-wide TTL cache.

    Idempotent; silently skipped when the library layout changes (a missing
    seam must never break connect()).
    """
    global _headers_patch_installed
    if _headers_patch_installed:
        return
    try:
        headers_cls = discord.utils.Headers
        original = headers_cls.get_api_properties  # bound classmethod
    except AttributeError:
        return
    # FINAL-PHASE fix: never WRAP OUR OWN WRAPPER — a second install (a
    # re-import, a test re-run in-process) capturing the cached method as
    # "original" self-deadlocks on the non-reentrant lock. Unwrap to the
    # true original via the marker attribute instead.
    original = getattr(original, "_sm_original", original)
    _headers_patch_installed = True

    async def cached_get_api_properties(
        cls: Any, session: Any, type_: Any, *, proxy: Any = None, proxy_auth: Any = None
    ) -> Any:
        key = (proxy, proxy_auth)
        loop = asyncio.get_running_loop()
        try:
            lock = _headers_lock_for(loop)
        except RuntimeError:
            lock = None  # no running loop: bypass the cache entirely
        if lock is not None:
            # FINAL-PHASE (F8 gap 5): SINGLE-FLIGHT — the fetch runs INSIDE
            # the lock (it previously ran between the read and write
            # windows, so a reconnect storm / cold fleet boot fired up to N
            # concurrent cordapi fetches — exactly the hammering the cache
            # exists to prevent). Waiters already queue on the IdentifyGate,
            # so serializing behind one ~3s fetch is harmless.
            # Round-3: the lock is PER-LOOP (a process-global lock binds to
            # the first loop and breaks every later one) and hits are DEEP
            # COPIES with re-rolled per-client identity UUIDs — a shared
            # frozen properties dict would fingerprint-correlate the whole
            # fleet for the cache TTL.
            async with lock:
                hit = _headers_cache.get(key)
                if hit is not None and loop.time() - hit[0] < ttl:
                    return _reidentified_copy(hit[1], discord)
                result = await original(session, type_, proxy=proxy, proxy_auth=proxy_auth)
                _headers_cache[key] = (loop.time(), _reidentified_copy(result, discord))
                return result
        result = await original(session, type_, proxy=proxy, proxy_auth=proxy_auth)
        return result

    cached_get_api_properties._sm_original = (  # type: ignore[attr-defined]  # unwrap-marker seam
        original
    )

    try:
        headers_cls.get_api_properties = classmethod(cached_get_api_properties)
    except (AttributeError, TypeError):  # pragma: no cover - exotic layouts
        _headers_patch_installed = False


_MESSAGE_DEDUP_WINDOW_S = 120.0
_MESSAGE_DEDUP_MAX = 512

#: round-3 F4-3: the fork dispatches BOTH the raw_* payload event and the
#: cached-only rich event for cached messages, raw FIRST (state.py:1848→1850
#: delete, 1877→1882 edit, 1927→1937 reaction). The raw handler publishes
#: and marks a key; the rich handler suppresses itself when the key was
#: marked inside this window (same gateway dispatch, one loop turn apart —
#: 5s is generous and never suppresses distinct rapid gateway bursts).
_RICH_EVENT_DEDUP_WINDOW_S = 5.0

#: the fork dispatches 'disconnect' BEFORE its own backoff+RESUME retry —
#: forwarding those verbatim tears the account down (and burns IDENTIFYs)
#: for drops the library survives seconds later. A disconnect is only
#: forwarded to the manager when no on_resumed landed inside this window
#: (fatal close codes bypass the debounce entirely).
_DISCONNECT_FORWARD_DELAY_S = 5.0

#: gateway close codes that make reconnecting pointless (auth/intent
#: class): 4004 authentication failed, 4010/4011/4012 disqualified
#: intents/bot, 4013 invalid API version, 4014 disallowed intents.
#: Revoked-token accounts must stand down instead of reconnect-looping.
_FATAL_CLOSE_CODES = frozenset({4004, 4010, 4011, 4012, 4013, 4014})

#: ChannelType names (lowercased) that count as TEXT channels for the
#: picker snapshot: regular text + announcement/news channels (both are
#: message surfaces); categories/voice/stage/forum are skipped.
_TEXT_CHANNEL_TYPES = ("text", "news")


def _header(headers: Any, name: str) -> str | None:
    """Case-tolerant header lookup (library header dicts vary in casing)."""
    if not headers:
        return None
    try:
        value = headers.get(name)
        if value is None:
            value = headers.get(name.lower())
        return value if isinstance(value, str) else None
    except Exception:
        return None


class RealDiscordClient:
    """DiscordClient protocol implementation over a lazily imported library."""

    def __repr__(self) -> str:  # FINAL-PHASE (F7): explicit redacting repr —
        # the token lives in self._token; the default object repr is safe
        # today, but a dataclass refactor or vars()-style debugging would
        # leak it into tracebacks/benchmark output.
        return (
            f"<RealDiscordClient account={self._account!r}"
            f" user_id={self.user_id!r} connected="
            f"{bool(getattr(self._client, 'ws', None))}>"
        )

    def __init__(
        self,
        token: str,
        logger: logging.Logger | None = None,
        identify_gate: IdentifyGate | None = None,
        command_prefix: str | None = None,
        owner_ids: frozenset[int] = frozenset(),
        prefix_mode: str = "mention",
        prefix_symbol: str = "",
        prefix_provider: Any = None,
        access_checker: Any | None = None,
        audit_recorder: Any = None,  # core.audit.AuditRecorder (C1)
    ) -> None:
        self._token = token
        self._discord: Any = None  # the discord module (set in connect)
        self._client: discord.Client | None = None  # the live Client instance (fork-typed)
        self._ready = asyncio.Event()
        self._startup_error: Exception | None = None
        #: optional direct-limiter seam for the throttle bridge — set by
        #: external wiring (tests); None means bus-only reporting
        self._limiter: Any = None
        self._connect_aborted = False  # stop()/disconnect raced a pending connect
        self._zombie_tasks: set[asyncio.Task[None]] = set()  # un-reaped run tasks (strong refs)
        self._run_task: asyncio.Task[None] | None = None  # strong ref (see connect)
        self._logger = logger or LOG
        #: self-command prefix ("" = disabled; "@me" = when_mentioned).
        #: When set, the adapter builds an ext.commands Bot in self_bot
        #: mode: the account's OWN messages become invocable commands,
        #: other users' messages are skipped by the library's check.
        self._command_prefix = command_prefix or ""
        #: owner gate for self-commands (LEGACY env path — kept for
        #: unwired stacks; the authoritative gate is access_checker)
        self._owner_ids = frozenset(owner_ids or ())
        #: per-account prefix configuration from the admin panel:
        #: mode "mention" | "symbol" | "both" (default mention). Resolved
        #: against the env default: symbol/both REQUIRE a symbol; when
        #: the mode is mention (or unset) the env/@me default applies.
        self._prefix_mode = prefix_mode or "mention"
        self._prefix_symbol = prefix_symbol or ""
        #: live per-message prefix source (the fork calls
        #: command_prefix(bot, message) per message, so a callable here
        #: makes adminprefix mutations take effect on the LIVE account
        #: without a rebuild — the provider reads the AccessManager's
        #: warmed cache, never the DB)
        self._prefix_provider = prefix_provider
        #: library prefix helpers captured at build (when_mentioned /
        #: when_mentioned_or) for the per-message resolution
        self._prefix_helpers: tuple[Any, ...] = ()
        #: async (account, invoker_id) -> bool — the AccessManager's
        #: can_invoke (per-account list + admin bypass, fail-closed).
        #: When wired it REPLACES the env owner-ids gate entirely.
        self._access_checker = access_checker
        #: the C1 command-audit seam — before_invoke records one row
        #: per authorized invocation (None on unwired stacks)
        self._audit = audit_recorder
        self._identify_gate = identify_gate  # shared per process (factory-owned)
        #: best-effort account label for domain error messages (set by factory)
        self._account = ""
        #: self-command registry state: name -> spec (latest published set)
        #: and the names currently registered on the Bot (rebuild diffing)
        #: wall-clock anchor for the `pg` uptime stat (set at READY)
        self._connected_since: float | None = None
        #: callbacks assigned by the account manager BEFORE connect()
        self.on_message: Callable[[DiscordMessage], None] | None = None
        self.on_disconnect: Callable[[str], None] | None = None
        # declared here so the adapter satisfies its own protocol contract
        # (adapters/base.py) even when wired by someone other than the
        # account manager — reading an undeclared attr would raise inside
        # library dispatch, which logs-and-swallows => silently dropped
        # edit/delete/reaction events (isolation audit K17)
        self.on_message_edit: Callable[..., None] | None = None
        self.on_message_delete: Callable[..., None] | None = None
        self.on_reaction: Callable[..., None] | None = None
        self.user_id: int | None = None
        #: session liveness (SimClient parity): True only between a
        #: successful connect() and the terminal exit of the client run /
        #: disconnect() — gateway drops do NOT flip it (the library
        #: auto-resumes and keeps accepting REST traffic)
        self.connected: bool = False
        self._seen_messages: dict[int, float] = {}
        #: raw/rich double-dispatch suppression keys (see
        #: _RICH_EVENT_DEDUP_WINDOW_S) — key -> loop-monotonic timestamp
        self._seen_event_keys: dict[tuple[Any, ...], float] = {}
        #: structured gateway close code of the LAST disconnect dispatch
        #: (int or None) — the parallel-attribute exposure of item 4: the
        #: reason string stays human text plus a 'close=NNNN' sentinel,
        #: while this attribute carries the code for future manager
        #: classification without string parsing
        self.last_close_code: int | None = None
        #: True once a close code in _FATAL_CLOSE_CODES was observed: the
        #: credential/intent class is broken, the account must stand down
        #: instead of reconnect-looping (manager reads this later)
        self.fatal_close: bool = False
        #: debounced disconnect forwarding (see _DISCONNECT_FORWARD_DELAY_S):
        #: the pending reason and the debounce task (strong ref — the loop
        #: only weak-references tasks; cancelled by on_resumed/disconnect())
        self._disconnect_pending_reason: str | None = None
        self._disconnect_debounce: asyncio.Task[None] | None = None
        #: identify-gate slot accounting: counted once at connect(),
        #: released once at permanent teardown (release-once guard — see
        #: IdentifyGate.release)
        self._gate_counted = False

    def _message_already_seen(self, message_id: Any) -> bool:
        """True when this inbound id arrived recently (gateway RESUME replay).

        The window is per client instance on purpose: the account manager
        builds a FRESH client per reconnect (new IDENTIFY, new session —
        no replay), while the library's own auto-resume happens inside ONE
        client instance where Discord re-delivers unacked dispatches.
        """
        if message_id is None:
            return False
        now = asyncio.get_running_loop().time()
        seen = self._seen_messages
        if len(seen) >= _MESSAGE_DEDUP_MAX:
            cutoff = now - _MESSAGE_DEDUP_WINDOW_S
            for mid in [m for m, t in seen.items() if t < cutoff]:
                del seen[mid]
            if len(seen) >= _MESSAGE_DEDUP_MAX:
                # capacity with all entries still young: evict
                # OLDEST-BY-TIMESTAMP (keep the newest half). Clearing the
                # whole window re-published every replayed dispatch after a
                # >512-message burst RESUME — exactly the burst the window
                # exists to absorb (audit fix).
                for mid in sorted(seen, key=lambda m: seen[m])[: len(seen) // 2]:
                    del seen[mid]
        if message_id in seen:
            seen[message_id] = now
            return True
        seen[message_id] = now
        return False

    def _mark_event_key(self, key: tuple[Any, ...]) -> bool:
        """Record an event key; True when the SAME key was already recorded
        inside the dedup window (raw/rich double-dispatch suppression).

        Call AFTER a successful publish: a callback that raised leaves the
        key unmarked so the sibling handler can still deliver the event.
        """
        now = asyncio.get_running_loop().time()
        seen = self._seen_event_keys
        if len(seen) >= _MESSAGE_DEDUP_MAX:
            cutoff = now - _RICH_EVENT_DEDUP_WINDOW_S
            for stale in [k for k, t in seen.items() if t < cutoff]:
                del seen[stale]
        previous = seen.get(key)
        seen[key] = now
        return previous is not None and now - previous < _RICH_EVENT_DEDUP_WINDOW_S

    def _publish_raw_reaction(self, kind: str, payload: Any) -> None:
        """RawReactionActionEvent -> the on_reaction callback shape.

        Fires for EVERY reaction dispatch (cached or not — state.py:1927
        dispatches raw_reaction_add unconditionally, 1937 gates the rich
        one on the message cache), which is what makes kakera reactions on
        old/restart-surviving messages visible at all.
        """
        if self.on_reaction is None:
            return
        user_id = getattr(payload, "user_id", None)
        if user_id is None or user_id == self.user_id:
            return
        emoji_text = _emoji_repr(getattr(payload, "emoji", None))
        self.on_reaction(
            kind,
            getattr(payload, "message_id", None),
            getattr(payload, "channel_id", None),
            getattr(payload, "guild_id", None),
            user_id,
            emoji_text,
            payload,
        )
        self._mark_event_key(
            ("reaction", kind, getattr(payload, "message_id", None), user_id, emoji_text)
        )

    # ------------------------------------------------------------ labelling
    @property
    def account(self) -> str:
        """Best-effort account name (used to enrich AccessDenied reasons)."""
        return self._account

    @account.setter
    def account(self, name: str) -> None:
        self._account = str(name or "")

    def _build_library_bot(self, discord: Any) -> ext_commands.Bot:
        """The ONE library construction: ext.commands.Bot, user_bot mode.

        Contained by contract (audit fix): any TypeError from the
        construction becomes the AccountError connect() promises — the
        old blind retry assumed max_ratelimit_timeout was the only
        possible offender and let any OTHER TypeError escape uncaught.
        The plain-Client fallback is gone with the construction fork:
        the Bot is a Client, and accounts without a configured prefix
        resolve the mention default instead of losing the COG surface.
        """
        from discord.ext import commands as _ext_commands

        prefix = self._dynamic_prefix(_ext_commands)
        try:
            return _ext_commands.Bot(
                command_prefix=prefix,
                user_bot=True,
                owner_ids=set(self._owner_ids),
                max_ratelimit_timeout=MAX_RATELIMIT_TIMEOUT_S,
                **self._fork_memory_options(),
            )
        except TypeError as exc:
            raise AccountError(
                f"discord client library rejected the Bot construction "
                f"({exc!r}) — incompatible layout or configuration"
            ) from exc

    # ------------------------------------------------------------- lifecycle
    def _resolve_prefix(self, _ext_commands: Any) -> str | Callable[[Any, Any], Any]:
        """Resolve THIS account's command prefix form from the
        admin-panel config (mode mention/symbol/both) over the env
        default. Build-time view — see :meth:`_dynamic_prefix` for the
        per-message form the live Bot consumes."""
        mode = (self._prefix_mode or "mention").lower()
        env_prefix = self._command_prefix
        when_mentioned = _ext_commands.when_mentioned
        if mode == "symbol" and self._prefix_symbol:
            return self._prefix_symbol
        if mode == "both" and self._prefix_symbol:
            combined: Callable[[Any, Any], Any] = _ext_commands.when_mentioned_or(
                self._prefix_symbol
            )
            return combined
        # mention (default) or unresolvable custom -> mentionable form
        if env_prefix == "@me":
            mention_form: Callable[[Any, Any], Any] = when_mentioned
            return mention_form
        return env_prefix if env_prefix else when_mentioned

    def _current_prefix_config(self) -> tuple[str, str]:
        """The LATEST prefix config: the wired provider first (the
        AccessManager's warmed cache — updated on every adminprefix
        mutation), falling back to the build-time snapshot (unwired
        stacks and direct-construction tests)."""
        if self._prefix_provider is not None:
            try:
                cfg = self._prefix_provider()
            except Exception:
                cfg = None
            if isinstance(cfg, dict) and cfg.get("prefix_mode"):
                return str(cfg.get("prefix_mode", "mention")), str(cfg.get("prefix_symbol", ""))
        return (self._prefix_mode or "mention").lower(), self._prefix_symbol or ""

    def _dynamic_prefix(self, _ext_commands: Any) -> Callable[[Any, Any], Any]:
        """THE per-message prefix callable (the fork's contract:
        ``command_prefix(bot, message)`` is invoked and awaited on
        EVERY message). Reads the latest config through
        :meth:`_current_prefix_config` — a cache read, no I/O — so an
        ``adminprefix`` mutation takes effect on the NEXT message of
        the live account, with no rebuild."""
        when_mentioned = _ext_commands.when_mentioned
        when_mentioned_or = _ext_commands.when_mentioned_or
        self._prefix_helpers = (when_mentioned, when_mentioned_or)
        client = self

        def _prefix(bot: Any, message: Any) -> Any:
            mode, symbol = client._current_prefix_config()
            if mode == "symbol" and symbol:
                return symbol
            if mode == "both" and symbol:
                return when_mentioned_or(symbol)(bot, message)
            # mention (default) or unresolvable custom -> mentionable
            env_prefix = client._command_prefix
            if env_prefix and env_prefix != "@me":
                return env_prefix
            return when_mentioned(bot, message)

        return _prefix

    def _fork_memory_options(self) -> dict[str, Any]:
        """better.py-self constructor options shared by the Bot and plain
        Client paths: memory-bounded caches (LRU eviction — evicted members
        re-cache on message/mention), a frozen startup object graph after
        READY (fewer GC pauses on large accounts), a dispatch-backlog
        warning threshold (slow handlers become visible instead of silently
        queueing), and on-disk cache persistence for fast warm restarts.

        The snapshot holds the raw READY payload, so the library writes it
        owner-only (0600, atomic rename) next to the rest of our runtime
        state. ``persistence_max_age`` bounds staleness to one day: a warm
        cache is worth replaying only for quick restart cycles, and the
        parent directory is ensured here because the library's atomic
        writer requires it to exist rather than creating it. Persistence
        is keyed to the account name — with none set (pre-manager test
        constructions) the option is omitted entirely."""
        options: dict[str, Any] = {
            "max_member_cache": 500,
            "max_total_member_cache": 5000,
            "max_thread_cache": 200,
            "max_total_thread_cache": 1000,
            "gc_freeze": True,
            "dispatch_backlog_warning": 500,
        }
        if self._account:
            persistence_dir = Path("state")
            persistence_dir.mkdir(parents=True, exist_ok=True)
            options["persistence_path"] = persistence_dir / f"{self._account}-cache.bin"
            options["persistence_max_age"] = 86400.0
        return options

    async def connect(self) -> None:
        """Import the library, wire callbacks, start the client, await ready.

        Raises:
            AccountError: library missing, client failed to start, or the
                client connected without a user id (bad token).
        """
        # idempotency (audit fix): a second invocation while a first is
        # pending (live _run_task) or a client is already built would
        # silently orphan the first run task — its finally then sets the
        # NEW ready event while the orphan gets garbage-collected mid-run
        # with unclosed sessions.
        if (self._run_task is not None and not self._run_task.done()) or self._client is not None:
            raise AccountError(
                "live client already connected/connecting — disconnect() "
                "before starting another session"
            )
        try:
            import discord  # the discord.py-self fork (ships py.typed)
        except ImportError as exc:
            raise AccountError(
                "live mode requires a user-account-capable discord client "
                "library (e.g. pip install discord.py-self)"
            ) from exc
        self._discord = discord
        # discord.py-self 2.x removed Intents (user accounts don't use
        # them) — construct plainly (round-3 F4-8: the old intents=None
        # fallback was dead code; the kwarg is silently swallowed by
        # ConnectionState's **options sink). max_ratelimit_timeout is
        # explicit (round-3 F4-1): unset, the library sleeps ANY 429
        # retry_after in-request (http.py:991-1018) and our
        # RateLimited→ServerRateLimit mapping can never fire — the pinned
        # discord.py-self 2.1.0 accepts the kwarg (min-clamped at 30 by
        # http.py:637); the plain-Client TypeError fallback below covers
        # only exotic/test layouts without it, while the Bot construction
        # is fully contained (TypeError -> AccountError, no blind retry).
        # placeholder — replaced below
        # ONE construction, always the Bot (refactored 2026-11-17): the
        # pre-cog-era split — plain Client when no prefix/access was
        # configured — silently denied those accounts a plugin COG
        # surface (add_cog does not exist on plain Client). The Bot IS a
        # Client; the command machinery idles when nothing matches, and
        # user_bot is the correct mode regardless: ANY owner may command
        # the account (the multi-account model), _skip_check lets every
        # message reach dispatch, and ownership is enforced by OUR
        # invoker gate — fail-closed.
        self._client = self._build_library_bot(discord)
        if self._identify_gate is not None:
            # K8: shadowing the instance method is the library-sanctioned
            # extension point (see Client.before_identify_hook) — every
            # IDENTIFY this client sends goes through the shared per-IP gate.
            self._client.before_identify_hook = (  # type: ignore[method-assign]  # the fork's hook seam
                self._identify_gate.acquire
            )
        _install_headers_fetch_cache(discord)
        # SELF-COMMAND layer: when a prefix is configured, use the
        # library's ext.commands Bot in user_bot mode — ANY owner from
        # OWNER_USER_IDS (including a different framework account's
        # user) can invoke commands on this account; the adapter's
        # Bot-level invoker gate (allowed_invoker_async) enforces
        # ownership fail-closed (non-owners get no reply at all). The
        # plugin EVENT path keeps the
        # self-echo filter below: a command never becomes a plugin
        # event, and a plugin's own output never re-triggers anything.
        self._install_command_layer(discord)
        self._ready = asyncio.Event()
        self._startup_error = None
        # fresh-session close-code state (a reconnecting client instance
        # never re-enters connect(), but reset defensively anyway)
        self.last_close_code = None
        self.fatal_close = False
        self._cancel_disconnect_debounce()
        if self._identify_gate is not None:
            # this client now occupies one identify-gate slot (released
            # once at permanent teardown — see _run/disconnect)
            self._gate_counted = True

        # the command-layer module, imported ONCE per connect and closed
        # over by the event handlers — the old per-message import inside
        # on_message was sys.modules-hit overhead on the highest-frequency
        # handler (audit 4.2, 2026-12-10)
        from discord.ext import commands as _commands_mod

        @self._client.event
        async def on_ready() -> None:
            user = self._client.user if self._client is not None else None
            if user is not None:  # the fork fires READY with a session user
                self.user_id = user.id
            self._ready.set()

        @self._client.event
        async def on_error(event_method: str, *args: Any) -> None:
            # without this, handler exceptions die on the library's own
            # logger (raw stderr) — invisible to LogService/the dashboard
            try:
                import traceback

                self._logger.error(
                    "discord event handler %s failed: %s",
                    event_method,
                    traceback.format_exception_only(*sys.exc_info()[:2])[-1].strip(),
                )
                self._logger.debug("handler traceback:", exc_info=True)
            except Exception:
                pass

        @self._client.event
        async def on_disconnect() -> None:
            # Debounced + close-code-aware loss handling (audit fixes):
            # the fork dispatches 'disconnect' BEFORE its own backoff +
            # RESUME retry, so a verbatim forward tore the manager down
            # for drops the library itself survives. See
            # _handle_gateway_disconnect for the classification.
            self._handle_gateway_disconnect()

        @self._client.event
        async def on_resumed() -> None:
            # the fork RESUMED the session inside THIS client: any pending
            # debounced loss forward is moot (the replay window survived)
            self._cancel_disconnect_debounce()

        @self._client.event
        async def on_message(message: Any) -> None:
            # SELF-COMMAND path: when the command layer is active, route
            # every message through process_commands — user_bot mode lets
            # the library hand EVERY message to dispatch (its _skip_check
            # never skips), and ownership is enforced per-invocation by
            # the Bot-level _invoker_gate check, so random
            # users can never fire a command (fail-closed).
            # This runs BEFORE the self-echo filter: commands and events
            # are SEPARATE paths (a command never becomes a plugin event,
            # and the account's own output never re-triggers plugins).
            client = self._client
            if isinstance(client, _commands_mod.Bot):  # always ours, always a Bot
                try:
                    ctx = await client.get_context(message)
                    if ctx.command is not None:
                        # COMMAND TRAFFIC: dispatch through the gated Bot
                        # path and STOP — another authorized user's plugin
                        # command must never ALSO become a plugin event
                        # (the separation this comment promises; PR review
                        # round 2, 2026-11-18)
                        await client.invoke(ctx)
                        return
                except Exception:
                    self._logger.debug("self-command dispatch failed", exc_info=True)
            if self.on_message is None or message.author.id == self.user_id:
                return
            if self._message_already_seen(message.id):
                return
            # RICH BOUNDARY: capture everything the event already holds
            # (embeds/components/attachments/reactions/reference/author/
            # channel/guild/created_at + the runtime-only raw handle) in ONE
            # non-blocking conversion — plugins never re-fetch it (§15)
            self.on_message(
                convert_message(
                    message,
                    dm=isinstance(message.channel, self._discord.DMChannel),
                    viewer_id=self.user_id,
                )
            )

        @self._client.event
        async def on_message_edit(before: Any, after: Any) -> None:
            # others-only (audit fix, raw-path parity): self-authored
            # edits never echo back — the INVERTED old filter published
            # ONLY self-authored events, leaving the _mark_event_key
            # dedup guard below dead code (the raw handler already
            # skips self-authored dispatches).
            if self.on_message_edit is None or after.author.id == self.user_id:
                return
            if self._mark_event_key(("edit", after.id)):
                return  # the raw handler already published this dispatch
            self.on_message_edit(
                convert_message(after, dm=isinstance(after.channel, self._discord.DMChannel))
            )

        @self._client.event
        async def on_message_delete(message: Any) -> None:
            # others-only (audit fix — see on_message_edit)
            if self.on_message_delete is None or message.author.id == self.user_id:
                return
            if self._mark_event_key(("delete", message.id)):
                return  # the raw handler already published this dispatch
            guild = getattr(message, "guild", None)
            self.on_message_delete(
                message.id,
                message.channel.id,
                getattr(guild, "id", None) if guild else None,
                message,
            )

        @self._client.event
        async def on_reaction_add(reaction: Any, user: Any) -> None:
            # others-only (audit fix — see on_message_edit)
            if self.on_reaction is None or user.id == self.user_id:
                return
            message = reaction.message
            emoji_text = _emoji_repr(reaction.emoji)
            if self._mark_event_key(("reaction", "add", message.id, user.id, emoji_text)):
                return  # the raw handler already published this dispatch
            guild = getattr(message, "guild", None) or getattr(
                getattr(message, "channel", None), "guild", None
            )
            self.on_reaction(
                "add",
                message.id,
                message.channel.id,
                getattr(guild, "id", None) if guild else None,
                user.id,
                emoji_text,
                (reaction, user),
            )

        @self._client.event
        async def on_reaction_remove(reaction: Any, user: Any) -> None:
            # others-only (audit fix — see on_message_edit)
            if self.on_reaction is None or user.id == self.user_id:
                return
            message = reaction.message
            emoji_text = _emoji_repr(reaction.emoji)
            if self._mark_event_key(("reaction", "remove", message.id, user.id, emoji_text)):
                return  # the raw handler already published this dispatch
            guild = getattr(message, "guild", None) or getattr(
                getattr(message, "channel", None), "guild", None
            )
            self.on_reaction(
                "remove",
                message.id,
                message.channel.id,
                getattr(guild, "id", None) if guild else None,
                user.id,
                emoji_text,
                (reaction, user),
            )

        # ------------------------------------------------ raw (uncached) events
        # Round-3 F4-3: the rich handlers above fire ONLY for cached
        # messages (state.py:1848-1937; the cache is bounded at 1000 and
        # EMPTY after a restart) — precisely the old-message kakera
        # reaction events this framework feeds on would be silently
        # missed. The fork dispatches raw_* for EVERY dispatch, raw FIRST,
        # so the raw handlers below are the primary publishers and the
        # rich ones suppress as duplicates (see _mark_event_key).

        @self._client.event
        async def on_raw_message_edit(payload: Any) -> None:
            if self.on_message_edit is None:
                return
            message = getattr(payload, "message", None)
            if message is None:
                return
            author = getattr(message, "author", None)
            if author is not None and getattr(author, "id", None) == self.user_id:
                return
            self.on_message_edit(
                convert_message(
                    message,
                    dm=isinstance(getattr(message, "channel", None), self._discord.DMChannel),
                )
            )
            self._mark_event_key(("edit", payload.message_id))

        @self._client.event
        async def on_raw_message_delete(payload: Any) -> None:
            if self.on_message_delete is None:
                return
            cached = getattr(payload, "cached_message", None)
            # self-authored deletes stay filtered when the cache can tell;
            # for UNCACHED deletes the author is unknowable and the event
            # MUST still flow (that is the entire point of the raw path)
            author = getattr(cached, "author", None)
            if author is not None and getattr(author, "id", None) == self.user_id:
                return
            self.on_message_delete(
                payload.message_id,
                payload.channel_id,
                getattr(payload, "guild_id", None),
                cached,
            )
            self._mark_event_key(("delete", payload.message_id))

        @self._client.event
        async def on_raw_reaction_add(payload: Any) -> None:
            self._publish_raw_reaction("add", payload)

        @self._client.event
        async def on_raw_reaction_remove(payload: Any) -> None:
            self._publish_raw_reaction("remove", payload)

        # keep a STRONG reference: the loop only weak-references tasks, so
        # an unreferenced client task can be garbage-collected mid-run, and
        # disconnect() needs the handle to cancel it
        self._run_task = asyncio.get_running_loop().create_task(self._run())
        try:
            # bounded ready wait: the library's connect loop retries forever
            # (a black-holed gateway would hang start()/--start-all boot)
            await asyncio.wait_for(self._ready.wait(), timeout=CONNECT_TIMEOUT_S)
            # AUDIT FIX (ported): startup failures must FAIL the connect
            # instead of silently yielding a session with user_id=None
            if self._startup_error is not None:
                raise AccountError(f"live client failed to start: {self._startup_error}")
            if self.user_id is None:
                if self._connect_aborted:  # stop()/disconnect raced us:
                    raise ConnectionError(  # NOT an auth-shaped failure
                        "live client connect aborted by a concurrent stop"
                    )
                raise AccountError("live client connected without a user (bad token?)")
        except TimeoutError:
            await self._cancel_run_task()
            await self._close_library_client()
            raise AccountError(
                f"live client did not become ready within "
                f"{CONNECT_TIMEOUT_S:.0f}s (network down or gateway unreachable)"
            ) from None
        except BaseException:
            # K7 (isolation audit S10-C5): a cancelled/failed connect must
            # close the LIBRARY client too — reaping only the _run task
            # leaves the aiohttp/curl sessions (and any half-open gateway)
            # unreaped; Client.close() is the sanctioned teardown.
            # half-open clients can throw on close
            with contextlib.suppress(Exception):
                await self._client.close()
            await self._cancel_run_task()  # no orphaned client task
            await self._close_library_client()  # aiohttp/curl session leak
            raise
        self._connect_aborted = False
        self.connected = True
        self._connected_since = time.monotonic()  # `pg` uptime anchor
        self._logger.info("live client connected as user %s", self.user_id)

    async def _close_library_client(self) -> None:
        """Close the library client's HTTP sessions (best-effort)."""
        client = self._client
        if client is None:
            return
        try:
            await client.close()
        except Exception as exc:
            self._logger.debug("library client close raised %s", exc)

    def _handle_gateway_disconnect(self) -> None:
        """Classify one gateway 'disconnect' dispatch and route it.

        * the close code is sniffed off the websocket (discord.py-self
          only sets ws._close_code when IT closes; a remote CLOSE frame
          lands on the underlying socket) and exposed STRUCTURED on
          ``self.last_close_code`` (the reason string also carries a
          machine-parseable ``close=NNNN`` sentinel);
        * fatal codes (4004/4010-4014, the auth/intent class) set
          ``self.fatal_close`` and forward IMMEDIATELY — the account
          must stand down, not reconnect-loop a revoked token;
        * a dispatch while ``not self.connected`` (startup) is dropped:
          connect()'s AccountError owns reporting startup failures;
        * everything else is DEBOUNCED: the fork dispatches 'disconnect'
          before its own backoff+RESUME retry, so the forward only
          happens when no on_resumed lands inside
          ``_DISCONNECT_FORWARD_DELAY_S``.
        """
        ws = getattr(self._client, "ws", None)
        code = getattr(ws, "close_code", None)
        if code is None:
            code = getattr(ws, "_close_code", None)
        if code is None:
            code = getattr(getattr(ws, "socket", None), "close_code", None)
        self.last_close_code = code if isinstance(code, int) else None
        fatal = self.last_close_code in _FATAL_CLOSE_CODES
        if fatal:
            self.fatal_close = True
        reason = (
            "gateway closed"
            if self.last_close_code is None
            else f"gateway closed (close={self.last_close_code})"
        )
        if fatal:
            reason += " fatal"
        if not self.connected:
            return  # startup failure: connect()'s AccountError reports it
        if fatal:
            self._cancel_disconnect_debounce()
            self._forward_disconnect(reason)
            return
        self._schedule_disconnect_debounce(reason)

    def _cancel_disconnect_debounce(self) -> None:
        """Drop any pending debounced forward (resume landed / teardown)."""
        task, self._disconnect_debounce = self._disconnect_debounce, None
        self._disconnect_pending_reason = None
        if task is not None and not task.done():
            task.cancel()

    def _schedule_disconnect_debounce(self, reason: str) -> None:
        """Arm the loss forward: fire only if no resume lands in time."""
        self._cancel_disconnect_debounce()
        self._disconnect_pending_reason = reason
        # strong ref on self (the loop only weak-references tasks) — the
        # same discipline as _run_task/_zombie_tasks
        self._disconnect_debounce = asyncio.get_running_loop().create_task(
            self._disconnect_debounce_run()
        )

    async def _disconnect_debounce_run(self) -> None:
        try:
            await asyncio.sleep(_DISCONNECT_FORWARD_DELAY_S)
        except asyncio.CancelledError:
            raise
        reason, self._disconnect_pending_reason = self._disconnect_pending_reason, None
        self._disconnect_debounce = None
        if reason is not None:
            self._forward_disconnect(reason)

    def _forward_disconnect(self, reason: str) -> None:
        if self.on_disconnect is None:
            return
        try:
            self.on_disconnect(reason)
        except Exception:
            # a manager-side callback bug must never kill the debounce task
            self._logger.exception("on_disconnect callback failed")

    def _flush_pending_disconnect(self) -> None:
        """Forward a pending debounced loss NOW — the client run exited,
        so no RESUME can land anymore (prompt terminal reporting)."""
        reason = self._disconnect_pending_reason
        self._cancel_disconnect_debounce()
        if reason is not None:
            self._forward_disconnect(reason)

    def _release_identify_slot(self) -> None:
        """Return this client's identify-gate slot (permanent teardown).

        Counted once per client in connect(); the guard flag makes the
        release idempotent across _run's exit and disconnect() so a
        reconnect cycle (fresh client per attempt) never ratchets the
        gate's ``expected`` down below the live fleet.
        """
        if self._identify_gate is None or not self._gate_counted:
            return
        self._gate_counted = False
        try:
            self._identify_gate.release()
        except Exception:
            self._logger.debug("identify gate release failed", exc_info=True)

    async def _run(self) -> None:
        """Run the client until it exits; capture startup errors for connect()."""
        client = self._client
        if client is None:  # connect() builds the client before _run
            raise AccountError("client was never built before run")
        try:
            await client.start(self._token)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # startup failures must surface via connect()
            self._logger.error("live client terminated: %s", exc)
            if self.fatal_close:
                self._logger.error(
                    "terminal gateway close code %s (fatal auth/intent "
                    "class) — the account must stand down",
                    self.last_close_code,
                )
            self._startup_error = exc
        finally:
            self.connected = False  # start() returned: the session is over
            self._ready.set()
            self._release_identify_slot()
            self._flush_pending_disconnect()

    async def _cancel_run_task(self) -> None:
        """Cancel + reap the background client task (idempotent)."""
        task, self._run_task = self._run_task, None
        if task is None or task.done():
            return
        self._connect_aborted = True  # connect() must not misread this as
        task.cancel()  # a bad token (auth-shaped AccountError)
        try:
            await asyncio.wait_for(asyncio.shield(task), 2.0)
        except asyncio.CancelledError:
            if outer_cancel_pending():
                raise  # OUR caller was cancelled: never eat it
        except (TimeoutError, Exception):
            # reap window exhausted: keep a strong ref so the still-running
            # task cannot be garbage-collected mid-flight
            self._zombie_tasks.add(task)
            task.add_done_callback(self._zombie_tasks.discard)

    def _install_command_layer(self, discord: Any) -> None:
        """Register the self-command surface on the ext.commands Bot.

        The Bot runs in user_bot mode: dispatch receives messages from
        EVERYONE, and each invocation is gated on the actual TYPER being
        an allowed invoker (allowed_invoker_async — fail-closed on an
        empty owner set or an unknown invoker). Any owner can command
        any framework account; non-owners get no reply at all.

        The gate is installed as a Bot-level check (``bot.add_check``):
        the library evaluates global checks in ``Command.prepare`` via
        ``can_run`` BEFORE argument parsing, so an unauthorized invocation
        never spends parsing work and surfaces as a CheckFailure to
        on_command_error (which drops it silently — the gate itself logs
        the rejection at debug).

        The concrete verb set comes from the process-wide self-command
        converged cog surface (the attached plugins' COGs only): the
        plugin manager publishes an account's (assigned ∧ enabled)
        commands there and this layer rebuilds its Bot registrations from
        whatever is current — framework verbs (help/pg/say) plus every
        plugin-declared command (a one-liner ``COMMANDS`` entry). There
        are no legacy trigger pass-throughs: every verb is a registry
        command.

        Unknown commands (anything after the prefix that isn't registered)
        are silently ignored — they do NOT reach the event bus.
        """
        from discord.ext import commands as ext_commands

        bot = self._client
        assert isinstance(bot, ext_commands.Bot)  # _build made a Bot (commands on)
        adapter = self

        # global check: evaluated once per invocation, before parsing
        bot.add_check(self._bot_invoker_gate)

        # C1: the audit hook — after checks pass, before the callback
        # (the authorization / audit / execution separation at the
        # library's own seam). Runs for EVERY command: the hub's verbs
        # and plugin cogs alike — one AuditRecorder row per authorized
        # invocation (command | invoker in the note).
        #
        # roadmap #4 rides the SAME registration: better.py-self's
        # before_invoke ASSIGNS one callback (it does not append), so
        # audit + service injection must share the single hook — a
        # second registration would silently stop the audit
        # (CodeRabbit pre-review 2026-11-17).
        @bot.before_invoke
        async def _audit_and_lift_services(ctx: ext_commands.Context[Any]) -> None:
            if self._audit is not None:
                self._audit.record(
                    account=self._account or "",
                    direction="chat",
                    action=str(getattr(getattr(ctx, "command", None), "qualified_name", "?")),
                    note=f"invoker={getattr(getattr(ctx, 'author', None), 'id', None)}",
                )
            # lift the cog's paced facade onto the context — ctx.services
            # is the documented plugin command seam. The toolbox is
            # (account, plugin)-bound at attach time; this hook only
            # reads it, never resolves an account from ambient state.
            # Framework cogs carry no toolbox -> ctx.services stays unset
            # (fail-closed: unwired means absent, not a global fallback).
            toolbox = getattr(ctx.cog, "services", None)
            paced = getattr(toolbox, "paced", None)
            if paced is not None:
                # the fork's Context type declares no `services`
                # attribute — this seam defines it; consumers read it
                # via getattr (fail-closed when unset)
                ctx.services = paced  # type: ignore[attr-defined]

        @bot.event
        async def on_command_error(ctx: ext_commands.Context[Any], error: Exception) -> None:
            # unknown commands are NOT pass-throughs — silently drop them
            # (a typo'd prefix must not leak content into the event bus).
            # CheckFailure is the _invoker_gate rejection above (already
            # logged with the invoker id) — drop it without a second trace.
            if isinstance(
                error, (ext_commands.errors.CommandNotFound, ext_commands.errors.CheckFailure)
            ):
                return
            adapter._logger.debug("self-command error: %s", error, exc_info=True)

        # The framework verbs NO LONGER ride the accounts (owner call
        # 2026-11-17): the per-account command surface is the attached
        # plugins' COGs and nothing else — the library's help lists
        # exactly what each account runs. Framework control moves off
        # the chat surface (replacement method pending owner design);
        # the invoker gate + audit/lift hook below still guard every
        # PLUGIN command this bot hosts.

        # fork adoption: on_http_throttle is the REAL throttle signal
        # (the library absorbs 429s internally; we only see them here).
        # Bridge: publish RateLimitTriggered on the bus → the limiter
        # calls report_server_limit() and pauses the account.
        @bot.event
        async def on_http_throttle(payload: Any) -> None:
            adapter._bridge_throttle(payload)

    def allowed_invoker(self, invoker_id: int | None) -> bool:
        """The gate for one invocation (LEGACY sync view).

        The AUTHORITATIVE gate is :meth:`allowed_invoker_async`: the
        AccessManager's per-account list + admin bypass (fail-closed on
        an empty list). This sync view exists for paths that cannot
        await; when an access_checker is wired it returns the env-set
        answer ONLY as a pre-filter — dispatch always re-checks async.
        """
        if invoker_id is None:
            return False
        return invoker_id in self._owner_ids

    async def allowed_invoker_async(self, invoker_id: int | None) -> bool:
        """THE command gate: AccessManager.can_invoke (per-account
        permission list, admin bypass, fail-closed). Falls back to the
        legacy env owner-ids view only on stacks with no access
        manager wired (direct-construction tests)."""
        if self._access_checker is not None:
            try:
                return bool(await self._access_checker(self._account or "", invoker_id))
            except Exception:
                self._logger.exception("access check failed for %r — failing closed", invoker_id)
                return False
        return self.allowed_invoker(invoker_id)

    async def _bot_invoker_gate(self, ctx: Any) -> bool:
        """Bot-level check form of the command gate (user_bot mode
        delivers every message — gate on the REAL typer; any owner may
        command this account, and the account's own id passes too when
        the account itself is an owner).

        Installed once per client via ``bot.add_check`` in
        :meth:`_install_command_layer`; the library evaluates it in
        ``Command.prepare`` BEFORE argument parsing, so unauthorized
        invocations never spend parsing work and surface as a
        CheckFailure to on_command_error."""
        invoker = getattr(getattr(ctx, "author", None), "id", None)
        allowed = await self.allowed_invoker_async(invoker)
        if not allowed:
            self._logger.debug(
                "self-command %s ignored: invoker %s is not an owner",
                getattr(getattr(ctx, "command", None), "name", "?"),
                invoker,
            )
        return allowed

    def self_command_allowed(self) -> bool:
        """Account-level view of the gate: is the ACCOUNT'S OWN user id
        an owner? Kept for callers that ask whether the account may
        command ITSELF (typing as this account) — actual dispatch gates
        on the real invoker via allowed_invoker(ctx.author.id).
        """
        return self.allowed_invoker(self.user_id)

    def _bridge_throttle(self, payload: Any) -> None:
        """on_http_throttle → the limiter's server-limit path.

        The fork reports internally-absorbed 429s here (retry_after,
        route, scope). We publish RateLimitTriggered on the bus — the
        limiter subscribes and calls report_server_limit(). Best-effort:
        a bridge failure never breaks the client."""
        try:
            from libzentsuite.core.event_bus import EventBus  # noqa: F401 — type hint only

            retry_after = getattr(payload, "retry_after", 1.0) or 1.0
            route = str(getattr(payload, "route", "") or "unknown")
            self._logger.warning(
                "http throttle bridged: route=%s retry_after=%.1fs", route, retry_after
            )
            # the limiter's own subscription handles the bus event; the
            # direct call is the deterministic fallback when no bus is
            # wired (tests)
            if hasattr(self._limiter, "report_server_limit"):
                self._limiter.report_server_limit(retry_after)
        except Exception:
            self._logger.debug("throttle bridge failed", exc_info=True)

    async def disconnect(self) -> None:
        """Close the underlying client; safe when never started."""
        # drop the debounced loss forward and mark the session dead BEFORE
        # closing: the close itself dispatches on_disconnect, and a
        # deliberate teardown must not schedule (let alone forward) a
        # "loss" the caller is causing
        self._cancel_disconnect_debounce()
        self.connected = False
        self._connected_since = None
        if self._client is not None:
            try:
                await self._client.close()
            except Exception as exc:  # closing a half-open client can throw
                self._logger.warning("live client close raised %s", exc)
        # C3: cogs ride add_cog/remove_cog; the library's close removes
        # them with the Bot — nothing to unsubscribe
        await self._cancel_run_task()
        self._release_identify_slot()
        # allow a later connect() on the same instance — the client
        # object was single-use otherwise ('disconnect() before starting
        # another session' on a fresh connect after a clean disconnect)
        self._client = None
        self._discord = None

    # ------------------------------------------------------------- messaging
    def _require_client(self) -> Any:
        """The live client, or ConnectionError when not connected."""
        if self._client is None or not self.connected:
            raise ConnectionError("live client is not connected")
        return self._client

    def _map_send_error(self, exc: Exception, channel_id: int) -> Exception | None:
        """Translate one library send error into a domain error (or None).

        * RateLimited     -> ServerRateLimit (fork errors.RateLimited is NOT
          an HTTPException; carries retry_after from the exceeded
          max_ratelimit_timeout path)
        * CaptchaRequired -> AccessDenied (4xx captcha_key wall — an
          auth-shaped refusal, never retried)
        * HTTPException 429 -> ServerRateLimit (Retry-After float-parsable
          header when present, else 1.0; global flag from X-RateLimit-Global)
        * Forbidden        -> AccessDenied(account, reason)
        * NotFound         -> TargetGone("", reason)
        * 5xx/DiscordServerError -> ConnectionError (transient: the library
          already retried internally before surfacing DiscordServerError)
        """
        name = type(exc).__name__
        if name == "RateLimited":
            try:
                retry_after = max(0.0, float(getattr(exc, "retry_after", 1.0)))
            except (TypeError, ValueError):
                retry_after = 1.0
            if not math.isfinite(retry_after):
                retry_after = 1.0
            return ServerRateLimit(retry_after, False)
        if name == "CaptchaRequired":
            return AccessDenied(
                self._account or "",
                f"discord captcha challenge on channel {channel_id}: {exc}",
            )
        if name == "DiscordServerError" or (
            getattr(exc, "status", None) is not None and getattr(exc, "status", 0) >= 500
        ):
            return ConnectionError(f"discord server error ({exc})")
        discord = self._discord
        if discord is None or not isinstance(exc, discord.HTTPException):
            return None
        status = getattr(exc, "status", None)
        if status is None:
            status = getattr(getattr(exc, "response", None), "status", None)
        headers = getattr(getattr(exc, "response", None), "headers", None)
        if status == 429:
            raw = _header(headers, "Retry-After")
            try:
                retry_after = float(raw) if raw is not None else 1.0
            except (TypeError, ValueError):
                retry_after = 1.0
            if not math.isfinite(retry_after):
                retry_after = 1.0
            global_ = str(_header(headers, "X-RateLimit-Global") or "").lower() == "true"
            return ServerRateLimit(retry_after, global_)
        if status == 403 or isinstance(exc, getattr(discord, "Forbidden", ())):
            return AccessDenied(
                self._account or "",
                f"discord refused a send to channel {channel_id}: {exc}",
            )
        if status == 404 or isinstance(exc, getattr(discord, "NotFound", ())):
            return TargetGone("", f"channel {channel_id} is gone: {exc}")
        return None

    async def _send_to_channel(
        self, channel: Any, channel_id: int, content: str, *, dm: bool
    ) -> DiscordMessage:
        """Send via a resolved channel object with domain-error mapping."""
        try:
            sent = await channel.send(content)
        except Exception as exc:
            mapped = self._map_send_error(exc, channel_id)
            if mapped is not None:
                raise mapped from exc
            raise
        return DiscordMessage(
            id=getattr(sent, "id", 0),
            channel_id=channel_id,
            author_id=self.user_id or 0,
            content=content,
            dm=dm or self._is_dm_channel(channel),
        )

    def _is_dm_channel(self, channel: Any) -> bool:
        """True when the channel object is a DM channel (type-based)."""
        discord = self._discord
        if discord is None or channel is None:
            return False
        dm_type = getattr(discord, "DMChannel", None)
        return dm_type is not None and isinstance(channel, dm_type)

    async def send_message(self, channel_id: int, content: str) -> DiscordMessage:
        """Send to a channel id (cache first, fetch fallback); returns the
        framework message shape.

        Raises ServerRateLimit / AccessDenied / TargetGone for the mapped
        library failures; anything else propagates unchanged.
        """
        client = self._require_client()
        channel = client.get_channel(channel_id)
        if channel is None:
            try:
                channel = await client.fetch_channel(channel_id)
            except Exception as exc:
                mapped = self._map_send_error(exc, channel_id)
                if mapped is not None:
                    raise mapped from exc
                raise
        return await self._send_to_channel(channel, channel_id, content, dm=False)

    async def _dm_channel(self, user_id: int) -> Any:
        """Resolve (opening if needed) the DM channel object for a user."""
        client = self._require_client()
        try:
            user = await client.fetch_user(user_id)
            return user.dm_channel or await user.create_dm()
        except Exception as exc:
            mapped = self._map_send_error(exc, user_id)
            if mapped is not None:
                raise mapped from exc
            raise

    async def send_dm(self, user_id: int, content: str) -> DiscordMessage:
        """Send a DM to a user id (same error mapping as send_message)."""
        channel = await self._dm_channel(user_id)
        return await self._send_to_channel(channel, channel.id, content, dm=True)

    async def open_dm(self, user_id: int) -> int:
        """Open (or reuse) the DM channel with a user; returns its id."""
        channel = await self._dm_channel(user_id)
        return int(channel.id)

    async def send_typing(self, channel_id: int) -> None:
        """Fire a typing indicator in a channel (anti-flag human behavior).

        Best-effort by contract: callers swallow failures — typing must
        never block or fail a send.
        """
        client = self._require_client()
        channel = client.get_channel(channel_id)
        if channel is None:
            return  # unknown channel: skip rather than fetch (API-call trim)
        try:
            await channel.typing()  # 2.x fork API (trigger_typing is gone)
        except AttributeError:
            await channel.trigger_typing()  # older forks

    async def _resolve_message(self, channel_id: int, message_id: int) -> Any:
        """Message object by ids — cache first, fetch on miss (the ONE
        plugin-demanded fetch for button/reaction actions; §15)."""
        client = self._require_client()
        # the library's own message cache (public ``cached_messages``):
        # a hit costs ZERO API calls. (``channel.get_message`` does not
        # exist on discord.py channels, so the old guard never matched
        # and every action paid a REST fetch.)
        try:
            # no list() materialization: reversed() walks the library's
            # bounded deque directly — the old copy allocated a
            # ~1000-reference list on EVERY action's cache resolve
            # (audit 4.1, 2026-12-10)
            cached_messages = getattr(client, "cached_messages", None) or ()
            for cached in reversed(cached_messages):
                if getattr(cached, "id", None) == message_id:
                    return cached
        except Exception:
            pass
        channel = client.get_channel(channel_id)
        if channel is None:
            channel = await client.fetch_channel(channel_id)
        getter = getattr(channel, "get_message", None)  # forks/test doubles
        message = getter(message_id) if callable(getter) else None
        if message is None:
            message = await channel.fetch_message(message_id)
        return message

    async def add_reaction(self, channel_id: int, message_id: int, emoji: str) -> Any:
        """React to a message (kakerareact capability; pipeline-paced)."""
        try:
            channel = self._require_client().get_channel(channel_id)
            partial = getattr(channel, "get_partial_message", None)
            if callable(partial):
                # reacting needs only the ids — no fetch at all
                message = partial(message_id)
            else:
                message = await self._resolve_message(channel_id, message_id)
            await message.add_reaction(emoji)  # pyright: ignore[reportArgumentType,reportGeneralTypeIssues,reportAttributeAccessIssue,reportAssignmentType,reportCallIssue,reportIndexIssue,reportOperatorIssue,reportOptionalMemberAccess,reportOptionalOperand,reportReturnType]  # dynamic boundary
        except Exception as exc:
            mapped = self._map_send_error(exc, channel_id)
            if mapped is not None:
                raise mapped from exc
            raise

    async def _reap_click_task(self, task: asyncio.Task[None]) -> None:
        """Await a cancelled click task, swallowing its death exceptions —
        unless OUR caller's cancellation is pending (never eat that)."""
        try:
            await task
        except asyncio.CancelledError:
            if outer_cancel_pending():
                raise
        except Exception:
            pass

    async def _click_component(self, component: Any, channel_id: int) -> Any:
        """Click with a hard total-await ceiling (round-3 F4-5/F4-6).

        * the fork's 202-with-code-110000-119999 interaction path retries
          by sleeping ``retry_after`` UNCAPPED and exempt from
          max_ratelimit_timeout (http.py:936-948) — asyncio.wait_for
          bounds one click to CLICK_TIMEOUT_S and a TimeoutError maps to
          the domain's transient vocabulary (ConnectionError, same as the
          5xx mapping) so the scheduler retries rather than hangs;
        * _wrapped_interaction converts CancelledError into InvalidData
          (interactions.py:215-216), so a stop()-driven cancel of a click
          in flight would masquerade as a data error — when the enclosing
          task's cancellation is pending, re-raise CancelledError.
        """
        task = asyncio.get_running_loop().create_task(component.click())
        try:
            return await asyncio.wait_for(asyncio.shield(task), CLICK_TIMEOUT_S)
        except TimeoutError:
            # asyncio.TimeoutError — NOT the bare builtin: on Python 3.10
            # the two only alias on 3.11+, and the bare except let the
            # raw asyncio.TimeoutError escape past the transient
            # ConnectionError mapping below
            task.cancel()
            await self._reap_click_task(task)
            raise ConnectionError(
                f"button click on channel {channel_id} did not settle "
                f"within {CLICK_TIMEOUT_S:.0f}s (interaction retry loop "
                "or stalled gateway)"
            ) from None
        except Exception as exc:
            if type(exc).__name__ == "InvalidData" and outer_cancel_pending():
                task.cancel()
                await self._reap_click_task(task)
                raise asyncio.CancelledError from exc
            mapped = self._map_send_error(exc, channel_id)
            if mapped is not None:
                raise mapped from exc
            raise
        finally:
            if not task.done():
                task.cancel()
                await self._reap_click_task(task)

    async def click_button(self, channel_id: int, message_id: int, custom_id: str) -> Any:
        """Click a component by custom_id (kakeraloot capability).

        Uses the library's Button.click() (supported on user tokens). The
        component must still exist on the live message; a vanished custom_id
        raises TargetGone with the id in the reason.
        """
        try:
            message = await self._resolve_message(channel_id, message_id)
        except Exception as exc:
            mapped = self._map_send_error(exc, channel_id)
            if mapped is not None:
                raise mapped from exc
            raise
        for top in getattr(message, "components", None) or ():
            for component in getattr(top, "children", None) or ():
                if getattr(component, "custom_id", None) == custom_id:
                    return await self._click_component(component, channel_id)
        from libzentsuite.core.errors import TargetGone

        raise TargetGone("", f"custom_id {custom_id!r} not on message {message_id}")

    async def fetch_user(self, user_id: int) -> Any:
        """Fetch a user object; None when the user is gone (NotFound).

        The services seam (resolve_user) documents None-on-unresolvable —
        letting NotFound propagate violated that contract live. Discord
        ALSO answers 403 "Unknown User" (code 10013) for missing users on
        the user endpoint, so that Forbidden is a gone-signal too.
        """
        try:
            return await self._require_client().fetch_user(user_id)
        except Exception as exc:
            if type(exc).__name__ == "NotFound":
                return None
            if type(exc).__name__ == "Forbidden" and "unknown user" in str(exc).lower():
                return None
            raise

    async def channel_history(
        self, channel_id: int, limit: int, *, before: int | None = None, after: int | None = None
    ) -> list[Any]:
        """Read a channel's message history (library pagination order).

        Wraps the fork's ``Channel.history``: newest-first by default and
        with ``before``; an ``after`` cursor pages forward oldest-first
        (the library's ``oldest_first`` convention). Cursors are exclusive
        message ids. Each entry is the frozen rich DTO (the same
        projection as the event surface). Raises TargetGone when the
        channel is not in the account's cache; library rate limits map
        to ServerRateLimit so the services seam can report them.
        """
        try:
            client = self._require_client()
            channel = client.get_channel(channel_id)
            if channel is None:
                raise TargetGone(self._account, f"channel {channel_id} not in cache")
            dm = self._is_dm_channel(channel)
            kwargs: dict[str, Any] = {"limit": int(limit)}
            if before is not None:
                kwargs["before"] = _library_message_cursor(int(before))
            if after is not None:
                kwargs["after"] = _library_message_cursor(int(after))
            out: list[Any] = []
            async for msg in channel.history(**kwargs):
                out.append(convert_message(msg, dm=dm))
            return out
        except Exception as exc:
            mapped = self._map_send_error(exc, channel_id)
            if mapped is not None:
                raise mapped from exc
            raise

    async def channel_pins(self, channel_id: int) -> list[Any]:
        """The channel's pinned messages (newest-first, the library default).

        Iterates the fork's paginated ``pins()`` iterator with
        ``limit=None`` — every page, no implicit 50-pin cap (the deprecated
        await-flatten path is avoided on purpose). Library rate limits map
        to ServerRateLimit like every read.
        """
        try:
            client = self._require_client()
            channel = client.get_channel(channel_id)
            if channel is None:
                raise TargetGone(self._account, f"channel {channel_id} not in cache")
            dm = self._is_dm_channel(channel)
            return [convert_message(msg, dm=dm) async for msg in channel.pins(limit=None)]
        except Exception as exc:
            mapped = self._map_send_error(exc, channel_id)
            if mapped is not None:
                raise mapped from exc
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
        """Server-side message search (the user-account surface), newest first.

        Exactly one of ``channel_id`` / ``guild_id`` scopes the search (the
        fork's ``Messageable.search`` / ``Guild.search``; bot accounts do
        not even have this endpoint). ``author_id`` optionally restricts
        to one author — the library reads ``.id`` off each author entry
        (abc.py ``payload['author_id'] = [a.id for a in authors]``), so the
        filter carries a library Object, not a bare int. Raises ValueError
        on a malformed scope, TargetGone when the scope is not in the
        account's cache; rate limits map to ServerRateLimit.
        """
        try:
            client = self._require_client()
            scope: Any = None
            if channel_id is not None and guild_id is None:
                scope = client.get_channel(int(channel_id))
                if scope is None:
                    raise TargetGone(self._account, f"channel {channel_id} not in cache")
            elif guild_id is not None and channel_id is None:
                scope = client.get_guild(int(guild_id))
                if scope is None:
                    raise TargetGone(self._account, f"guild {guild_id} not in cache")
            else:
                raise ValueError("search needs exactly one of channel_id / guild_id")
            kwargs: dict[str, Any] = {"limit": int(limit)}
            if author_id is not None:
                kwargs["authors"] = [_library_message_cursor(int(author_id))]
            out: list[Any] = []
            async for msg in scope.search(query, **kwargs):
                out.append(
                    convert_message(msg, dm=self._is_dm_channel(getattr(msg, "channel", None)))
                )
            return out
        except Exception as exc:
            mapped = self._map_send_error(exc, int(channel_id or 0))
            if mapped is not None:
                raise mapped from exc
            raise

    # ---------------------------------------------------- Track A lifecycle
    async def _lifecycle_target(self, channel_id: int, message_id: int) -> Any:
        """The id-only PartialMessage a lifecycle action acts on.

        No fetch: the partial carries just the ids (exactly like the
        reaction path — ``channel.get_partial_message``). Falls back to a
        resolved message for channel types without a partial factory.
        Raises TargetGone when the channel is not in the account's cache.
        """
        client = self._require_client()
        channel = client.get_channel(channel_id)
        if channel is None:
            raise TargetGone(self._account, f"channel {channel_id} not in cache")
        partial = getattr(channel, "get_partial_message", None)
        if callable(partial):
            return partial(int(message_id))
        return await self._resolve_message(channel_id, int(message_id))

    async def edit_message(self, channel_id: int, message_id: int, content: str) -> Any:
        """Edit a message's content; returns the edited message's rich DTO."""
        try:
            target = await self._lifecycle_target(channel_id, message_id)
            edited = await target.edit(content=str(content))
            return convert_message(edited, dm=self._is_dm_channel(edited.channel))
        except Exception as exc:
            mapped = self._map_send_error(exc, channel_id)
            if mapped is not None:
                raise mapped from exc
            raise

    async def delete_message(self, channel_id: int, message_id: int) -> None:
        """Delete a message."""
        try:
            target = await self._lifecycle_target(channel_id, message_id)
            await target.delete()
        except Exception as exc:
            mapped = self._map_send_error(exc, channel_id)
            if mapped is not None:
                raise mapped from exc
            raise

    async def reply_message(self, channel_id: int, message_id: int, content: str) -> Any:
        """Reply to a message; returns the new message's rich DTO."""
        try:
            target = await self._lifecycle_target(channel_id, message_id)
            sent = await target.reply(str(content))
            return convert_message(sent, dm=self._is_dm_channel(getattr(sent, "channel", None)))
        except Exception as exc:
            mapped = self._map_send_error(exc, channel_id)
            if mapped is not None:
                raise mapped from exc
            raise

    async def forward_message(
        self, channel_id: int, message_id: int, target_channel_id: int
    ) -> Any:
        """Forward a message to another channel; returns the forward's DTO."""
        try:
            client = self._require_client()
            destination = client.get_channel(int(target_channel_id))
            if destination is None:
                raise TargetGone(self._account, f"channel {target_channel_id} not in cache")
            target = await self._lifecycle_target(channel_id, message_id)
            sent = await target.forward(destination)
            return convert_message(sent, dm=self._is_dm_channel(getattr(sent, "channel", None)))
        except Exception as exc:
            mapped = self._map_send_error(exc, channel_id)
            if mapped is not None:
                raise mapped from exc
            raise

    async def ack_message(self, channel_id: int, message_id: int) -> None:
        """Ack one message (read-state realism)."""
        try:
            target = await self._lifecycle_target(channel_id, message_id)
            await target.ack()
        except Exception as exc:
            mapped = self._map_send_error(exc, channel_id)
            if mapped is not None:
                raise mapped from exc
            raise

    async def ack_channel(self, channel_id: int) -> None:
        """Ack the channel's newest message (no-op when it has none).

        Implemented as a single-message ack rather than ``Client.bulk_ack``:
        the bulk route keys on the connection's private read-state map, while
        the partial-message ack produces the same read-state effect through
        public surface only.
        """
        client = self._require_client()
        channel = client.get_channel(channel_id)
        if channel is None:
            raise TargetGone(self._account, f"channel {channel_id} not in cache")
        last_id = getattr(channel, "last_message_id", None)
        if last_id is None:
            return  # nothing ever landed: nothing to ack
        partial: Any = getattr(channel, "get_partial_message", None)
        if not callable(partial):
            raise TargetGone(self._account, f"channel {channel_id} has no message surface")
        try:
            ack_target: Any = partial(int(last_id))
            await ack_target.ack()
        except Exception as exc:
            mapped = self._map_send_error(exc, channel_id)
            if mapped is not None:
                raise mapped from exc
            raise

    async def remove_reaction(self, channel_id: int, message_id: int, emoji: str) -> None:
        """Remove this account's own reaction from a message."""
        try:
            client = self._require_client()
            target = await self._lifecycle_target(channel_id, message_id)
            await target.remove_reaction(emoji, client.user)
        except Exception as exc:
            mapped = self._map_send_error(exc, channel_id)
            if mapped is not None:
                raise mapped from exc
            raise

    async def fetch_user_profile(self, user_id: int) -> Any:
        """The user's profile (raw library ``UserProfile``); None when
        Discord refuses (unknown user, no shared guild)."""
        try:
            return await self._require_client().fetch_user_profile(int(user_id))
        except Exception as exc:
            if type(exc).__name__ in ("NotFound", "Forbidden"):
                return None
            mapped = self._map_send_error(exc, 0)  # channel id is message text only
            if mapped is not None:
                raise mapped from exc
            raise

    async def mutual_friends(self, user_id: int) -> list[Any] | None:
        """The user's mutual friends (raw library ``User`` objects); None
        when the user cannot be resolved, [] when there are none (or
        Discord refuses the social view)."""
        try:
            user = await self.fetch_user(int(user_id))
            if user is None:
                return None
            friends = await user.fetch_mutual_friends()
        except Exception as exc:
            if type(exc).__name__ in ("NotFound", "Forbidden"):
                return []  # no social view for this user
            mapped = self._map_send_error(exc, 0)  # channel id is message text only
            if mapped is not None:
                raise mapped from exc
            raise
        return list(friends)

    # ---------------------------------------------------------- observability
    @property
    def latency_ms(self) -> float | None:
        """Gateway heartbeat latency in ms (None before READY / when NaN/inf).

        Note (round-3 F4-9): once connected the library's ``latency`` is
        always a float — the None paths here are the pre-connect and
        non-finite sentinel cases, so callers see float-or-None, never a
        NaN/inf leak.
        """
        client = self._client
        if client is None:
            return None
        try:
            latency = client.latency
        except Exception:
            return None
        if latency is None:  # fork types latency float; None happens pre-HEARTBEAT
            return None  # type: ignore[unreachable]
        try:
            latency = float(latency)
        except (TypeError, ValueError):
            return None
        if math.isnan(latency) or math.isinf(latency) or latency < 0:
            return None
        return latency * 1000.0

    def cached_snapshot(self) -> dict[str, Any]:
        """In-memory view only — NO network fetches (details page source).

        Uses exactly what the live client already holds in cache after READY:
        our user, guilds + their channels, open DM channels (recipient ids),
        and the heartbeat latency. ``{"available": False}`` before connect.
        ``dm_channels`` entries follow the flat ``{"id", "recipient"}``
        contract (round-3 F4-9 parity nit — recipient is the OTHER user's
        id, never an embedded object).
        """
        client = self._client
        if client is None or self.user_id is None or not self.connected:
            return {"available": False}
        user = client.user
        if user is None:  # between connect and READY
            return {"available": False}
        guilds = [
            {
                "id": guild.id,
                "name": guild.name,
                "channels": [
                    {"id": channel.id, "name": getattr(channel, "name", None) or ""}
                    for channel in getattr(guild, "channels", [])
                ],
            }
            for guild in getattr(client, "guilds", [])
        ]
        dms = [
            {
                "id": channel.id,
                "recipient": getattr(getattr(channel, "recipient", None), "id", None),
            }
            for channel in getattr(client, "private_channels", [])
        ]
        return {
            "available": True,
            "user": {"id": user.id, "name": str(user)},
            "guilds": guilds,
            "dm_channels": dms,
            "latency_ms": self.latency_ms,
        }

    def channels_snapshot(self) -> list[dict[str, Any]]:
        """Picker-shaped text-channel snapshot — memory only, NO fetches.

        ``[{"guild_id": str, "guild_name": str, "channels": [{"id": str,
        "name": str, "type": str}]}]`` — TEXT channels only (text/news;
        categories, voice, stage and forum rows are skipped), sorted by
        guild name then channel name, ids as STRINGS. [] before connect.
        Source of :meth:`ControlAPI.accounts_channels` (the Phase-2
        channel picker); read-only over exactly what the live client
        holds after READY, same discipline as cached_snapshot.
        """
        client = self._client
        if client is None or not self.connected:
            return []
        out: list[dict[str, Any]] = []
        for guild in getattr(client, "guilds", []) or []:
            channels: list[dict[str, Any]] = []
            for channel in getattr(guild, "channels", []) or []:
                ctype = getattr(channel, "type", None)
                type_name = (getattr(ctype, "name", None) or str(ctype)).lower()
                if type_name not in _TEXT_CHANNEL_TYPES:
                    continue
                channels.append(
                    {
                        "id": str(getattr(channel, "id", "")),
                        "name": getattr(channel, "name", None) or "",
                        "type": type_name,
                    }
                )
            channels.sort(key=lambda c: c["name"])
            out.append(
                {
                    "guild_id": str(getattr(guild, "id", "")),
                    "guild_name": getattr(guild, "name", None) or "",
                    "channels": channels,
                }
            )
        out.sort(key=lambda g: g["guild_name"])
        return out


class IdentifyGate:
    """Fleet-wide IDENTIFY pacer (Discord's identify limit is per-IP).

    discord.py-self 2.1.0 ships NO identify serializer — the library's
    ``before_identify_hook`` is a no-op by default — so N clients in one
    process can IDENTIFY simultaneously and trip Discord's per-IP gateway
    connection limit (observed live as ``Connection reset by peer`` during
    startup and, worse, during synchronized reconnect storms that
    ``start_all``'s stagger does not cover). One gate instance is shared
    by every client the factory builds; waiters are released FIFO with
    at least ``effective_interval`` seconds between consecutive IDENTIFYs
    (isolation audit K8 / S3-3.1, S7-A2).

    Fleet-size scaling (round-3 F4-2): the library awaits IDENTIFY — and
    therefore this hook — under ``asyncio.wait_for(..., 60)`` (client.py:
    1020; the hook runs inside DiscordWebSocket.from_client), so a waiter
    queued >= 60s is cancelled into a disconnect dispatch → reconnect
    livelock once a synchronized (re)identify wave exceeds ~60s of
    queueing. The gate therefore derives its spacing from the EXPECTED
    fleet size::

        effective_interval = min(interval, max(min_interval, wait_budget / expected))

    with ``wait_budget`` 50s (margin under the 60s library ceiling).
    AUDIT FIX: ``min_interval`` now defaults to 5.0s (MIN_INTERVAL_S) —
    Discord's per-IP IDENTIFY budget is ~1 identify / 5s, so tightening
    below that for fleets >= 13 trades a sub-60s wave for per-IP
    throttling; giant waves are instead handled by the fast-fail
    projection (> ``wait_budget``). ``expected`` is a settable count
    (the factory raises it as it builds DISTINCT accounts — reconnects
    rebuild already-counted accounts and never inflate it) and is
    PRUNED by :meth:`release` when a client tears down permanently, so
    a shrinking fleet does not keep production spacing forever. It is
    re-read on every release, so a fleet that grows mid-wave tightens
    spacing dynamically (down to the floor).
    """

    #: total seconds a synchronized wave may spend inside the hook (< 60)
    WAIT_BUDGET_S = 50.0
    #: never pace IDENTIFYs tighter than this: Discord's per-IP identify
    #: budget is ~1/5s — fleets >= 13 must NOT outpace it (the fast-fail
    #: >50s projection covers genuinely giant waves instead)
    MIN_INTERVAL_S = 5.0

    __slots__ = (
        "_depth",
        "_last",
        "_lock",
        "_lock_loop",
        "_time_fn",
        "expected",
        "interval",
        "min_interval",
        "wait_budget",
    )

    def __init__(
        self,
        interval: float = 5.0,
        *,
        min_interval: float = MIN_INTERVAL_S,
        wait_budget: float = WAIT_BUDGET_S,
        max_wait: float | None = None,
        time_fn: Callable[[], float] | None = None,
    ) -> None:
        self.interval = float(interval)
        if max_wait is not None:  # upstream phase-4 alias (tests/config)
            wait_budget = max_wait
        #: expected fleet size (settable; see class docstring)
        self.expected = 1
        self.min_interval = float(min_interval)
        self.wait_budget = float(wait_budget)
        self._lock: asyncio.Lock | None = None  # bound lazily to the loop
        self._lock_loop: Any = None  # the loop self._lock is bound to
        self._last: float = float("-inf")
        self._depth: int = 0  # FINAL-PHASE (F4): FIFO waiters ahead-of-lock
        #: injectable clock - tests drive the projection math from
        # one frozen instant; production leaves it None and reads the loop
        self._time_fn = time_fn

    def _lock_for(self, loop: Any) -> asyncio.Lock:
        """A gate lock bound to the CURRENT loop (see _headers_lock_for).

        An asyncio.Lock binds to the first loop that uses it; a gate
        shared across ``asyncio.run`` boundaries (tests, manager
        restarts) would raise RuntimeError — or, worse, fast-fail off a
        stale ``_last`` from the previous loop's monotonic clock. Recreate
        the primitive (and reset ``_last`` with it) whenever the running
        loop changes.
        """
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
            self._last = float("-inf")
        return self._lock

    def _now(self) -> float:
        """The gate's clock: the injected one, or the running loop's."""
        if self._time_fn is not None:
            return self._time_fn()
        return asyncio.get_running_loop().time()

    def release(self) -> None:
        """Return one fleet slot (a client's PERMANENT teardown).

        Adapters call this exactly once per client (guarded by their
        ``_gate_counted`` flag) when their run exits terminally, so
        removed accounts stop inflating ``expected`` — production
        spacing recovers as the fleet shrinks. Floors at 1.
        """
        if self.expected > 1:
            self.expected -= 1

    async def acquire(self, shard_id: int | None = None, *, initial: bool = False) -> None:
        """Space consecutive IDENTIFYs by ``effective_interval`` seconds.

        The leading ``shard_id`` positional is tolerated (never used —
        user accounts are unsharded — but discord.py lineage hooks are
        invoked with it positionally, and library drift must not turn
        the gate into a TypeError). Fast-fails with a retryable
        ConnectionError when the PROJECTED total wait (residual spacing
        + waiters already queued ahead × interval) exceeds the wave
        budget (FINAL-PHASE F4 + round-3: the effective interval floors
        at Discord's per-IP budget, so the fast-fail now covers giant
        synchronized waves the floor alone cannot clear).
        """
        loop = asyncio.get_running_loop()
        lock = self._lock_for(loop)
        interval = self.effective_interval
        # projected wait BEFORE queueing: residual + the queue depth ahead
        # of us each costs a full interval (FIFO under the held lock)
        projected = (
            (self._last + interval * (self._depth + 1) - self._now())
            if self._last != float("-inf")
            else 0.0
        )
        if projected > self.wait_budget:
            raise ConnectionError(
                f"identify gate saturated: projected wait {projected:.0f}s "
                f"exceeds {self.wait_budget:.0f}s ({self._depth} queued) — "
                "retrying with backoff is cheaper than parking a built client"
            )
        self._depth += 1
        try:
            async with lock:  # FIFO: hold while sleeping so waiters queue
                now = self._now()
                wait = self._last + self.effective_interval - now
                if wait > 0:
                    await asyncio.sleep(wait)
                self._last = self._now()
        finally:
            self._depth -= 1

    @property
    def effective_interval(self) -> float:
        """Current spacing, derived from the expected fleet size.

        Never below ``min_interval`` (5.0s by default — Discord's per-IP
        IDENTIFY budget; explicitly smaller values exist only for the
        scaled-down unit-test harnesses).
        """
        expected = max(1, int(self.expected))
        return min(self.interval, max(self.min_interval, self.wait_budget / expected))


class RealClientFactory:
    """ClientFactory protocol implementation building live clients.

    The pinned factory signature is ``(name, token)`` (adapters/base.py):
    the AccountManager resolves the token EXCLUSIVELY from the encrypted
    CredentialService (database) and hands the decrypted value over.
    No .env fallback exists — an empty token means MISSING_CREDENTIAL
    upstream, surfaced as a CredentialsError here.
    """

    def __init__(
        self,
        credentials: Credentials | None = None,
        logger: logging.Logger | None = None,
        identify_interval: float = 5.0,
        command_prefix: str = "",
        access_manager: Any = None,
        audit_recorder: Any = None,
    ) -> None:
        self._credentials = credentials  # kept for metadata only (bot id, owner ids)
        self._logger = logger or LOG
        # ONE gate per process (the factory is built once in bootstrap):
        # every client this factory produces IDENTIFYs through it.
        self._identify_gate = IdentifyGate(identify_interval)
        #: self-command prefix shared by every client (from SELF_COMMAND_PREFIX;
        #: the DEFAULT — each account's admin-panel prefix config overrides)
        self._command_prefix = command_prefix or ""
        #: AccessManager (admin panel store) — per-account prefix +
        #: command-permission wiring; None = legacy env-only stack
        self._access_manager = access_manager
        self._audit_recorder = audit_recorder
        #: distinct accounts this factory has EVER built a client for —
        #: reconnects rebuild already-counted accounts, so the gate's
        #: ``expected`` never ratchets down through reconnect cycles
        self._gate_accounts: set[str] = set()

    def __call__(self, name: str, token: str) -> RealDiscordClient:
        """Build a RealDiscordClient for one account.

        Raises CredentialsError when no token is available (the caller's
        credential resolution failed — dashboard: Accounts → credential…).
        """
        if not token:
            raise CredentialsError(
                f"account {name!r} has no stored credential — add one "
                "through the dashboard or CLI 'accounts credential'"
            )
        if name:
            # round-3 F4-2: the gate paces a synchronized fleet wave inside
            # the library's 60s identify ceiling (client.py:1020)
            self._gate_accounts.add(name)
            self._identify_gate.expected = len(self._gate_accounts)
        # K13 (S9-C1): a per-account child logger keeps adapter lines
        # (connected/terminated/close-failed) attributable — the bridge
        # maps libzent.adapter.<name> to source "adapter:<name>".
        logger = self._logger.getChild(name) if name else self._logger
        # per-account access configuration (admin panel; defaults when
        # no manager is wired: mention mode + legacy env owner ids).
        # The PROVIDER (not a snapshot) rides into the client: the fork
        # invokes command_prefix(bot, message) per message, so the
        # client resolves the prefix through the AccessManager's warmed
        # cache on EVERY message — an adminprefix mutation lands on the
        # live account immediately.
        prefix_mode = DEFAULT_PREFIX_CONFIG["prefix_mode"]
        prefix_symbol = DEFAULT_PREFIX_CONFIG["prefix_symbol"]
        prefix_provider = None
        if self._access_manager is not None:
            manager, account_name = self._access_manager, name
            try:
                cfg = manager.prefix_config_sync(name)
            except AttributeError:
                cfg = None
            if cfg:
                prefix_mode = cfg.get("prefix_mode", "mention")
                prefix_symbol = cfg.get("prefix_symbol", "")
            prefix_provider = lambda: manager.prefix_config_sync(account_name)  # noqa: E731
        checker = None
        if self._access_manager is not None:

            async def _checker(acct: str, invoker_id: int | None) -> bool:
                return bool(await self._access_manager.can_invoke(acct, invoker_id))

            checker = _checker
        client = RealDiscordClient(
            token=token,
            logger=logger,
            identify_gate=self._identify_gate,
            command_prefix=self._command_prefix,
            prefix_provider=prefix_provider,
            owner_ids=frozenset(getattr(self._credentials, "owner_user_ids", ()) or ()),
            prefix_mode=prefix_mode,
            prefix_symbol=prefix_symbol,
            access_checker=checker,
            audit_recorder=self._audit_recorder,
        )
        client.account = name  # enrich AccessDenied reasons, best effort
        return client


__all__ = ["IdentifyGate", "RealClientFactory", "RealDiscordClient"]
