"""Smoke tests for scripts/gen_knowledgebase.py: the AST scan's contracts
over a synthetic module (under its own patched root) and the real
plugin-base PLUGIN_API flagging."""

from __future__ import annotations

import textwrap
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import mock

from scripts import gen_knowledgebase

REPO_ROOT = Path(__file__).resolve().parents[2]


class ScanModuleTests(unittest.TestCase):
    """The generator's AST extraction over a synthetic module."""

    def test_scan_extracts_functions_classes_and_docs(self) -> None:
        with TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            path = tmp_root / "sample.py"
            path.write_text(
                textwrap.dedent(
                    """
                    \"\"\"Sample module docstring.\"\"\"

                    def public_fn(arg: int) -> str:
                        \"\"\"A public function.\"\"\"
                        return str(arg)

                    def _private_fn() -> None:
                        return None

                    class Sample:
                        \"\"\"A sample class.\"\"\"

                        def method(self) -> int:
                            \"\"\"A method docstring.\"\"\"
                            return 1
                    """
                ),
                encoding="utf-8",
            )
            # the scan is ROOT-relative by contract; the synthetic tree
            # carries its own root
            with mock.patch.object(gen_knowledgebase, "ROOT", tmp_root):
                info: dict[str, Any] = gen_knowledgebase.scan_module(path, "sample")

        self.assertEqual(info["module"], "sample")
        self.assertEqual(info["path"], "sample.py")
        self.assertIn("Sample module docstring.", info["doc"])
        fn = next(f for f in info["functions"] if f["name"] == "public_fn")
        self.assertTrue(fn["public"])
        self.assertFalse(fn["plugin_api"])
        self.assertEqual(fn["doc"], "A public function.")
        private = next(f for f in info["functions"] if f["name"] == "_private_fn")
        self.assertFalse(private["public"])
        cls = next(c for c in info["classes"] if c["name"] == "Sample")
        self.assertEqual(cls["kind"], "class")
        method = next(m for m in cls["methods"] if m["name"] == "method")
        self.assertEqual(method["doc"], "A method docstring.")

    def test_plugin_api_flag_matches_the_real_plugin_base(self) -> None:
        """The PLUGIN_API set drives the scan's flag on the real file:
        a declared member reads True, an unlisted method stays False."""
        self.assertIn(
            "libzentsuite.core.plugin_base.PluginBase", gen_knowledgebase.PLUGIN_API
        )
        info = gen_knowledgebase.scan_module(
            REPO_ROOT / "libzentsuite" / "core" / "plugin_base.py",
            "libzentsuite.core.plugin_base",
        )
        base = next(c for c in info["classes"] if c["name"] == "PluginBase")
        self.assertTrue(base["plugin_api"])
        context = next(c for c in info["classes"] if c["name"] == "PluginContext")
        self.assertTrue(context["plugin_api"])
        # an unlisted method stays unflagged: the set, not the scan,
        # decides what is plugin API
        repr_method = next(m for m in context["methods"] if m["name"] == "__repr__")
        self.assertFalse(repr_method["plugin_api"])


if __name__ == "__main__":
    unittest.main()
