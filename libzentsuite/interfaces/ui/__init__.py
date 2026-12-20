"""The Flet UI — the dashboard replacement (interface pivot phase 3).

A Python-native desktop app that talks to the FastAPI core API. This
module ships the SHELL: the page registry, the app scaffold, and the
client that wraps the REST surface. Pages (accounts, workspaces,
plugins, control plane, system) register here and render into the
shell — one navigation model, the same data the CLI sees.

Run standalone (dev): python -m libzentsuite.interfaces.ui
Run embedded (production): flet.app() boots after the FastAPI server.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

LOG = logging.getLogger("libzent.ui")

__all__ = ["ApiClient", "ApiUnavailable", "build_app"]

#: page modules register into this registry (name -> callable building
#: the flet controls); the shell iterates it for the sidebar
PAGES: dict[str, PageBuilder] = {}


def page(name: str) -> Callable[[PageBuilder], PageBuilder]:
    """Decorator: register a page builder under its sidebar name."""

    def _register(builder: PageBuilder) -> PageBuilder:
        PAGES[name] = builder
        return builder

    return _register


#: how long a UI request waits before declaring the core API
#: unreachable: the page builders run on the UI thread, and an
#: unbounded urlopen parks the whole window
_API_TIMEOUT_S = 5.0


class ApiUnavailable(RuntimeError):
    """The core API is unreachable or answered with an error status.

    Carries the one-line cause ("HTTP 401", "connection refused",
    "timed out"); the pages render it as their error state — a page
    builder must never die with a raw traceback (audit R2, 2026-12-10:
    no timeout, no error handling before)."""


class ApiClient:
    """Thin REST client over the FastAPI core API.

    Every request is bounded by ``_API_TIMEOUT_S`` and every transport
    failure raises :class:`ApiUnavailable` — a stalled or absent API
    degrades the page; it never hangs the UI thread."""

    def __init__(self, base_url: str = "http://127.0.0.1:8070", token: str = "") -> None:
        self._base = base_url.rstrip("/")
        self._token = token

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        url = f"{self._base}{path}"
        headers = {"Content-Type": "application/json"}
        if self._token:
            headers["X-API-Token"] = self._token
        data = json.dumps(body).encode() if body else None
        request = Request(url, data=data, headers=headers, method=method)
        # Bandit B310: the base URL is the operator-configured local API
        # endpoint (never user-supplied HTML input).
        try:
            with urlopen(request, timeout=_API_TIMEOUT_S) as response:  # nosec B310
                if response.status == 204:
                    return None
                return json.loads(response.read())
        except HTTPError as exc:
            raise ApiUnavailable(f"HTTP {exc.code}: {exc.reason}") from exc
        except URLError as exc:
            raise ApiUnavailable(f"core API unreachable: {exc.reason}") from exc
        except TimeoutError as exc:
            raise ApiUnavailable(f"core API timed out after {_API_TIMEOUT_S:.0f}s") from exc
        except OSError as exc:
            # socket-level failures the narrower arms miss (connection
            # reset mid-read, refused before HTTP): URLError is an
            # OSError too, so this arm subsumes it (review wave round,
            # 2026-12-10 — an interrupted response body used to escape
            # as a raw exception and kill the page builder)
            raise ApiUnavailable(f"core API transport failed: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise ApiUnavailable(f"core API returned malformed JSON: {exc}") from exc

    def get(self, path: str) -> Any:
        return self._request("GET", path)

    def post(self, path: str, body: dict[str, Any] | None = None) -> Any:
        return self._request("POST", path, body)

    def delete(self, path: str) -> Any:
        return self._request("DELETE", path)


#: a page builder: renders one page's flet controls into the shell. The
#: flet param/return stay Any because flet is deliberately absent from the
#: type-check environment (see the pyright override in pyproject.toml).
type PageBuilder = Callable[[Any, ApiClient], Any]


def build_app(client: ApiClient) -> Callable[[Any], None]:
    """Build the flet application shell with every registered page.

    Returns the flet app target — ``Callable[[ft.Page], None]``; the page
    type stays Any because flet is deliberately absent from the type-check
    environment (see the pyright override in pyproject.toml).
    """
    import flet as ft

    def _shell(page: ft.Page) -> None:
        page.title = "LibzentSuite"
        page.theme_mode = ft.ThemeMode.DARK
        rail = ft.NavigationRail(
            selected_index=0,
            label_type=ft.NavigationRailLabelType.ALL,
            destinations=[
                ft.NavigationRailDestination(icon=ft.Icons.DASHBOARD, label=name.title())
                for name in PAGES
            ],
        )
        content = ft.Container(expand=True, padding=16)

        def _navigate(e: ft.ControlEvent) -> None:
            if e.control.selected_index is not None:
                name = list(PAGES)[e.control.selected_index]
                builder = PAGES[name]
                content.content = builder(page, client)
                page.update()

        rail.on_change = _navigate
        # initial page
        if PAGES:
            first = next(iter(PAGES))
            content.content = PAGES[first](page, client)

        page.add(
            ft.Row(
                [rail, ft.VerticalDivider(width=1), content],
                expand=True,
            )
        )

    return _shell


# ------------------------------------------------------------------ pages


def _error_state(title: str, exc: ApiUnavailable) -> Any:
    """One page's error state: the API's failure rendered, never a dead
    page builder (AGENTS.md §6: every component defines its error
    state)."""
    import flet as ft

    return ft.Column(
        [
            ft.Text(title, size=24, weight=ft.FontWeight.BOLD),
            ft.Text(f"unavailable: {exc}", color=ft.Colors.ERROR),
            ft.Text("the core API may be down — retry from the sidebar", size=12),
        ],
        spacing=12,
    )


def _status_facts(data: dict[str, Any]) -> list[tuple[str, str]]:
    """The status page's (label, value) lines from ``ControlAPI.status()``.

    The REAL payload contract: the accounts are a LIST, the suite
    health rides the overseer line, and no 'status'/'plugins' keys ever
    existed (the old page rendered a test stub's shape). An unmeasured
    count is never rendered as a measured zero: with monitoring unwired
    the payload carries ``"overseer": null``, and both the health and
    the incident count read ``unknown`` (PR #48 review)."""
    overseer = data.get("overseer")
    if not isinstance(overseer, dict):
        overseer = None
    health = str(overseer.get("health", "unknown")) if overseer else "unknown"
    incidents = overseer.get("incidents_open") if overseer else None
    measured = isinstance(incidents, int) and not isinstance(incidents, bool)
    return [
        ("Health", health),
        ("Accounts", str(len(data.get("accounts") or []))),
        ("Open incidents", str(incidents) if measured else "unknown"),
        ("Warnings", str(len(data.get("warnings") or []))),
        ("Uptime", f"{data.get('uptime_s', 0):.0f}s"),
    ]


def _register_default_pages() -> None:
    """Register the built-in pages (imported lazily — flet at runtime)."""

    @page("status")
    def _status_page(page: Any, client: ApiClient) -> Any:
        import flet as ft

        try:
            data = client.get("/api/status") or {}
        except ApiUnavailable as exc:
            return _error_state("System", exc)

        return ft.Column(
            [
                ft.Text("System", size=24, weight=ft.FontWeight.BOLD),
                *(ft.Text(f"{label}: {value}") for label, value in _status_facts(data)),
                ft.ElevatedButton(
                    "Emergency Stop",
                    icon=ft.Icons.STOP_CIRCLE,
                    on_click=lambda e: client.post("/api/estop"),
                ),
            ],
            spacing=12,
        )

    @page("accounts")
    def _accounts_page(page: Any, client: ApiClient) -> Any:
        import flet as ft

        try:
            accounts = client.get("/api/accounts") or []
        except ApiUnavailable as exc:
            return _error_state("Accounts", exc)
        rows = [
            ft.DataRow(
                cells=[
                    ft.DataCell(ft.Text(a.get("name", ""))),
                    ft.DataCell(ft.Text(a.get("status", ""))),
                    ft.DataCell(ft.Text(str(a.get("workspace") or "-"))),
                    ft.DataCell(ft.Text(", ".join(a.get("assigned_plugins", [])))),
                ]
            )
            for a in accounts
        ]
        return ft.Column(
            [
                ft.Text("Accounts", size=24, weight=ft.FontWeight.BOLD),
                ft.DataTable(
                    columns=[
                        ft.DataColumn(ft.Text("Name")),
                        ft.DataColumn(ft.Text("Status")),
                        ft.DataColumn(ft.Text("Workspace")),
                        ft.DataColumn(ft.Text("Plugins")),
                    ],
                    rows=rows,
                ),
            ],
            spacing=12,
        )

    @page("workspaces")
    def _workspaces_page(page: Any, client: ApiClient) -> Any:
        import flet as ft

        try:
            workspaces = client.get("/api/workspaces") or []
        except ApiUnavailable as exc:
            return _error_state("Workspaces", exc)
        rows = [
            ft.DataRow(
                cells=[
                    ft.DataCell(ft.Text(w.get("name", ""))),
                    ft.DataCell(ft.Text(str(w.get("member_count", 0)))),
                    ft.DataCell(ft.Text("paused" if w.get("paused") else "active")),
                    ft.DataCell(ft.Text(str(w.get("generation", 1)))),
                ]
            )
            for w in workspaces
        ]
        return ft.Column(
            [
                ft.Text("Workspaces", size=24, weight=ft.FontWeight.BOLD),
                ft.DataTable(
                    columns=[
                        ft.DataColumn(ft.Text("Name")),
                        ft.DataColumn(ft.Text("Members")),
                        ft.DataColumn(ft.Text("State")),
                        ft.DataColumn(ft.Text("Generation")),
                    ],
                    rows=rows,
                ),
            ],
            spacing=12,
        )

    @page("logs")
    def _logs_page(page: Any, client: ApiClient) -> Any:
        import flet as ft

        try:
            logs = client.get("/api/logs?limit=50") or []
        except ApiUnavailable as exc:
            return _error_state("Logs", exc)
        return ft.Column(
            [
                ft.Text("Logs", size=24, weight=ft.FontWeight.BOLD),
                ft.ListView(
                    [
                        ft.Text(
                            f"[{e.get('severity', 'INFO')}] {e.get('source', '')}"
                            f": {e.get('message', '')}",
                            size=12,
                            selectable=True,
                        )
                        for e in logs
                    ],
                    expand=True,
                ),
            ],
            spacing=12,
        )


_register_default_pages()
