"""Optional integration test against a real OpenFGA server.

Skipped unless FGA_IT_API_URL, FGA_IT_STORE_ID and FGA_IT_MODEL_ID point to a
store loaded from examples/store.fga.yaml, e.g.:

    openfga run --datastore-engine memory &
    fga store import --file examples/store.fga.yaml   # prints store and model ids
    FGA_IT_API_URL=http://127.0.0.1:8080 FGA_IT_STORE_ID=... FGA_IT_MODEL_ID=... pytest
"""

from __future__ import annotations

import os

import pytest

from agentcore_openfga.core import ToolAuthorizer
from agentcore_openfga.fga import client_from_env
from agentcore_openfga.interceptor import Interceptor

from .conftest import load_fixture

pytestmark = pytest.mark.skipif(
    not all(os.environ.get(k) for k in ("FGA_IT_API_URL", "FGA_IT_STORE_ID", "FGA_IT_MODEL_ID")),
    reason="no OpenFGA server configured",
)


@pytest.fixture
def client():
    return client_from_env(
        {
            "FGA_API_URL": os.environ.get("FGA_IT_API_URL", ""),
            "FGA_STORE_ID": os.environ.get("FGA_IT_STORE_ID", ""),
            "FGA_MODEL_ID": os.environ.get("FGA_IT_MODEL_ID", ""),
        }
    )


def _authorizer(client, example_rules, now="2026-12-19T09:30:00Z"):
    return ToolAuthorizer(client, example_rules, clock=lambda: now)


def test_interceptor_end_to_end(client, example_rules):
    interceptor = Interceptor(_authorizer(client, example_rules))
    allowed = interceptor(load_fixture("request_tools_call.json"), None)
    assert "transformedGatewayRequest" in allowed["mcp"]

    denied_event = load_fixture("request_tools_call.json")
    denied_event["mcp"]["gatewayRequest"]["body"]["params"]["arguments"] = {"document_id": "case-99"}
    assert "transformedGatewayResponse" in interceptor(denied_event, None)["mcp"]

    listed = interceptor(load_fixture("response_tools_list.json"), None)
    names = [t["name"] for t in listed["mcp"]["transformedGatewayResponse"]["body"]["result"]["tools"]]
    assert names == [
        "docs___get_document",
        "docs___update_document",
        "time___get_datetime",
        "x_amz_bedrock_agentcore_search",
    ]


def test_temporal_grant_through_condition_context(client, example_rules):
    carl = {"sub": "carl", "client_id": "support-bot"}
    args = {"document_id": "kb-002"}
    inside = _authorizer(client, example_rules, "2026-12-19T09:30:00Z")
    after = _authorizer(client, example_rules, "2026-12-19T10:30:00Z")
    assert inside.authorize_tool_call("docs___get_document", args, claims=carl).allowed
    assert not after.authorize_tool_call("docs___get_document", args, claims=carl).allowed


def test_unknown_store_fails_closed(example_rules):
    bad = client_from_env(
        {
            "FGA_API_URL": os.environ["FGA_IT_API_URL"],
            "FGA_STORE_ID": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
            "FGA_MODEL_ID": os.environ["FGA_IT_MODEL_ID"],
        }
    )
    decision = ToolAuthorizer(bad, example_rules).authorize_tool_call(
        "time___get_datetime", {}, claims={"sub": "anne", "client_id": "support-bot"}
    )
    assert not decision.allowed
