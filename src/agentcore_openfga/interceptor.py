"""AWS Lambda handler for AgentCore Gateway REQUEST and RESPONSE interceptors.

Event / output contract (interceptor version "1.0"), from
https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors-types.html :

* Input: ``{"interceptorInputVersion": "1.0", "mcp": {"gatewayRequest": {"headers":
  {...}, "body": <JSON-RPC>}, "gatewayResponse": {...}}}``. ``gatewayResponse``
  is only present for RESPONSE interceptors; ``headers`` only when
  ``passRequestHeaders`` is true.
* Output: ``{"interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayRequest":
  {"body": ...}}}`` to continue, or ``"transformedGatewayResponse": {"statusCode",
  "body"}`` which the gateway returns immediately (used here to deny).

ASSUMPTIONS (not specified by the AWS docs, see README "Contract notes"):

* The shape of a deny. The docs only say that a ``transformedGatewayResponse``
  returned by a REQUEST interceptor is sent back immediately. We return HTTP
  200 with a JSON-RPC ``error`` object (code -32003) by default, or an MCP tool
  result with ``isError: true`` (``FGA_DENY_STYLE=tool_error``).
* The semantic search tool response (``x_amz_bedrock_agentcore_search``)
  carries tools in ``result.structuredContent.tools``, as described in the AWS
  ML blog post on interceptors.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .core import RuleSet, ToolAuthorizer
from .identity import CallerIdentity, identity_from_gateway_request

logger = logging.getLogger(__name__)
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

OUTPUT_VERSION = "1.0"
DEFAULT_SEARCH_TOOL = "x_amz_bedrock_agentcore_search"

#: MCP methods forwarded without an OpenFGA check: handshake, liveness and
#: ``tools/list`` (filtered in the RESPONSE interceptor). ``notifications/*`` is
#: forwarded too. Everything else except ``tools/call`` is denied, because e.g.
#: ``resources/read`` or ``prompts/get`` return data this project does not authorize.
PASSTHROUGH_METHODS = frozenset({"initialize", "ping", "server/discover", "tools/list"})


@dataclass(frozen=True)
class InterceptorSettings:
    identity_source: str = "jwt"  # "jwt" (CUSTOM_JWT gateway) or "iam" (AWS_IAM gateway)
    deny_style: str = "jsonrpc_error"  # or "tool_error"
    deny_status_code: int = 200
    deny_error_code: int = -32003
    search_tool_name: str = DEFAULT_SEARCH_TOOL
    http_target_mode: str = "deny"  # or "passthrough"
    extra_passthrough_methods: frozenset[str] = frozenset()  # forwarded WITHOUT any check

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> InterceptorSettings:
        env = os.environ if env is None else env
        settings = cls(
            identity_source=env.get("FGA_IDENTITY_SOURCE", "jwt"),
            deny_style=env.get("FGA_DENY_STYLE", "jsonrpc_error"),
            deny_status_code=int(env.get("FGA_DENY_STATUS_CODE", "200")),
            deny_error_code=int(env.get("FGA_DENY_ERROR_CODE", "-32003")),
            search_tool_name=env.get("FGA_SEARCH_TOOL_NAME", DEFAULT_SEARCH_TOOL),
            http_target_mode=env.get("FGA_HTTP_TARGET_MODE", "deny"),
            extra_passthrough_methods=frozenset(
                m.strip() for m in env.get("FGA_PASSTHROUGH_METHODS", "").split(",") if m.strip()
            ),
        )
        if "tools/call" in settings.extra_passthrough_methods:
            raise ValueError("FGA_PASSTHROUGH_METHODS must not contain 'tools/call'")
        if settings.identity_source not in ("jwt", "iam"):
            raise ValueError("FGA_IDENTITY_SOURCE must be 'jwt' or 'iam'")
        if settings.deny_style not in ("jsonrpc_error", "tool_error"):
            raise ValueError("FGA_DENY_STYLE must be 'jsonrpc_error' or 'tool_error'")
        if settings.http_target_mode not in ("deny", "passthrough"):
            raise ValueError("FGA_HTTP_TARGET_MODE must be 'deny' or 'passthrough'")
        return settings


def rules_from_env(env: Mapping[str, str] | None = None) -> RuleSet:
    """``FGA_RULES`` (inline JSON) or ``FGA_RULES_FILE`` (path); default rule set otherwise."""
    env = os.environ if env is None else env
    if env.get("FGA_RULES"):
        return RuleSet.from_dict(json.loads(env["FGA_RULES"]))
    if env.get("FGA_RULES_FILE"):
        with open(env["FGA_RULES_FILE"], encoding="utf-8") as fh:
            return RuleSet.from_dict(json.load(fh))
    return RuleSet()


# -- output builders ---------------------------------------------------------


def _pass_request(body: Any) -> dict[str, Any]:
    return {"interceptorOutputVersion": OUTPUT_VERSION, "mcp": {"transformedGatewayRequest": {"body": body}}}


def _respond(status_code: int, body: Any) -> dict[str, Any]:
    return {
        "interceptorOutputVersion": OUTPUT_VERSION,
        "mcp": {"transformedGatewayResponse": {"statusCode": status_code, "body": body}},
    }


class Interceptor:
    """Stateless request/response interceptor around a :class:`ToolAuthorizer`."""

    def __init__(self, authorizer: ToolAuthorizer, settings: InterceptorSettings | None = None) -> None:
        self.authorizer = authorizer
        self.settings = settings or InterceptorSettings()

    # -- entry point ---------------------------------------------------------
    def __call__(self, event: Any, context: Any = None) -> dict[str, Any]:
        if not isinstance(event, Mapping):
            return self._deny(None, "malformed interceptor event")
        mcp = event.get("mcp")
        if not isinstance(mcp, Mapping):
            if isinstance(event.get("http"), Mapping):
                return self._handle_http(event["http"])
            return self._deny(None, "malformed interceptor event")
        if mcp.get("gatewayResponse") is not None:
            return self.handle_response(mcp)
        return self.handle_request(mcp)

    # -- REQUEST -------------------------------------------------------------
    def handle_request(self, mcp: Mapping[str, Any]) -> dict[str, Any]:
        gateway_request = mcp.get("gatewayRequest")
        body = gateway_request.get("body") if isinstance(gateway_request, Mapping) else None
        if not isinstance(body, Mapping):
            return self._deny(None, "malformed MCP request body")
        request_id = body.get("id")
        method = body.get("method")
        if method != "tools/call":
            if self._is_passthrough(method):
                return _pass_request(body)
            return self._deny(request_id, f"method {method!r} is not authorized by this interceptor")

        params = body.get("params")
        if not isinstance(params, Mapping) or not isinstance(params.get("name"), str):
            return self._deny(request_id, "malformed tools/call params")
        tool_name = params["name"]
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}

        identity = self._identity(gateway_request)
        if identity.is_empty:
            logger.info("deny tool=%r reason=missing identity", tool_name)
            return self._deny(request_id, "missing caller identity", tool_name)

        decision = self.authorizer.authorize_tool_call(
            tool_name,
            arguments,
            claims=identity.claims,
            iam_principal_arn=identity.iam_principal_arn,
        )
        logger.info(
            "%s tool=%r reason=%r", "allow" if decision.allowed else "deny", tool_name, decision.reason
        )
        if decision.allowed:
            return _pass_request(body)
        return self._deny(request_id, decision.reason, tool_name)

    # -- RESPONSE ------------------------------------------------------------
    def handle_response(self, mcp: Mapping[str, Any]) -> dict[str, Any]:
        gateway_response = mcp["gatewayResponse"]
        if not isinstance(gateway_response, Mapping):
            return self._deny(None, "malformed gateway response")
        status = gateway_response.get("statusCode", 200)
        body = gateway_response.get("body")
        gateway_request = mcp.get("gatewayRequest")
        req_body = gateway_request.get("body") if isinstance(gateway_request, Mapping) else None
        method = req_body.get("method") if isinstance(req_body, Mapping) else None

        params = req_body.get("params") if isinstance(req_body, Mapping) else None
        is_search = (
            method == "tools/call"
            and isinstance(params, Mapping)
            and params.get("name") == self.settings.search_tool_name
        )

        result = body.get("result") if isinstance(body, Mapping) else None
        if not isinstance(result, Mapping):
            if isinstance(body, Mapping) and "result" not in body:
                return _respond(status, body)  # JSON-RPC error or notification: unchanged
            # A shape we cannot filter: never forward a tool listing unfiltered.
            request_id = req_body.get("id") if isinstance(req_body, Mapping) else None
            if method == "tools/list":
                logger.warning("unreadable tools/list response, returning an empty list")
                return _respond(status, {"jsonrpc": "2.0", "id": request_id, "result": {"tools": []}})
            if is_search:
                return self._deny(request_id, "unreadable search response", self.settings.search_tool_name)
            return _respond(status, body)

        if method != "tools/call" and isinstance(result.get("tools"), list):
            identity = self._identity(gateway_request)
            tools = self._filter(result["tools"], identity)
            return _respond(status, {**body, "result": {**result, "tools": tools}})

        if is_search:
            identity = self._identity(gateway_request)
            return _respond(status, {**body, "result": self._filter_search_result(result, identity)})

        return _respond(status, body)

    # -- helpers -------------------------------------------------------------
    def _is_passthrough(self, method: Any) -> bool:
        return isinstance(method, str) and (
            method in PASSTHROUGH_METHODS
            or method in self.settings.extra_passthrough_methods
            or method.startswith("notifications/")
        )

    def _identity(self, gateway_request: Any) -> CallerIdentity:
        return identity_from_gateway_request(gateway_request, self.settings.identity_source)

    def _filter(self, tools: list[Any], identity: CallerIdentity) -> list[Any]:
        if identity.is_empty:
            return []
        dict_tools = [t for t in tools if isinstance(t, Mapping)]
        return list(
            self.authorizer.filter_tools(
                dict_tools, claims=identity.claims, iam_principal_arn=identity.iam_principal_arn
            )
        )

    def _filter_search_result(self, result: Mapping[str, Any], identity: CallerIdentity) -> dict[str, Any]:
        out = dict(result)
        structured = result.get("structuredContent")
        if isinstance(structured, Mapping) and isinstance(structured.get("tools"), list):
            out["structuredContent"] = {**structured, "tools": self._filter(structured["tools"], identity)}
        content = result.get("content")
        if isinstance(content, list):
            new_content = []
            for item in content:
                new_content.append(self._filter_text_item(item, identity))
            out["content"] = new_content
        return out

    def _filter_text_item(self, item: Any, identity: CallerIdentity) -> Any:
        # The text content of the search tool may repeat the tool list as JSON.
        # Filter it too; if it is not parseable JSON with a "tools" list, keep it.
        if not (
            isinstance(item, Mapping) and item.get("type") == "text" and isinstance(item.get("text"), str)
        ):
            return item
        try:
            parsed = json.loads(item["text"])
        except ValueError:
            return item
        if isinstance(parsed, Mapping) and isinstance(parsed.get("tools"), list):
            parsed = {**parsed, "tools": self._filter(parsed["tools"], identity)}
            return {**item, "text": json.dumps(parsed)}
        return item

    def _deny(self, request_id: Any, reason: str, tool_name: str | None = None) -> dict[str, Any]:
        # The caller (and the LLM) sees a generic message; the detailed reason is logged.
        message = (
            f"Not authorized to call tool '{tool_name}'."
            if tool_name
            else "Request rejected by authorization interceptor."
        )
        if tool_name is None:
            logger.warning("deny reason=%s", reason)
        if self.settings.deny_style == "tool_error" and tool_name is not None:
            body: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"content": [{"type": "text", "text": message}], "isError": True},
            }
        else:
            body = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": self.settings.deny_error_code, "message": message},
            }
        return _respond(self.settings.deny_status_code, body)

    def _handle_http(self, http: Mapping[str, Any]) -> dict[str, Any]:
        # HTTP-shaped targets (Runtime, passthrough, inference) carry base64 bodies
        # and no MCP tool calls; this project does not authorize them.
        if self.settings.http_target_mode == "passthrough" or http.get("gatewayResponse") is not None:
            return {"interceptorOutputVersion": OUTPUT_VERSION, "http": {}}
        payload = json.dumps({"error": "HTTP targets are not allowed by this interceptor"}).encode()
        return {
            "interceptorOutputVersion": OUTPUT_VERSION,
            "http": {
                "transformedGatewayResponse": {
                    "statusCode": 403,
                    "contentType": "application/json",
                    "body": base64.b64encode(payload).decode("ascii"),
                }
            },
        }


# -- Lambda entry point --------------------------------------------------------


def build_interceptor_from_env(env: Mapping[str, str] | None = None) -> Interceptor:
    from .fga import client_from_env  # imports openfga-sdk

    return Interceptor(
        ToolAuthorizer(client_from_env(env), rules_from_env(env)), InterceptorSettings.from_env(env)
    )


def make_handler(
    factory: Callable[[], Interceptor] = build_interceptor_from_env,
) -> Callable[[Any, Any], dict]:
    """Return a Lambda handler that builds the interceptor once per container."""

    state: dict[str, Interceptor] = {}

    def handler(event: Any, context: Any) -> dict[str, Any]:
        try:
            if "interceptor" not in state:
                state["interceptor"] = factory()
            interceptor = state["interceptor"]
        except Exception as exc:  # noqa: BLE001 - misconfiguration: fail closed
            logger.error("interceptor initialisation failed: %s", type(exc).__name__)
            return Interceptor(_DenyAll(), InterceptorSettings())(event, context)
        return interceptor(event, context)

    return handler


class _DenyAll(ToolAuthorizer):
    """Used when configuration is broken: every tools/call and tools/list is denied."""

    def __init__(self) -> None:
        super().__init__(client=_FailingClient(), rules=RuleSet())


class _FailingClient:
    def check_many(self, checks):  # noqa: ANN001
        raise RuntimeError("authorizer not configured")


lambda_handler = make_handler()
