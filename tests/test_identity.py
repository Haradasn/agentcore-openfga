from __future__ import annotations

import pytest

from agentcore_openfga.identity import (
    bearer_token,
    decode_jwt_claims,
    get_header,
    identity_from_gateway_request,
)

from .conftest import load_fixture


def test_jwt_claims_from_fixture():
    request = load_fixture("request_tools_call.json")["mcp"]["gatewayRequest"]
    identity = identity_from_gateway_request(request, "jwt")
    assert identity.claims["sub"] == "anne"
    assert identity.claims["client_id"] == "support-bot"


def test_header_lookup_is_case_insensitive():
    assert get_header({"authorization": "Bearer x"}, "Authorization") == "Bearer x"
    assert get_header(None, "Authorization") is None


@pytest.mark.parametrize("value", ["Basic abc", "Bearer", "Bearer   ", "token"])
def test_non_bearer_values(value):
    assert bearer_token({"Authorization": value}) is None


@pytest.mark.parametrize("token", ["a.b", "a..c", "a.!!!.c", "a.bm90LWpzb24.c", "a.WzFd.c"])
def test_malformed_jwt(token):
    assert decode_jwt_claims(token) is None


def test_no_headers_means_no_identity():
    request = load_fixture("request_tools_call_no_headers.json")["mcp"]["gatewayRequest"]
    assert identity_from_gateway_request(request, "jwt").is_empty


def test_iam_identity():
    request = load_fixture("request_tools_call_iam.json")["mcp"]["gatewayRequest"]
    identity = identity_from_gateway_request(request, "iam")
    assert identity.iam_principal_arn == "arn:aws:iam::111122223333:role/MyCallerRole"
    assert not identity.claims


def test_iam_source_ignores_authorization_header():
    request = load_fixture("request_tools_call.json")["mcp"]["gatewayRequest"]
    assert identity_from_gateway_request(request, "iam").is_empty


def test_unknown_source_rejected():
    with pytest.raises(ValueError):
        identity_from_gateway_request({}, "cookie")
