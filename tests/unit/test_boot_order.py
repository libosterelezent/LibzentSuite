"""The boot-order regression suite: the composition root's wiring
order, pinned by the crash-recovery scenario it protects.

M1 (audit wave, 2026-12-09): the workspace reconciler's first sweep
used to run before the plugin manager was constructed, the send hook
wired, and the scheduler started — a crash-recovered pending signal
was consumed by a chain execution whose invoker failed on an unbound
free variable, the step recorded FAILED, and the signal was acked
delivered: the durable trigger lost, on the ordinary recovery path
this design exists to serve. The sweep now runs with the whole wire
up (the shutdown order's mirror), and this suite boots the REAL
composition twice over the same durable state to pin it.

Deterministic and offline: disposable storage, the production plugins
directory, no Discord connection (the account never starts — the
recovered chain's failure, when there is one, is the honest
plugin-state kind, never the framework's own wiring).
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from libzentsuite.core.workspace.runtime import ChainRuntime
from libzentsuite.core.workspace.signals import SignalOutbox

#: the REAL production plugins directory (the canary suite's rule:
#: the real plugin, not a fixture)
PRODUCTION_PLUGINS = Path(__file__).resolve().parents[2] / "plugins"


class CrashRecoverySweepOrderTests(unittest.IsolatedAsyncioTestCase):
    """A pending signal + a matching chain survive a process death and
    meet a FULLY-WIRED boot on the other side."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="boot-order-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = Path(self.tmp)

    async def _boot(self) -> Any:
        from libzentsuite.core.bootstrap import build

        return await build(
            env_file=str(self.root / "absent.env"),
            config_dir=str(self.root / "config"),
            db_path=str(self.root / "state" / "libzent.db"),
            plugin_dir=str(PRODUCTION_PLUGINS),
            quiet=True,
        )

    async def test_recovered_signal_meets_a_fully_wired_boot(self) -> None:
        # --- life one: workspace, chain, a pending accepted signal ---
        fw = await self._boot()
        try:
            await fw.accounts.add_account("alpha", plugins=["ping"])
            await fw.workspaces.create_workspace("ws")
            await fw.workspaces.join("alpha", "ws")
            spare = ChainRuntime(fw.database.workspaces, service=fw.workspaces)
            await spare.create_chain(
                "ws",
                {
                    "name": "follow-up",
                    "steps": [
                        {
                            "position": 1,
                            "plugin": "ping",
                            "on": {"signal": "ping:chain_go"},
                            "gate": {"handler": "handle_event"},
                        }
                    ],
                },
            )
            outbox = SignalOutbox(fw.database.signals)
            await outbox.accept("alpha", "ping", "chain_go")
        finally:
            # the "crash": no periodic sweep ran yet (the 30s cadence),
            # so the signal stays pending across the teardown
            await fw.shutdown()

        # --- life two: the crash recovery ---
        fw2 = await self._boot()
        try:
            # the FIRST sweep delivered during boot — no periodic tick
            # can fire this early, so this pins the boot sweep itself:
            # the signal is neither pending forever nor silently lost
            deadline = time.monotonic() + 5.0
            runs: list[dict[str, Any]] = []
            while time.monotonic() < deadline:
                pending = await fw2.database.signals.pending(limit=10)
                runs = await fw2.database.workspaces.chain_runs(workspace="ws")
                if not pending and runs:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(await fw2.database.signals.pending(limit=10), [])
            self.assertEqual(len(runs), 1, "the recovered signal never fired its chain")

            # the step's failure (the account never started, so its
            # plugin is honestly inactive) is the PLUGIN-STATE kind —
            # never the framework's own wiring: the invoker resolved
            steps = await fw2.database.workspaces.step_executions(runs[0]["id"])
            self.assertEqual(len(steps), 1)
            self.assertEqual(steps[0]["outcome"], "failed")
            self.assertIn("is not active", steps[0]["error"])
            self.assertNotIn("free variable", steps[0]["error"])
        finally:
            await fw2.shutdown()


if __name__ == "__main__":
    unittest.main()
