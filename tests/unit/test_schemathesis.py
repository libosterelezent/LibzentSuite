"""Schemathesis: property-based API tests over the FastAPI app's own
OpenAPI schema — in process, offline, fake state only (no real
tokens, no Discord, no network).

Two properties, both over the app's full declared route surface:

* THE GATE: every route, every generated request, no token -> 401.
  The gate is build_app's own code, so this exercises the exact
  production fail-closed path at the schema level — no handler ever
  runs without the token.
* THE CONTRACT: every route, generated request WITH the token -> a
  schema-declared response, never a 5xx.

Scoping note (deliberate, not silently narrowed): the properties ride
the fake ControlAPI — the same loop-agnostic stub test_fastapi uses.
Driving the REAL stack in process would need its aiosqlite
repositories to hop loops (schemathesis's in-process transport runs
each case on its own portal), which the loop-bound database layer
cannot do; that contract path is covered where it belongs, by
tests/integration/test_full_stack.py over a temporary database and
the simulated Discord boundary.

Deterministic on CI via the derandomized "ci" profile (conftest.py).
"""

from __future__ import annotations

from typing import Any

import schemathesis
from fastapi import FastAPI
from schemathesis.checks import (
    allow_header_conformance,
    content_type_conformance,
    not_a_server_error,
    response_headers_conformance,
    response_schema_conformance,
    status_code_conformance,
)

from libzentsuite.interfaces.api.app import build_app
from tests.unit.test_fastapi import _stub_api

#: a SYNTHETIC token — the property surface, never a real credential
TEST_TOKEN = "schemathesis-synthetic-token"

_APP: FastAPI = build_app(_stub_api(), token=TEST_TOKEN)  # type: ignore[arg-type]
_SCHEMA = schemathesis.openapi.from_asgi("/openapi.json", _APP)

_AUTH = {"X-API-Token": TEST_TOKEN}
#: the classic response-conformance checks the contract property runs
_CONFORMANCE_CHECKS = [
    not_a_server_error,
    status_code_conformance,
    response_schema_conformance,
    content_type_conformance,
    allow_header_conformance,
    response_headers_conformance,
]


@_SCHEMA.parametrize()
def test_the_token_gate_fails_closed_everywhere(case: Any) -> None:
    """No credential -> NEVER a success on any route."""
    # strip the scheme-generated token too: the property is the
    # gate WITHOUT any credential. 4.35 also fuzzes methods beyond
    # the declared set (a TRACE to a GET route), where 404/405 is the
    # correct rejection — the invariant is NO UNAUTHENTICATED 2xx
    case.headers = {k: v for k, v in (case.headers or {}).items() if k != "X-API-Token"}
    response = case.call()
    assert not 200 <= response.status_code < 300, (
        f"{case.method} {case.path} answered {response.status_code} without a token"
    )


@_SCHEMA.parametrize()
def test_the_contract_holds_with_a_valid_token(case: Any) -> None:
    """Every generated request: a schema-declared response, never a 5xx."""
    # the CASE-level header (not a call kwarg): FastAPI declares
    # X-API-Token as an OpenAPI security scheme, so schemathesis
    # generates its own (invalid) token there — replacing it with the
    # valid one rides every transport (4.35 drops call-time headers
    # when the case carries none, a quirk verified by probe)
    case.headers = {**(case.headers or {}), **_AUTH}
    response = case.call()
    # FastAPI's OWN gap, reported not fixed here: a malformed-JSON
    # body is rejected with 400 "error parsing the body", a status
    # FastAPI never declares in the schema (it declares 422 only) —
    # every FastAPI app carries this; the property treats the parse
    # rejection as conformant, 5xx still fails. The checks run the
    # CLASSIC conformance set explicitly: 4.35's positive/negative-
    # data and auth-aware modes assume schemathesis OWNS the auth
    # lifecycle, which the token-swap design cannot give them
    try:
        parse_rejection = response.status_code == 400 and "parsing the body" in str(
            response.json().get("detail", "")
        )
    except ValueError:
        parse_rejection = False
    if not parse_rejection:
        case.validate_response(response, checks=_CONFORMANCE_CHECKS)


def test_the_schema_covers_the_whole_route_surface() -> None:
    """The properties see every declared operation, not a subset."""
    # the app's own route table is the source of truth the schema
    # derives from — the floor pins the load-bearing surface
    operations = {
        (method, route.path)
        for route in _APP.routes
        for method in (getattr(route, "methods", None) or ())
    }
    floor = {
        ("GET", "/api/status"),
        ("POST", "/api/estop"),
        ("GET", "/api/accounts"),
        ("POST", "/api/accounts"),
        ("DELETE", "/api/accounts/{name}"),
        ("GET", "/api/workspaces"),
        ("POST", "/api/workspaces"),
        ("GET", "/api/plugins"),
        ("GET", "/api/tasks"),
        ("POST", "/api/tasks/{task_id}/cancel"),
        ("GET", "/api/logs"),
        ("GET", "/api/audit"),
    }
    missing = floor - operations
    assert not missing, f"schemathesis does not see routes: {sorted(missing)}"
