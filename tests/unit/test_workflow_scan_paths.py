"""Every path a workflow's scan commands name must exist in the tree.

The stale-list incident: security.yml's bandit step kept naming the
pre-fold layout (main.py, core/, adapters/, ...) long after the
package wave folded everything under libzentsuite/ — the leg scanned
nothing while the tree moved. test_ci_workflow.SecurityWorkflowTests
guards the bandit list specifically; this module generalizes the
contract to every scan surface CI runs — the ruff lint/format lists,
the pyright ratchet, the pytest suite path, the coverage targets, and
the bandit list. A workflow that names a path the tree no longer
carries fails HERE, not as a silently-empty CI leg.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

#: the scan-path contract, pinned by name (the test_ci_workflow
#: precedent: RULESET_CONTEXTS mirrors master's ruleset the same way).
#: (workflow, step name) -> the repo-relative paths that step scans.
SCAN_PATHS: dict[tuple[str, str], list[str]] = {
    ("tests.yml", "Ruff lint (production tree)"): [
        "libzentsuite",
        "scripts",
        "plugins",
    ],
    ("tests.yml", "Ruff format check (production tree)"): [
        "libzentsuite",
        "scripts",
        "plugins",
    ],
    ("tests.yml", "Pyright ratchet (.github/pyright-baseline)"): [
        "libzentsuite",
        "scripts",
        "plugins",
    ],
    ("tests.yml", "Unit / integration / simulation / stress tests (coverage)"): [
        "libzentsuite",
        "scripts",
        "plugins",
        "tests",
    ],
    ("security.yml", "Bandit"): [
        "libzentsuite",
        "scripts",
        "plugins",
    ],
}


def _step_run(workflow: str, step_name: str) -> str:
    """The run script of one named step, searched across every job.

    A step or workflow that disappears fails loudly here — a renamed
    step must carry this module's contract with it.
    """
    doc = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    for job in doc["jobs"].values():
        for step in job["steps"]:
            if step.get("name") == step_name:
                return str(step.get("run", ""))
    raise AssertionError(f"{workflow} has no step named {step_name!r}")


class WorkflowScanPathTests(unittest.TestCase):
    """The workflow scan surfaces name paths that exist."""

    def test_every_scan_path_exists_in_the_tree(self) -> None:
        for (workflow, step_name), paths in SCAN_PATHS.items():
            run = _step_run(workflow, step_name)
            for path in paths:
                with self.subTest(workflow=workflow, step=step_name, path=path):
                    self.assertRegex(run, rf"\b{re.escape(path)}\b")
                    self.assertTrue(
                        (REPO_ROOT / path).exists(),
                        f"{workflow} step {step_name!r} scans {path!r}, "
                        "which does not exist in the tree",
                    )

    def test_every_scan_surface_covers_the_production_tree(self) -> None:
        for (_workflow, _step), paths in SCAN_PATHS.items():
            self.assertIn("libzentsuite", paths)
            self.assertIn("plugins", paths)
