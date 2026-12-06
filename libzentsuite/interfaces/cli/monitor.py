"""The aiomonitor debug console — the --aiomonitor flag's machinery.

Opt-in, localhost-bound, off by default (the owner's contract). The
lazy aiomonitor import keeps the console a dev-group tool: without
the package, or when the console cannot bind, the flag reports the
reason on stderr and the app runs on — a debug tool never gates the
boot.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import sys
from typing import Any

__all__ = [
    "MONITOR_HOST",
    "attach_aiomonitor",
    "detach_aiomonitor",
    "reuse_port_supported",
]


def reuse_port_supported() -> bool:
    """Whether SO_REUSEPORT can be set here (probed, not assumed).

    aiomonitor 0.7 hardcodes it for the web UI BEFORE starting the
    console, and start_monitor blocks on a web UI that crashed —
    without the capability the attach would deadlock. The probe keeps
    the flag a clean no-op with a reason instead (the capability-probe
    pattern, mirroring tests/unit/helpers.py).
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)  # type: ignore[attr-defined]
        return True
    except (AttributeError, OSError, ValueError):
        return False
    finally:
        sock.close()


#: the console's bind address: localhost ONLY, by design — the console
#: exposes live task stacks of a running suite, never a public surface
MONITOR_HOST = "127.0.0.1"


async def attach_aiomonitor(enabled: bool, *, timeout_s: float = 5.0) -> Any | None:
    """Start the aiomonitor console on the running event loop.

    Returns the monitor handle for :func:`detach_aiomonitor`, or
    ``None`` when the flag is off, the package is missing, the
    SO_REUSEPORT capability is absent, or the console does not come up
    within ``timeout_s``: aiomonitor 0.7 waits forever on a UI thread
    that died before signaling readiness (a web-UI port another process
    owns), and that background failure cannot surface as an exception —
    the bounded wait is what keeps a hung attach from hanging the app.
    Every ``None`` case lets the app continue.
    """
    if not enabled:
        return None
    if not reuse_port_supported():
        print(
            "warning: --aiomonitor needs the SO_REUSEPORT socket capability "
            "(aiomonitor 0.7 hardcodes it for its web UI) — unavailable here; "
            "the console runs on Linux/macOS for now",
            file=sys.stderr,
        )
        return None
    try:
        import aiomonitor
    except ImportError:
        print(
            "warning: --aiomonitor needs the aiomonitor package "
            "(installed with the dev group: uv sync)",
            file=sys.stderr,
        )
        return None
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(aiomonitor.start_monitor, loop, host=MONITOR_HOST),
            timeout=timeout_s,
        )
    except (TimeoutError, OSError) as exc:
        print(f"warning: --aiomonitor could not start: {exc}", file=sys.stderr)
        return None


def detach_aiomonitor(monitor: Any | None) -> None:
    """Stop the console; a failing teardown never masks the app's own."""
    if monitor is None:
        return
    with contextlib.suppress(Exception):
        monitor.close()
