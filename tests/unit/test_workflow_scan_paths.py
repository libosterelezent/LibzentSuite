"""Every path a workflow's scan command names must exist in the tree.

The stale-list incident: security.yml's bandit step kept naming the
pre-fold layout (main.py, core/, adapters/, ...) long after the
package wave folded everything under libzentsuite/ — the leg scanned
nothing while the tree moved. test_ci_workflow.SecurityWorkflowTests
guards the bandit list specifically; this module generalizes the
contract to every scan surface CI runs: the arguments actually
carried by the ruff lint/format, pyright, pytest, and bandit
invocations are EXTRACTED from the workflow text, and every
extracted path must exist — a stale addition to any scan list fails
HERE, not as a silently-empty (or erroring) CI leg.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

#: the scan surfaces: (workflow, step name) -> (tool word, whether the
#: invocation carries a subcommand between the tool and its paths —
#: ruff check / ruff format). Step names are pinned by name: a renamed
#: step must carry this module's contract with it.
SCAN_TOOLS: dict[tuple[str, str], tuple[str, bool]] = {
    # the lint surfaces moved from lint.yml into each Tests leg when
    # lint became a step (2026-12-20); the step names traveled unchanged
    ("tests.yml", "Ruff lint (production tree)"): ("ruff", True),
    ("tests.yml", "Ruff format check (production tree)"): ("ruff", True),
    ("tests.yml", "Pyright ratchet (.github/pyright-baseline)"): ("pyright", False),
    ("tests.yml", "Unit / integration / simulation / stress tests (coverage)"): (
        "pytest",
        False,
    ),
    ("security.yml", "Bandit"): ("bandit", False),
}

_STOP = {"&&", "||", "|"}
_JUNK_CHARS = "\"'(){}[]$><\\"


def _is_flag(token: str) -> bool:
    return token.startswith("-") or "=" in token


def _is_junk(token: str) -> bool:
    return not token or any(char in token for char in _JUNK_CHARS) or token in _STOP


def _is_redirection(token: str) -> bool:
    """A shell redirection (``2>/dev/null``, ``>file``, ``2>&1``): the
    shell skips it and keeps reading the command - so does the
    extractor (review round: it used to END the scan list there, and a
    path after a redirection would never be checked)."""
    return token.startswith(">") or (len(token) > 1 and token[0].isdigit() and token[1] == ">")


def _scan_args(script: str, tool: str, *, skip_subcommand: bool) -> list[str]:
    """The path arguments one tool invocation actually carries.

    Finds the tool word, steps over its subcommand (ruff's
    check/format) and any leading flags, then collects the contiguous
    plain tokens — the scan list — until the first flag, operator, or
    shell punctuation ends it.
    """
    words = script.split()
    index = 0
    while index < len(words) and words[index] != tool:
        index += 1
    if index == len(words):
        return []
    index += 1
    if skip_subcommand:
        index += 1  # the check/format subcommand
    while index < len(words) and (_is_flag(words[index]) or _is_junk(words[index])):
        index += 1  # leading flags (-q, -r, --outputjson)
    args: list[str] = []
    while index < len(words):
        word = words[index]
        if _is_redirection(word):
            index += 1  # the shell reads PAST a redirection - so do we
            continue
        if _is_flag(word) or _is_junk(word):
            break
        args.append(word)
        index += 1
    return args


def _cov_targets(script: str) -> list[str]:
    """The --cov= targets of a pytest invocation."""
    return re.findall(r"--cov=([^\s]+)", script)


def _step_run(workflow: str, step_name: str) -> str:
    """The run script of one named step, searched across every job.

    A step or workflow that disappears fails loudly here.
    """
    doc: Any = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    for job in doc["jobs"].values():
        for step in job["steps"]:
            if step.get("name") == step_name:
                return str(step.get("run", ""))
    raise AssertionError(f"{workflow} has no step named {step_name!r}")


def _scanned_paths(workflow: str, step_name: str) -> list[str]:
    tool, skip_subcommand = SCAN_TOOLS[(workflow, step_name)]
    run = _step_run(workflow, step_name)
    paths = _scan_args(run, tool, skip_subcommand=skip_subcommand)
    if tool == "pytest":
        paths += _cov_targets(run)
    return paths


class WorkflowScanPathTests(unittest.TestCase):
    """The workflow scan surfaces carry paths that exist."""

    def test_every_scanned_path_exists_in_the_tree(self) -> None:
        for workflow, step_name in SCAN_TOOLS:
            scanned = _scanned_paths(workflow, step_name)
            self.assertTrue(
                scanned,
                f"{workflow} step {step_name!r}: no scan arguments extracted",
            )
            for path in scanned:
                with self.subTest(workflow=workflow, step=step_name, path=path):
                    self.assertTrue(
                        (REPO_ROOT / path).exists(),
                        f"{workflow} step {step_name!r} scans {path!r}, "
                        "which does not exist in the tree",
                    )

    def test_line_continuations_are_not_paths(self) -> None:
        """A bash line-continuation backslash is shell punctuation, not a
        scan path: on Windows the bare token accidentally exists (the
        drive root), on Linux it never does - the first green Windows
        run masked it until the Linux leg ran the merged tree."""
        for workflow, step_name in SCAN_TOOLS:
            for path in _scanned_paths(workflow, step_name):
                with self.subTest(workflow=workflow, step=step_name, path=path):
                    self.assertNotIn("\\", path)

    def test_every_scan_surface_covers_the_production_tree(self) -> None:
        for workflow, step_name in SCAN_TOOLS:
            with self.subTest(workflow=workflow, step=step_name):
                # the production scope is exactly three paths
                # (preflight.sh's contract): a workflow silently dropping
                # one of them still passed the old two-path check
                for required in ("libzentsuite", "scripts", "plugins"):
                    self.assertIn(required, _scanned_paths(workflow, step_name))

    def test_redirection_does_not_end_the_scan_list(self) -> None:
        """A shell redirection is punctuation the shell reads past: a
        path declared AFTER it still reaches the tool and must still be
        checked (review round: the extractor stopped at ``2>/dev/null``
        and silently accepted the truncated list)."""
        script = "uv run --frozen pyright libzentsuite 2>/dev/null obsolete_core"
        self.assertEqual(
            _scan_args(script, "pyright", skip_subcommand=False),
            ["libzentsuite", "obsolete_core"],
        )

    def test_the_extractor_surfaces_a_stale_path(self) -> None:
        # the incident's shape, pinned as a property of the extraction:
        # a scan list naming a path the tree does not carry must be
        # EXTRACTED (and so fail the existence check above)
        stale = (
            "uv run --frozen ruff check libzentsuite scripts plugins obsolete_core && echo clean"
        )
        self.assertIn("obsolete_core", _scan_args(stale, "ruff", skip_subcommand=True))
        # a path under a live directory stays one token, not a prefix match
        self.assertEqual(
            _scan_args("ruff check libzentsuite/missing", "ruff", skip_subcommand=True),
            ["libzentsuite/missing"],
        )
