"""Flet UI tests — the shell, the client, and the page registry."""

from __future__ import annotations

import json
import unittest
from typing import Any
from unittest import mock

from libzentsuite.interfaces.ui import PAGES, ApiClient, ApiUnavailable, page


class ApiClientTests(unittest.TestCase):
    def test_get_fetches_json(self) -> None:
        client = ApiClient(base_url="http://x", token="t")
        with mock.patch("libzentsuite.interfaces.ui.urlopen") as mock_open:
            mock_open.return_value.__enter__.return_value = mock.MagicMock(
                status=200, read=lambda: json.dumps({"ok": True}).encode()
            )
            result = client.get("/api/status")
        self.assertEqual(result, {"ok": True})

    def test_post_sends_body(self) -> None:
        client = ApiClient(base_url="http://x", token="t")
        with mock.patch("libzentsuite.interfaces.ui.urlopen") as mock_open:
            mock_open.return_value.__enter__.return_value = mock.MagicMock(
                status=200, read=lambda: b"{}"
            )
            client.post("/api/accounts", {"name": "beta"})
            request = mock_open.call_args[0][0]
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.full_url, "http://x/api/accounts")
            self.assertEqual(request.get_header("X-api-token"), "t")

    def test_a_non_2xx_maps_to_api_unavailable(self) -> None:
        """R2 (audit 2026-12-10): a non-2xx used to kill the page
        builder with a raw traceback."""
        from urllib.error import HTTPError

        client = ApiClient(base_url="http://x")
        with mock.patch("libzentsuite.interfaces.ui.urlopen") as mock_open:
            mock_open.side_effect = HTTPError(
                "http://x/api/status",
                401,
                "invalid token",
                None,
                None,  # type: ignore[arg-type]
            )
            with self.assertRaises(ApiUnavailable) as ctx:
                client.get("/api/status")
        self.assertIn("HTTP 401", str(ctx.exception))

    def test_a_connection_failure_maps_to_api_unavailable(self) -> None:
        from urllib.error import URLError

        client = ApiClient(base_url="http://x")
        with mock.patch("libzentsuite.interfaces.ui.urlopen") as mock_open:
            mock_open.side_effect = URLError("connection refused")
            with self.assertRaises(ApiUnavailable) as ctx:
                client.get("/api/status")
        self.assertIn("unreachable", str(ctx.exception))

    def test_every_request_is_bounded_by_a_timeout(self) -> None:
        """The UI thread must never park on an unbounded urlopen — the
        page builders run synchronously on it."""
        client = ApiClient(base_url="http://x")
        with mock.patch("libzentsuite.interfaces.ui.urlopen") as mock_open:
            mock_open.return_value.__enter__.return_value = mock.MagicMock(
                status=200, read=lambda: b"{}"
            )
            client.get("/api/status")
        self.assertEqual(mock_open.call_args[1].get("timeout"), 5.0)


class PageRegistryTests(unittest.TestCase):
    def test_default_pages_registered(self) -> None:
        for name in ("status", "accounts", "workspaces", "logs"):
            self.assertIn(name, PAGES, name)

    def test_decorator_registers(self) -> None:
        @page("custom")
        def _builder(page_ref: Any, client: Any) -> None:
            return None

        self.assertIn("custom", PAGES)
        del PAGES["custom"]  # cleanup


class StatusFactsTests(unittest.TestCase):
    """The status page's lines are computed without flet, so they are
    testable here. PR #48 review: with monitoring unwired the page read
    "Open incidents: 0" for a count nobody measured."""

    def test_unwired_monitoring_reads_unknown_never_zero(self) -> None:
        from libzentsuite.interfaces.ui import _status_facts

        facts = dict(
            _status_facts({"overseer": None, "accounts": [], "warnings": [], "uptime_s": 1.0})
        )
        self.assertEqual(facts["Health"], "unknown")
        self.assertEqual(facts["Open incidents"], "unknown")

    def test_a_measured_zero_stays_zero(self) -> None:
        from libzentsuite.interfaces.ui import _status_facts

        facts = dict(
            _status_facts(
                {
                    "overseer": {"health": "healthy", "incidents_open": 0},
                    "accounts": [{"name": "a"}],
                    "warnings": ["w"],
                    "uptime_s": 61.4,
                }
            )
        )
        self.assertEqual(facts["Health"], "healthy")
        self.assertEqual(facts["Open incidents"], "0")
        self.assertEqual(facts["Accounts"], "1")
        self.assertEqual(facts["Warnings"], "1")
        self.assertEqual(facts["Uptime"], "61s")

    def test_a_missing_count_is_unknown(self) -> None:
        from libzentsuite.interfaces.ui import _status_facts

        facts = dict(_status_facts({"overseer": {"health": "degraded"}}))
        self.assertEqual(facts["Health"], "degraded")
        self.assertEqual(facts["Open incidents"], "unknown")


if __name__ == "__main__":
    unittest.main()
