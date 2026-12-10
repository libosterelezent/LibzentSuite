"""Small asyncio helpers shared by the event bus and the task scheduler."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any

LOG = logging.getLogger("libzent.asyncutil")

if TYPE_CHECKING:
    from collections.abc import Callable


def cancellation_attributable(task: asyncio.Task[None] | None = None) -> bool:
    """True when this interpreter can TELL an outer ``Task.cancel()`` apart
    from a handler that merely raised ``CancelledError`` internally.

    That distinction needs ``Task.cancelling`` (Python 3.11+). On 3.10 the
    answer is "no": ``outer_cancel_pending(unknown=...)`` cannot attribute
    the cancellation, and callers must pick a fail-safe strategy
    (isolation + continue, or re-raise) instead of guessing.
    """
    task = task or asyncio.current_task()
    if task is None:
        return True  # no task context: nothing can be pending
    return getattr(task, "cancelling", None) is not None


def outer_cancel_pending(task: asyncio.Task[None] | None = None, *, unknown: bool = False) -> bool:
    """True when ``task`` (default: the current one) has a PENDING cancel
    request from outside (``Task.cancel()``), as opposed to a handler that
    merely raised ``CancelledError`` by itself.

    READ-ONLY. The idiom this replaces, ``cancelling() > uncancel()``,
    *consumed* one cancellation request every time it ran (``uncancel()``
    decrements the counter), which silently breaks ``asyncio.timeout`` /
    ``TaskGroup`` and can swallow a real cancel; it also raised on Python
    3.10, which has no ``Task.cancelling``.

    ``unknown`` is the answer on interpreters that cannot tell (3.10).
    """
    task = task or asyncio.current_task()
    if task is None:
        return False
    cancelling: Callable[[], int] | None = getattr(task, "cancelling", None)
    if cancelling is None:
        return unknown
    try:
        return cancelling() > 0
    except Exception:  # pragma: no cover - defensive
        return unknown


class TerminalTriggerNursery:
    """Owns the independent terminal-trigger tasks (the re-entrancy fix
    that took chain dispatch off the publisher's stack). PR review
    2026-11-18: retention without an owner let a suspended trigger
    resume AFTER its dependencies closed — spawn now refuses new work
    once teardown begins, and aclose() cancels + awaits everything
    retained BEFORE the shutdown steps below it run.

    Shared by the bootstrap (production) and the simulation runner —
    one owner of the terminal-trigger discipline (moved there
    2026-12-10, audit 5.1: the sim subscribed the same handlers
    inline and closed them never)."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[list[str]]] = set()
        self._closing = False

    def spawn(self, coro: Any, name: str) -> asyncio.Task[list[str]] | None:
        """Start one trigger task; None (no work) once closing."""
        if self._closing:
            coro.close()  # never-awaited coroutines warn (PR review r5)
            return None  # teardown: chain triggers stop being accepted
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._reap)
        return task

    def _reap(self, task: asyncio.Task[list[str]]) -> None:
        # remove from the retained set AND log the failure at the task
        # boundary (invisible failures are exactly the "exception was
        # never retrieved" class this nursery exists to prevent)
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            LOG.warning("terminal trigger task failed: %s", exc, exc_info=exc)

    async def aclose(self) -> None:
        """Close the gate, then cancel + await every retained task.

        The child awaits suppress CancelledError because every child was
        cancelled BY THIS METHOD — their cancellation is expected, not
        the caller's. The CALLER's own cancellation surfaces naturally
        at the next await point or function exit (Python's guarantee);
        it cannot be swallowed here because the suppress only catches
        the child's exception, never the parent task's pending state.
        """
        self._closing = True
        tasks, self._tasks = list(self._tasks), set()
        for task in tasks:
            task.cancel()
        if tasks:
            # asyncio.wait absorbs each child's outcome. The shield
            # alone is NOT enough (PR #27 round 7 review): a caller
            # cancellation surfaces at the shield IMMEDIATELY while
            # the reap keeps running detached — shutdown would then
            # march on and close the very dependencies the retained
            # triggers are still unwinding against. Retain the join
            # and FINISH it before the cancellation propagates.
            reap = asyncio.ensure_future(asyncio.wait(tasks))
            try:
                # the NORMAL join is bounded too (final pre-push
                # review): this is shutdown's FIRST step — a cancelled
                # trigger whose cleanup ignores its cancellation must
                # not pin it before accounts and database.close() ever
                # run. The budget cancels the shield, not the reap.
                await asyncio.wait_for(asyncio.shield(reap), timeout=5.0)
            except TimeoutError:
                if not reap.done():
                    LOG.warning(
                        "terminal trigger reap exceeded the 5s join budget; "
                        "shutdown continues around it"
                    )
            except asyncio.CancelledError:
                # a SECOND cancellation must not cancel the join itself
                # (a bare await propagates into it); the children were
                # already cancelled above, so the join is bounded by
                # their unwind — finish it bounded, then propagate.
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait({reap}, timeout=5.0)
                if not reap.done():
                    # pathological: a cancelled trigger ignored its
                    # cancellation for the whole budget. Shutdown MUST
                    # still terminate — but not silently: the witness
                    # may outlive the dependencies closing below.
                    LOG.warning(
                        "terminal trigger reap still running after the 5s join "
                        "budget; shutdown continues around it"
                    )
                raise


__all__ = ["TerminalTriggerNursery", "cancellation_attributable", "outer_cancel_pending"]
