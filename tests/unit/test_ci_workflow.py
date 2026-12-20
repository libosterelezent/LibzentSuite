"""
The CI workflow's contracts that nothing online enforces.

``.github/workflows/tests.yml`` is read as data. What is pinned here:

* the check names. master's ruleset requires each context BY NAME —
  ``Tests / Windows (py-3.13)``, ``Tests / Linux (py-3.13)`` and
  ``Build docs`` — carried LITERALLY in the matrix template: a renamed
  leg never reports, and every pull request to master then waits on a
  check that does not exist.
* each required leg runs on the platform its name claims, under bash;
  the suite is green on both (the owner's platform and the Linux proof).
* lint rides INSIDE each leg as steps — ruff, the export sync, the
  pyright ratchet — so a lint failure fails the leg's check; no
  workflow may report a separate Lint check, and the sdist + wheel
  build rides each leg too: a ruleset waiting on a check nothing
  reports would block every merge to master.
* one step per name, and no bare ``python3``. A duplicated step ran pyright
  twice per leg, and ``python3`` is whichever interpreter the runner has.

Set ``LZ_CHECK_RULESET=1`` to compare the name against the LIVE ruleset
instead of the literal. That needs ``gh`` and the network, so it is never
part of a routine run.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import unittest
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "tests.yml"
RULESET_BRANCH = "master"


#: The interpreter CI runs (the declared minimum; the pyproject
#: classifiers match it).
CI_PYTHON = "3.13"

#: A mirror of master's ruleset (``required_status_checks``) — ALL THREE
#: contexts, in the ruleset's own order: the docs gate and both platform
#: test legs. Lint is no longer a context of its own (owner decision
#: 2026-12-20): ruff, the export sync and the pyright ratchet run as
#: steps INSIDE each leg, so a lint failure fails the leg's check.
#: Re-verify against the live one with ``LZ_CHECK_RULESET=1`` whenever
#: either side changes.
RULESET_CONTEXTS = (
    "Build docs",
    f"Tests / Windows (py-{CI_PYTHON})",
    f"Tests / Linux (py-{CI_PYTHON})",
)

#: The subset of the mirror that must be a LEG of the test matrix (the
#: docs context is that check's own name, verified there).
MATRIX_REQUIRED = (
    f"Tests / Windows (py-{CI_PYTHON})",
    f"Tests / Linux (py-{CI_PYTHON})",
)

#: ``python3`` as a whole shell word: not part of a path, a version,
#: another name or a ``#``-joined word (``/usr/bin/python3``, ``python3.10``,
#: ``python3.exe``, ``a#python3``). Whatever shell syntax sits next to it does
#: not matter: ``python3<<'PY'`` (a heredoc), ``out=$(python3 x)`` and
#: ``python3;`` all invoke it.
_BARE_PYTHON3 = re.compile(r"(?<![\w./#-])python3(?![\w.])")

#: a ``#`` opens a comment only at the start of a word: at the line start,
#: or right after one of these
_COMMENT_PREFIXES = " \t;&|("


def _command_part(line: str) -> str:
    """The part of a shell line that the shell executes.

    Cut at the first ``#`` that opens a comment. A ``#`` does that only
    outside quotes and at the start of a word: in ``echo '#'; python3 x`` it
    is a quoted character and the second command stays, ``a#b`` is one word,
    and ``echo ok # python3`` loses its tail. Outside single quotes a
    backslash makes the next character literal, so ``\\"`` opens nothing and
    ``\\#`` is an ordinary character.
    """
    quote = ""
    in_word = False
    index = 0
    while index < len(line):
        char = line[index]
        if quote != "'" and char == "\\":
            index += 2
            in_word = True
            continue
        if quote:
            if char == quote:
                quote = ""
            in_word = True
        elif char in "'\"":
            quote = char
            in_word = True
        elif char == "#" and not in_word:
            return line[:index]
        else:
            in_word = char not in _COMMENT_PREFIXES
        index += 1
    return line


def _bare_python3_lines(script: str) -> list[str]:
    """The lines of `script` that invoke a bare ``python3``."""
    return [
        line.strip() for line in script.splitlines() if _BARE_PYTHON3.search(_command_part(line))
    ]


def _load_job() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    job = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["tests"]
    legs = job["strategy"]["matrix"]["include"]
    return job, legs


def _leg_name(job: dict[str, Any], leg: dict[str, Any]) -> str:
    out: str = job["name"]
    for key in leg:  # every matrix key the job name may consume
        out = out.replace("${{ matrix." + key + " }}", str(leg[key]))
    return out


class TestWorkflowMatrix(unittest.TestCase):
    """Legs and the check names a ruleset depends on."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.job, cls.legs = _load_job()
        cls.names = [_leg_name(cls.job, leg) for leg in cls.legs]

    def test_every_placeholder_in_the_job_name_is_consumed(self) -> None:
        for name in self.names:
            self.assertNotIn("${{", name)

    def test_leg_names_are_unique(self) -> None:
        self.assertEqual(sorted(self.names), sorted(set(self.names)))

    def test_every_required_context_exists_by_name(self) -> None:
        # containment, not exclusivity: the Windows leg carries the
        # ruleset-required name LITERALLY; other legs (the Linux matrix
        # entry) must not displace it — a renamed required leg never
        # reports and every PR to master then blocks
        for context in MATRIX_REQUIRED:
            self.assertIn(
                context,
                self.names,
                f"master's ruleset requires {context!r} by name",
            )

    def test_the_legs_run_ci_python(self) -> None:
        # the interpreter is pinned once, in the job's setup-python step,
        # and carried in every leg's name — the legs share the steps
        for name in self.names:
            self.assertIn(f"(py-{CI_PYTHON})", name)
        setup = [s for s in self.job["steps"] if str(s.get("uses", "")).startswith("actions/setup-python")]
        self.assertEqual([s.get("with", {}).get("python-version") for s in setup], [CI_PYTHON])

        # each ruleset-required leg proves ITS platform: the matrix
        # platform key (Windows/Linux) maps to windows-*/ubuntu-* — the
        # suite is green on both platforms, and the ruleset waits on
        # both (2026-12-20)
        expected = {"windows": "windows-", "linux": "ubuntu-"}
        for leg, name in zip(self.legs, self.names):
            if name in MATRIX_REQUIRED:
                self.assertTrue(
                    leg["os"].startswith(expected[leg["platform"].lower()]),
                    f"{name!r} must run on {expected[leg['platform'].lower()]}*,"
                    f" saw {leg['os']!r}",
                )

    def test_lint_rides_each_leg(self) -> None:
        """Lint is a step of every leg (owner decision 2026-12-20): ruff,
        the export sync and the pyright ratchet fail the leg's check. No
        workflow may report a separate Lint check — a ruleset waiting on
        one would block every merge."""
        runs = [str(step.get("run", "")) for step in self.job["steps"]]
        for needle in ("ruff check", "ruff format --check", "uv export --locked", "pyright --outputjson"):
            self.assertTrue(any(needle in r for r in runs), f"the lint step {needle!r} is missing")
        for path in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")):
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
            for job in (doc.get("jobs") or {}).values():
                self.assertNotEqual(
                    job.get("name"), "Lint", f"{path.name} reports a Lint check"
                )

    def test_the_docs_gate_is_part_of_the_mirror(self) -> None:
        """Offline: the mirrored docs context is the tests workflow's own
        docs job name — a rename on either side drifts the mirror."""
        doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        docs_name = doc["jobs"]["docs"].get("name")
        self.assertEqual(docs_name, "Build docs")
        self.assertIn(docs_name, RULESET_CONTEXTS)

    def test_legs_match_the_live_ruleset(self) -> None:
        """Opt-in: ``LZ_CHECK_RULESET=1`` (needs ``gh`` and the network)."""
        if os.environ.get("LZ_CHECK_RULESET") != "1":
            self.skipTest("set LZ_CHECK_RULESET=1 to compare against the live ruleset")
        slug = subprocess.run(
            ["git", "remote", "get-url", "origin"],  # a fixed query, no shell
            cwd=REPO_ROOT,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout.strip()
        match = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/?$", slug)
        assert match is not None, slug
        rules = subprocess.run(
            ["gh", "api", f"repos/{match.group(1)}/rules/branches/{RULESET_BRANCH}"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout

        required = next(
            rule["parameters"]["required_status_checks"]
            for rule in json.loads(rules)
            if rule["type"] == "required_status_checks"
        )
        reported = list(self.names)
        tests_doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        docs_name = tests_doc["jobs"]["docs"].get("name")
        if docs_name:
            reported.append(docs_name)
        for context in required:
            self.assertIn(
                context["context"],
                reported,
                f"the live ruleset requires {context['context']!r}, no check reports it",
            )
        # and the mirror is bidirectional: every offline-mirrored context
        # must be REQUIRED live - a ruleset that dropped the Windows leg
        # (or trimmed to the Linux one) would otherwise pass the
        # containment above (review round)
        live = [c["context"] for c in required]
        for context in RULESET_CONTEXTS:
            self.assertIn(
                context,
                live,
                f"the live ruleset does not require the mirrored {context!r}",
            )

    def test_no_standalone_build_check_remains(self) -> None:
        """The sdist + wheel build rides INSIDE each Tests leg
        (2026-12-20): the standalone job ran on Windows only, so Linux
        never built the artifacts. No job may carry the old check's name
        — a ruleset waiting on "Build sdist + wheel" would block every
        merge, because nothing reports it anymore."""
        doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.assertNotIn("build", doc["jobs"])
        job_names = [job.get("name") for job in doc["jobs"].values()]
        self.assertNotIn("Build sdist + wheel", job_names)


class TestWorkflowSteps(unittest.TestCase):
    """How the job's steps run."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.job, _ = _load_job()
        cls.steps = cls.job["steps"]

    def test_every_step_runs_under_bash(self) -> None:
        # A Windows runner defaults to pwsh: $(...), && and [ ] all fail there
        doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.assertEqual(doc["defaults"]["run"]["shell"], "bash")
        job_default = self.job.get("defaults", {}).get("run", {}).get("shell")
        self.assertIn(job_default, (None, "bash"))
        overrides = [s["name"] for s in self.steps if s.get("shell") not in (None, "bash")]
        self.assertEqual(overrides, [])

    def test_step_names_are_unique(self) -> None:
        # a duplicated block ran pyright twice per leg (a `uses:` step is
        # identified by its action — it carries no name)
        names = [s.get("name") or s["uses"] for s in self.steps]
        self.assertEqual(sorted(names), sorted(set(names)))

    def test_the_build_rides_every_leg(self) -> None:
        """One build step in the job every matrix leg shares: both
        platforms build the sdist + wheel (the pyproject inventory
        contract) — after the exact-lock install, before the suite, so a
        packaging break fails fast (2026-12-20)."""
        runs = [str(step.get("run", "")) for step in self.steps]
        builds = [r for r in runs if "uv build" in r]
        self.assertEqual(len(builds), 1, "exactly one build step, shared by every leg")
        names = [step.get("name") for step in self.steps]
        build_name = "Build sdist + wheel (the pyproject inventory contract)"
        install_name = "Install dependencies (exact lock; fails on pyproject/lock drift)"
        suite_name = "Unit / integration / simulation / stress tests (coverage)"
        self.assertLess(names.index(install_name), names.index(build_name))
        self.assertLess(names.index(build_name), names.index(suite_name))

    def test_no_step_invokes_a_bare_python3(self) -> None:
        # `python3` is whichever interpreter the runner has on PATH, not
        # necessarily the project's
        offenders = [
            f"{step['name']}: {line}"
            for step in self.steps
            for line in _bare_python3_lines(str(step.get("run", "")))
        ]
        self.assertEqual(offenders, [])

    def test_a_hash_inside_quotes_is_not_a_comment(self) -> None:
        # A plain split at the first `#` saw `echo '` here and let the
        # command through
        self.assertEqual(
            _bare_python3_lines("echo '#'; python3 -m pytest"),
            ["echo '#'; python3 -m pytest"],
        )
        self.assertEqual(
            _bare_python3_lines('echo "#"; python3 x.py'),
            ['echo "#"; python3 x.py'],
        )
        # a real comment is skipped, with or without a space before the hash
        self.assertEqual(_bare_python3_lines("echo ok # python3 -m pytest"), [])
        self.assertEqual(_bare_python3_lines("echo ok #python3"), [])
        # a hash that does not start a word is part of the word
        self.assertEqual(_bare_python3_lines("echo a#python3"), [])

    def test_an_escaped_quote_opens_nothing(self) -> None:
        # Outside single quotes a backslash makes the next character
        # literal. The scanner used to open a string at the escaped quote
        # and then took the hash for a comment, missing the command.
        self.assertEqual(
            _bare_python3_lines('echo \\" " # "; python3 -m pytest'),
            ['echo \\" " # "; python3 -m pytest'],
        )
        self.assertEqual(
            _bare_python3_lines("echo \\' ' # '; python3 x.py"),
            ["echo \\' ' # '; python3 x.py"],
        )
        # an escaped hash is a literal character, not a comment
        self.assertEqual(
            _bare_python3_lines("echo \\# ; python3 x.py"), ["echo \\# ; python3 x.py"]
        )
        # an escaped quote INSIDE a string does not end it, so the hash
        # after the string is a real comment
        self.assertEqual(_bare_python3_lines('echo "a\\"b" # python3 x.py'), [])
        # inside single quotes a backslash is literal and escapes nothing
        self.assertEqual(_bare_python3_lines("echo '\\' # python3 x.py"), [])

    def test_the_bare_python3_probe_catches_every_shell_form(self) -> None:
        # The probe guards the workflow, and the workflow holds no offender
        # for it to catch, so nothing else would notice a probe that had gone
        # blind. Pin what it must catch and what it must spare.
        invokes = (
            "python3 -m pytest",
            "  python3 x.py",
            "python3<<'PY'",
            "python3 < script.py",
            "uv run ruff check && python3 x.py",
            "uv run ruff check || python3 x.py",
            "python3 a.py; python3 b.py",
            "out=$(python3 x.py)",
            "out=`python3 x.py`",
            "out=$(python3 x.py | tail -1)",
            "! python3 x.py",
            "{ python3 x.py; }",
            "( cd sub && python3 x.py )",
            "if true; then python3 x.py; fi",
        )
        spares = (
            "/usr/bin/python3 x.py",
            "python3.10 x.py",
            "python3.exe x.py",
            "uv run --python 3.13 python -m pytest",
            "pyenv install 3.13.0",
            "echo a#python3",
        )
        for line in invokes:
            with self.subTest(line=line):
                self.assertRegex(line, _BARE_PYTHON3)
        for line in spares:
            with self.subTest(line=line):
                self.assertNotRegex(line, _BARE_PYTHON3)


SECURITY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "security.yml"


class SecurityWorkflowTests(unittest.TestCase):
    """The security legs' contracts: the Bandit scan list must name
    paths that EXIST and cover the production package — a restructure
    without its workflow update ships a security leg that scans
    nothing (the package wave folded core/adapters/interfaces/
    database/parsers under ``libzentsuite/`` and the list kept naming
    the old top-level dirs; the owner caught it)."""

    def _bandit_scan_list(self) -> list[str]:
        security = yaml.safe_load(SECURITY_WORKFLOW.read_text(encoding="utf-8"))
        steps = security["jobs"]["static-security"]["steps"]
        runs = [str(s["run"]) for s in steps if "bandit" in str(s.get("run", ""))]
        self.assertEqual(len(runs), 1, "one bandit step, exactly")
        words = " ".join(runs[0].split())
        self.assertIn("-r", words)
        after = words.split("-r", 1)[1].split()
        scanned: list[str] = []
        for word in after:
            if word.startswith("-"):
                break
            scanned.append(word)
        return scanned

    def test_the_bandit_scan_list_names_existing_paths(self) -> None:
        scanned = self._bandit_scan_list()
        self.assertTrue(scanned, "the bandit scan list must not be empty")
        for name in scanned:
            with self.subTest(path=name):
                self.assertTrue(
                    (REPO_ROOT / name).exists(),
                    f"security.yml scans {name!r}, which does not exist in the tree",
                )

    def test_the_bandit_scan_covers_the_production_package(self) -> None:
        scanned = self._bandit_scan_list()
        self.assertIn("libzentsuite", scanned)
        self.assertIn("plugins", scanned)
