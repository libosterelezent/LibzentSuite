"""The local gate's contract (scripts/preflight.sh).

The gate runs against a FAKE ``uv`` — a tiny bash script standing in for
the real one — so these tests are offline, take milliseconds, and never
touch the real toolchain. Found the hard way on 2026-12-20: with pyright
reporting errors, the gate exited 1 without printing a word (``set -e``
met pyright's exit status on a ``pipefail`` pipeline), and a single
error did not even read as a count (pyright says "1 error"; the gate's
pattern wanted "errors"). Skipped, by capability, where no bash runs.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.unit.helpers import find_bash

ROOT = Path(__file__).resolve().parents[2]
PREFLIGHT = ROOT / "scripts" / "preflight.sh"

#: the stand-in: both ruff legs pass, the pyright leg does as told
FAKE_UV = """#!/usr/bin/env bash
case "$*" in
  "run --frozen pyright"*)
    if [ -n "${FAKE_PYRIGHT_LINES:-}" ]; then printf '%s\\n' "$FAKE_PYRIGHT_LINES"; fi
    printf '%s\\n' "$FAKE_PYRIGHT_SUMMARY"
    exit "$FAKE_PYRIGHT_EXIT"
    ;;
esac
exit 0
"""


class PreflightGateTests(unittest.TestCase):
    """The gate must fail closed AND say why — and pass when it should."""

    def setUp(self) -> None:
        bash = find_bash()
        if bash is None:
            self.skipTest("needs a bash this process can run")
        self.bash = bash
        tmp = tempfile.TemporaryDirectory(prefix="lz-preflight-")
        self.addCleanup(tmp.cleanup)
        fake = Path(tmp.name) / "uv"
        fake.write_text(FAKE_UV, newline="\n")
        fake.chmod(0o755)
        self.env = dict(os.environ)
        self.env["PATH"] = str(Path(tmp.name)) + os.pathsep + self.env.get("PATH", "")
        baseline = (ROOT / ".github" / "pyright-baseline").read_text().strip()
        self.baseline = int(baseline)

    def _gate(
        self, summary: str, *, lines: str = "", status: int
    ) -> subprocess.CompletedProcess[str]:
        env = dict(
            self.env,
            FAKE_PYRIGHT_SUMMARY=summary,
            FAKE_PYRIGHT_LINES=lines,
            FAKE_PYRIGHT_EXIT=str(status),
        )
        return subprocess.run(
            [self.bash, PREFLIGHT.as_posix()],
            cwd=ROOT,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )

    def _summary(self, errors: int) -> str:
        """pyright's real wording — "1 error" is singular."""
        noun = "error" if errors == 1 else "errors"
        return f"{errors} {noun}, 0 warnings, 0 informations"

    def test_errors_above_the_baseline_fail_with_the_count_and_the_diagnostics(self) -> None:
        run = self._gate(
            self._summary(self.baseline + 2),
            lines="  /repo/libzentsuite/a.py:1:1 - error: boom (reportAssignmentType)",
            status=1,
        )
        self.assertEqual(run.returncode, 1)
        self.assertIn(f"pyright: {self.baseline + 2} (baseline: {self.baseline})", run.stdout)
        self.assertIn(f"FAIL pyright: {self.baseline} -> {self.baseline + 2}", run.stdout)
        self.assertIn("a.py:1:1 - error: boom", run.stdout)
        self.assertNotIn("PREFLIGHT GREEN", run.stdout)

    def test_a_single_error_reads_as_one(self) -> None:
        """The old pattern wanted "errors"; the most common first slip was
        reported as an unreadable summary instead of a count."""
        run = self._gate(self._summary(1), status=1)
        self.assertIn(f"pyright: 1 (baseline: {self.baseline})", run.stdout)
        self.assertNotIn("no valid diagnostic summary", run.stderr)

    def test_a_matching_run_is_green(self) -> None:
        # pyright exits 1 whenever it reports errors: a non-zero baseline
        # must not make a MATCHING run red
        run = self._gate(self._summary(self.baseline), status=1 if self.baseline else 0)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("PREFLIGHT GREEN", run.stdout)

    def test_a_crashing_pyright_is_named_not_counted(self) -> None:
        run = self._gate("pyright: error: node could not be downloaded", status=2)
        self.assertEqual(run.returncode, 1)
        self.assertIn("no valid diagnostic summary", run.stderr)
        self.assertNotIn("PREFLIGHT GREEN", run.stdout)


if __name__ == "__main__":
    unittest.main()
