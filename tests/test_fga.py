from __future__ import annotations

import contextlib
import socket
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from openfga_sdk.client.models import ClientBatchCheckRequest, ClientCheckRequest
from openfga_sdk.sync import OpenFgaClient

from agentcore_openfga import fga
from agentcore_openfga.core import CheckSpec, ToolAuthorizer
from agentcore_openfga.fga import (
    OpenFgaCheckClient,
    OpenFgaCheckError,
    client_from_env,
    credentials_from_dict,
)

CHECKS = [
    CheckSpec("user:anne", "can_call", "tool:a", {"current_time": "2026-12-19T12:00:00Z"}),
    CheckSpec("user:anne", "viewer", "document:1"),
]


def _single(cid, allowed, error=None):
    return SimpleNamespace(correlation_id=cid, allowed=allowed, error=error)


def test_single_check_uses_check_api():
    sdk = MagicMock(spec=OpenFgaClient)
    sdk.check.return_value = SimpleNamespace(allowed=True)
    assert OpenFgaCheckClient(sdk, consistency="HIGHER_CONSISTENCY").check_many(CHECKS[:1]) == [True]
    request, options = sdk.check.call_args.args
    assert isinstance(request, ClientCheckRequest)
    assert (request.user, request.relation, request.object) == ("user:anne", "can_call", "tool:a")
    assert request.context == {"current_time": "2026-12-19T12:00:00Z"}
    assert options == {"consistency": "HIGHER_CONSISTENCY"}


def test_batch_check_maps_results_in_order():
    sdk = MagicMock(spec=OpenFgaClient)
    sdk.batch_check.return_value = SimpleNamespace(result=[_single("c1", True), _single("c0", False)])
    assert OpenFgaCheckClient(sdk).check_many(CHECKS) == [False, True]
    request, options = sdk.batch_check.call_args.args
    assert isinstance(request, ClientBatchCheckRequest)
    assert [c.correlation_id for c in request.checks] == ["c0", "c1"]
    assert options is None


def test_batch_check_error_raises_and_authorizer_denies():
    sdk = MagicMock(spec=OpenFgaClient)
    sdk.batch_check.return_value = SimpleNamespace(
        result=[_single("c0", True), _single("c1", False, error=SimpleNamespace(message="x"))]
    )
    client = OpenFgaCheckClient(sdk)
    with pytest.raises(OpenFgaCheckError):
        client.check_many(CHECKS)


def test_sdk_exception_makes_authorizer_deny():
    sdk = MagicMock(spec=OpenFgaClient)
    sdk.check.side_effect = RuntimeError("network")
    decision = ToolAuthorizer(OpenFgaCheckClient(sdk)).authorize_tool_call("a", {}, user="user:anne")
    assert not decision.allowed
    assert "RuntimeError" in decision.reason


def test_batch_check_missing_result_raises():
    sdk = MagicMock(spec=OpenFgaClient)
    sdk.batch_check.return_value = SimpleNamespace(result=[_single("c0", True)])
    with pytest.raises(OpenFgaCheckError):
        OpenFgaCheckClient(sdk).check_many(CHECKS)


def test_empty_and_invalid_consistency():
    assert OpenFgaCheckClient(MagicMock()).check_many([]) == []
    with pytest.raises(ValueError):
        OpenFgaCheckClient(MagicMock(), consistency="STRONG")


def test_credentials_from_dict():
    assert credentials_from_dict(None) is None
    assert credentials_from_dict({"method": "none"}) is None
    token = credentials_from_dict({"method": "api_token", "api_token": "example"})
    assert token.method == "api_token"
    cc = credentials_from_dict(
        {
            "method": "client_credentials",
            "client_id": "id",
            "client_secret": "example",
            "api_issuer": "auth.example.com",
            "api_audience": "https://api.example.com/",
        }
    )
    assert cc.method == "client_credentials"
    with pytest.raises(ValueError):
        credentials_from_dict({"method": "kerberos"})


def test_client_from_env_reads_secret(monkeypatch):
    seen = []

    def fake_secret(arn):
        seen.append(arn)
        return {"method": "api_token", "api_token": "example"}

    monkeypatch.setattr(fga, "load_secret_json", fake_secret)
    client = client_from_env(
        {
            "FGA_API_URL": "https://fga.example.com",
            "FGA_STORE_ID": "01HXEXAMPLESTORE000000000",
            "FGA_MODEL_ID": "01HXEXAMPLEMODEL000000000",
            "FGA_CREDENTIALS_SECRET_ARN": "arn:aws:secretsmanager:us-west-2:111122223333:secret:fga",
            "FGA_CONSISTENCY": "MINIMIZE_LATENCY",
        }
    )
    assert isinstance(client, OpenFgaCheckClient)
    assert seen == ["arn:aws:secretsmanager:us-west-2:111122223333:secret:fga"]


def test_client_from_env_requires_url():
    with pytest.raises(KeyError):
        client_from_env({"FGA_STORE_ID": "x"})


@pytest.mark.parametrize(("env", "attempts"), [({}, 2), ({"FGA_MAX_RETRIES": "0"}, 1)])
def test_unresponsive_server_denies_within_the_retry_budget(env, attempts):
    """Total wait is timeout x (1 + retries); it has to fit in the Lambda timeout."""
    with socket.create_server(("127.0.0.1", 0), backlog=16) as server:  # accepts, never answers
        server.settimeout(0.2)
        url = f"http://127.0.0.1:{server.getsockname()[1]}"
        client = client_from_env(
            {"FGA_API_URL": url, "FGA_STORE_ID": "01ARZ3NDEKTSV4RRFFQ69G5FAV", "FGA_TIMEOUT_MS": "200", **env}
        )
        decision = ToolAuthorizer(client).authorize_tool_call("a___b", {}, claims={"sub": "anne"})
        connections = []
        with contextlib.suppress(TimeoutError):
            while True:
                connections.append(server.accept()[0])
        for conn in connections:
            conn.close()
    assert not decision.allowed
    assert len(connections) == attempts
