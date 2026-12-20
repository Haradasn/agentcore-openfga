from __future__ import annotations

import base64
import copy
import json

import pytest

from agentcore_openfga.core import RuleSet, ToolAuthorizer
from agentcore_openfga.interceptor import (
    Interceptor,
    InterceptorSettings,
    make_handler,
    rules_from_env,
)

from .conftest import EXAMPLES, FakeCheckClient, load_fixture


@pytest.fixture
def interceptor(make_authorizer, anne_client):
    return Interceptor(make_authorizer(anne_client))


def _call_event(name="docs___get_document", arguments=None):
    event = load_fixture("request_tools_call.json")
    params = event["mcp"]["gatewayRequest"]["body"]["params"]
    params["name"] = name
    if arguments is not None:
        params["arguments"] = arguments
    return event


def _assert_denied(out, request_id, code=-32003):
    assert out["interceptorOutputVersion"] == "1.0"
    response = out["mcp"]["transformedGatewayResponse"]
    assert response["statusCode"] == 200
    assert response["body"]["jsonrpc"] == "2.0"
    assert response["body"]["id"] == request_id
    assert response["body"]["error"]["code"] == code
    assert "transformedGatewayRequest" not in out["mcp"]


# -- REQUEST interceptor -------------------------------------------------------


def test_tools_call_allowed_passes_request_through(interceptor):
    event = load_fixture("request_tools_call.json")
    out = interceptor(event, None)
    assert out == {
        "interceptorOutputVersion": "1.0",
        "mcp": {"transformedGatewayRequest": {"body": event["mcp"]["gatewayRequest"]["body"]}},
    }


def test_tools_call_denied(interceptor):
    out = interceptor(_call_event(arguments={"document_id": "secret-9"}), None)
    _assert_denied(out, 7)
    message = out["mcp"]["transformedGatewayResponse"]["body"]["error"]["message"]
    assert message == "Not authorized to call tool 'docs___get_document'."
    assert "secret-9" not in message  # internals are logged, not returned


def test_tools_call_denied_as_tool_error(make_authorizer, anne_client):
    interceptor = Interceptor(make_authorizer(anne_client), InterceptorSettings(deny_style="tool_error"))
    out = interceptor(_call_event(name="billing___issue_refund", arguments={"order_id": "o-1"}), None)
    body = out["mcp"]["transformedGatewayResponse"]["body"]
    assert body["result"]["isError"] is True
    assert body["result"]["content"][0]["type"] == "text"
    assert "error" not in body


def test_custom_status_and_code(make_authorizer, anne_client):
    settings = InterceptorSettings(deny_status_code=403, deny_error_code=-32001)
    out = Interceptor(make_authorizer(anne_client), settings)(
        _call_event(name="billing___issue_refund"), None
    )
    assert out["mcp"]["transformedGatewayResponse"]["statusCode"] == 403
    assert out["mcp"]["transformedGatewayResponse"]["body"]["error"]["code"] == -32001


def test_openfga_error_denies_tool_call(make_authorizer):
    interceptor = Interceptor(make_authorizer(FakeCheckClient(error=RuntimeError("down"))))
    _assert_denied(interceptor(load_fixture("request_tools_call.json"), None), 7)


def test_missing_identity_denies(interceptor, anne_client):
    out = interceptor(load_fixture("request_tools_call_no_headers.json"), None)
    _assert_denied(out, 7)
    assert anne_client.calls == []


def test_iam_identity_source(anne_client):
    arn = "arn:aws:iam::111122223333:role/MyCallerRole"
    client = FakeCheckClient({(f"iam_role:{arn}", "can_call", "tool:docs___get_document")})
    authorizer = ToolAuthorizer(client, RuleSet(principal="iam_role:{iam.principal_arn}"))
    interceptor = Interceptor(authorizer, InterceptorSettings(identity_source="iam"))
    out = interceptor(load_fixture("request_tools_call_iam.json"), None)
    assert "transformedGatewayRequest" in out["mcp"]
    # With identity_source=iam, a (possibly forged) Authorization header is ignored.
    _assert_denied(interceptor(load_fixture("request_tools_call.json"), None), 7)


def test_missing_arguments_default_to_empty(interceptor):
    event = _call_event()
    del event["mcp"]["gatewayRequest"]["body"]["params"]["arguments"]
    _assert_denied(interceptor(event, None), 7)  # document_id is required by the rule


def test_tool_without_argument_checks_allowed_with_no_arguments(interceptor):
    event = _call_event(name="time___get_datetime")
    del event["mcp"]["gatewayRequest"]["body"]["params"]["arguments"]
    assert "transformedGatewayRequest" in interceptor(event, None)["mcp"]


@pytest.mark.parametrize("method", ["tools/list", "initialize", "ping", "notifications/initialized"])
def test_other_methods_pass_through(interceptor, anne_client, method):
    event = load_fixture("request_tools_list.json")
    event["mcp"]["gatewayRequest"]["body"]["method"] = method
    out = interceptor(event, None)
    assert out["mcp"]["transformedGatewayRequest"]["body"]["method"] == method
    assert anne_client.calls == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda e: e["mcp"]["gatewayRequest"].__setitem__("body", "not json"),
        lambda e: e["mcp"]["gatewayRequest"].__setitem__("body", [{"method": "tools/call"}]),
        lambda e: e["mcp"].__delitem__("gatewayRequest"),
        lambda e: e["mcp"]["gatewayRequest"]["body"].__delitem__("params"),
        lambda e: e["mcp"]["gatewayRequest"]["body"]["params"].__setitem__("name", 5),
        lambda e: e["mcp"]["gatewayRequest"]["body"]["params"].__setitem__("arguments", "x"),
    ],
)
def test_malformed_tool_call_events_are_denied(interceptor, mutate):
    event = load_fixture("request_tools_call.json")
    mutate(event)
    out = interceptor(event, None)
    assert "transformedGatewayResponse" in out["mcp"]
    assert "error" in out["mcp"]["transformedGatewayResponse"]["body"]


@pytest.mark.parametrize("event", [None, "x", [], {}, {"mcp": "x"}, {"interceptorInputVersion": "1.0"}])
def test_garbage_events_are_denied(interceptor, event):
    out = interceptor(event, None)
    assert out["mcp"]["transformedGatewayResponse"]["body"]["error"]["code"] == -32003


# -- RESPONSE interceptor ------------------------------------------------------


def test_tools_list_response_is_filtered(interceptor, anne_client):
    event = load_fixture("response_tools_list.json")
    out = interceptor(event, None)
    response = out["mcp"]["transformedGatewayResponse"]
    assert response["statusCode"] == 200
    names = [t["name"] for t in response["body"]["result"]["tools"]]
    assert names == [
        "docs___get_document",
        "docs___update_document",
        "time___get_datetime",
        "x_amz_bedrock_agentcore_search",
    ]
    assert response["body"]["id"] == 2
    # the tool definitions themselves are untouched
    assert (
        response["body"]["result"]["tools"][0]
        == event["mcp"]["gatewayResponse"]["body"]["result"]["tools"][0]
    )
    assert len(anne_client.calls) == 1  # one batch check


def test_tools_list_response_fails_closed(make_authorizer):
    interceptor = Interceptor(make_authorizer(FakeCheckClient(error=RuntimeError("down"))))
    out = interceptor(load_fixture("response_tools_list.json"), None)
    assert out["mcp"]["transformedGatewayResponse"]["body"]["result"]["tools"] == []


def test_tools_list_without_identity_is_empty(interceptor):
    event = load_fixture("response_tools_list.json")
    del event["mcp"]["gatewayRequest"]["headers"]
    out = interceptor(event, None)
    assert out["mcp"]["transformedGatewayResponse"]["body"]["result"]["tools"] == []


def test_search_tool_results_are_filtered(interceptor):
    out = interceptor(load_fixture("response_search_tools.json"), None)
    result = out["mcp"]["transformedGatewayResponse"]["body"]["result"]
    assert [t["name"] for t in result["structuredContent"]["tools"]] == ["docs___get_document"]
    assert [t["name"] for t in json.loads(result["content"][0]["text"])["tools"]] == ["docs___get_document"]


def test_search_tool_non_json_text_is_kept(interceptor):
    event = load_fixture("response_search_tools.json")
    event["mcp"]["gatewayResponse"]["body"]["result"]["content"] = [{"type": "text", "text": "hello"}]
    out = interceptor(event, None)
    assert out["mcp"]["transformedGatewayResponse"]["body"]["result"]["content"] == [
        {"type": "text", "text": "hello"}
    ]


def test_other_responses_pass_through(interceptor):
    event = load_fixture("response_tools_list.json")
    event["mcp"]["gatewayRequest"]["body"] = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "time___get_datetime", "arguments": {}},
    }
    body = {"jsonrpc": "2.0", "id": 3, "result": {"content": [{"type": "text", "text": "12:00"}]}}
    event["mcp"]["gatewayResponse"]["body"] = copy.deepcopy(body)
    out = interceptor(event, None)
    assert out["mcp"]["transformedGatewayResponse"] == {"statusCode": 200, "body": body}


def test_error_responses_pass_through(interceptor):
    event = load_fixture("response_tools_list.json")
    body = {"jsonrpc": "2.0", "id": 2, "error": {"code": -32603, "message": "x"}}
    event["mcp"]["gatewayResponse"]["body"] = body
    assert interceptor(event, None)["mcp"]["transformedGatewayResponse"]["body"] == body


def test_malformed_gateway_response_is_rejected(interceptor):
    event = load_fixture("response_tools_list.json")
    event["mcp"]["gatewayResponse"] = "oops"
    assert "error" in interceptor(event, None)["mcp"]["transformedGatewayResponse"]["body"]


# -- HTTP targets, handler, settings -------------------------------------------


def test_http_targets_denied_by_default(interceptor):
    out = interceptor(load_fixture("http_request.json"), None)
    response = out["http"]["transformedGatewayResponse"]
    assert response["statusCode"] == 403
    assert json.loads(base64.b64decode(response["body"]))["error"]


def test_http_targets_passthrough(make_authorizer, anne_client):
    interceptor = Interceptor(
        make_authorizer(anne_client), InterceptorSettings(http_target_mode="passthrough")
    )
    assert interceptor(load_fixture("http_request.json"), None) == {
        "interceptorOutputVersion": "1.0",
        "http": {},
    }


def test_handler_builds_once(make_authorizer, anne_client):
    built = []

    def factory():
        built.append(1)
        return Interceptor(make_authorizer(anne_client))

    handler = make_handler(factory)
    for _ in range(3):
        assert "transformedGatewayRequest" in handler(load_fixture("request_tools_call.json"), None)["mcp"]
    assert built == [1]


def test_handler_fails_closed_when_misconfigured():
    def factory():
        raise KeyError("FGA_API_URL")

    handler = make_handler(factory)
    _assert_denied(handler(load_fixture("request_tools_call.json"), None), 7)
    listed = handler(load_fixture("response_tools_list.json"), None)
    assert listed["mcp"]["transformedGatewayResponse"]["body"]["result"]["tools"] == []


def test_settings_from_env():
    s = InterceptorSettings.from_env({"FGA_DENY_STYLE": "tool_error", "FGA_DENY_STATUS_CODE": "403"})
    assert s.deny_style == "tool_error" and s.deny_status_code == 403
    for bad in ({"FGA_IDENTITY_SOURCE": "x"}, {"FGA_DENY_STYLE": "x"}, {"FGA_HTTP_TARGET_MODE": "x"}):
        with pytest.raises(ValueError):
            InterceptorSettings.from_env(bad)


def test_rules_from_env(tmp_path):
    assert rules_from_env({}).principal == "user:{claims.sub}"
    inline = rules_from_env({"FGA_RULES": json.dumps({"principal": "member:{claims.email}"})})
    assert inline.principal == "member:{claims.email}"
    from_file = rules_from_env({"FGA_RULES_FILE": str(EXAMPLES / "rules.json")})
    assert "docs___get_document" in from_file.tools


# -- methods other than tools/call -----------------------------------------------


@pytest.mark.parametrize(
    "method",
    [
        "resources/read",
        "resources/list",
        "resources/templates/list",
        "prompts/get",
        "prompts/list",
        "tasks/get",
        "tasks/cancel",
        "TOOLS/CALL",
        "tools/call ",
        "something/new",
        "notifications",
        "",
        None,
        5,
    ],
)
def test_unauthorized_methods_are_denied(interceptor, anne_client, method):
    event = load_fixture("request_tools_list.json")
    event["mcp"]["gatewayRequest"]["body"]["method"] = method
    _assert_denied(interceptor(event, None), 2)
    assert anne_client.calls == []


def test_missing_method_is_denied(interceptor):
    event = load_fixture("request_tools_list.json")
    del event["mcp"]["gatewayRequest"]["body"]["method"]
    _assert_denied(interceptor(event, None), 2)


def test_extra_methods_can_be_passed_through(make_authorizer, anne_client):
    settings = InterceptorSettings.from_env({"FGA_PASSTHROUGH_METHODS": "prompts/list, prompts/get"})
    interceptor = Interceptor(make_authorizer(anne_client), settings)
    event = load_fixture("request_tools_list.json")
    event["mcp"]["gatewayRequest"]["body"]["method"] = "prompts/get"
    assert "transformedGatewayRequest" in interceptor(event, None)["mcp"]
    event["mcp"]["gatewayRequest"]["body"]["method"] = "resources/read"
    _assert_denied(interceptor(event, None), 2)


def test_tools_call_cannot_be_configured_as_passthrough():
    with pytest.raises(ValueError):
        InterceptorSettings.from_env({"FGA_PASSTHROUGH_METHODS": "tools/call"})


@pytest.mark.parametrize("body", ["event: message\ndata: {}", [{"result": {"tools": [{"name": "x"}]}}], None])
def test_unreadable_tools_list_response_is_emptied(interceptor, body):
    event = load_fixture("response_tools_list.json")
    event["mcp"]["gatewayResponse"]["body"] = body
    out = interceptor(event, None)["mcp"]["transformedGatewayResponse"]["body"]
    assert out == {"jsonrpc": "2.0", "id": 2, "result": {"tools": []}}


def test_tool_list_is_filtered_even_if_the_request_is_unknown(interceptor):
    event = load_fixture("response_tools_list.json")
    event["mcp"]["gatewayRequest"]["body"] = None
    tools = interceptor(event, None)["mcp"]["transformedGatewayResponse"]["body"]["result"]["tools"]
    assert "billing___issue_refund" not in [t["name"] for t in tools]


def test_tool_name_cannot_forge_log_lines(interceptor, caplog):
    with caplog.at_level("INFO"):
        interceptor(_call_event(name="a\nallow tool=b reason=allowed"), None)
    assert caplog.records
    assert all("\n" not in r.getMessage() for r in caplog.records)
