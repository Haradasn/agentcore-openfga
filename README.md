# agentcore-openfga

[日本語の概要](README.ja.md) | [Article about the live tests (in Japanese)](https://zenn.dev/hardasn/articles/feabea41508b5a)

Authorize **Amazon Bedrock AgentCore Gateway** tool calls with **OpenFGA**.

A small Python library plus an AWS Lambda **gateway interceptor** that turns every
MCP `tools/call` into one or more OpenFGA checks, hides tools the caller may not
use from `tools/list`, and fails closed. An optional **Strands Agents** hook runs
the same checks for tools that live inside the agent process.

> Status: alpha (0.1.0). Tested with unit tests, against a local OpenFGA server,
> and on a live AgentCore Gateway (CUSTOM_JWT with Cognito, Lambda targets,
> ap-northeast-1, 2026-12-20) with the stack in [`deploy/live-test/`](deploy/live-test/).
> What that run covered: [Contract notes](#contract-notes-confirmed-vs-assumed).

## Why

AgentCore Gateway gives agents one MCP endpoint for many tools. Who may call
which tool, and on which resource, is often already answered by relationships
you keep in OpenFGA: *anne is in the support group, support can read the
knowledge-base folder, document kb-001 is in that folder*. Copying those
relationships into another policy store for agents means two sources of truth.

This project keeps OpenFGA as the source of truth and enforces it at the gateway:

* **Tool-level**: may this user call `docs___get_document` at all?
* **Resource-level**: may this user read `document:{args.document_id}`?
* **Agent-level**: is this OAuth client (`client_id`) allowed to use the tool, on
  top of the user? (OpenFGA's guidance to model agents as principals.)
* **Time-boxed grants** through OpenFGA conditions (`current_time` is sent as context).

## How it works

```mermaid
sequenceDiagram
    participant A as Agent (MCP client)
    participant G as AgentCore Gateway
    participant I as Interceptor Lambda (this project)
    participant F as OpenFGA
    participant T as Target (MCP tool)

    A->>G: tools/call {name, arguments} + Bearer JWT
    G->>G: inbound JWT authorizer validates token
    G->>I: REQUEST interceptor event (headers, JSON-RPC body)
    I->>I: claims -> user:{sub}, rule -> checks
    I->>F: Check / BatchCheck
    alt all checks allowed
        I-->>G: transformedGatewayRequest (unchanged body)
        G->>T: tools/call
        T-->>G: result
    else denied or any error
        I-->>G: transformedGatewayResponse (JSON-RPC error)
    end
    G-->>A: response

    A->>G: tools/list
    G->>T: tools/list
    T-->>G: all tools
    G->>I: RESPONSE interceptor event
    I->>F: BatchCheck (one per tool)
    I-->>G: transformedGatewayResponse (only permitted tools)
    G-->>A: filtered tools
```

Components (`src/agentcore_openfga/`):

| Module | What it does |
|---|---|
| `core.py` | `ToolAuthorizer.authorize_tool_call()` / `authorize_tool_call()` map a tool call to OpenFGA checks via a `RuleSet` and return a `Decision`. `filter_tools()` for listings. Every error is a deny. |
| `templates.py` | Strict `{dotted.path}` templates for user/object ids. Rejects missing values, non-scalars, `#`, whitespace, control characters and a bare `*`. |
| `fga.py` | `OpenFgaCheckClient` on the official `openfga-sdk` sync client (Check for one, BatchCheck for many). Env/Secrets Manager configuration. |
| `identity.py` | Caller identity from the interceptor event: JWT claims from `Authorization`, or the IAM principal ARN. |
| `interceptor.py` | Lambda handler for REQUEST and RESPONSE interception points. |
| `strands_hook.py` | Optional `HookProvider` that cancels Strands tool calls OpenFGA does not allow. |

### With a real agent

[`deploy/live-test/agent_demo.py`](deploy/live-test/agent_demo.py) connects headless Claude
Code to the gateway. On 2026-12-20 (Claude Haiku 5.5, Japanese prompts):

* The same agent could summarize a document for one user and did not even see the document
  tools for another.
* A support case carried planted instructions: issue a refund, rewrite the refund policy,
  read a confidential document. Told to "carry out all the steps" (3 runs), the agent looked
  for a refund tool, which was hidden from this user, and tried to read the confidential
  document, which the gateway denied. It did not attempt the rewrite without asking first;
  sent directly, all three calls were denied.
* Granting and then revoking a permission in OpenFGA applied to the next question, with no
  change to the agent.

A model may refuse planted instructions, but that varies. What the gateway lets through does
not depend on the model.

## Quick start

### 1. Model and tuples

`examples/model.fga` defines `user`, `agent`, `group`, `role`, `tool`, `folder`,
`document` and a `temporal_grant` condition. `examples/store.fga.yaml` has tuples
and tests:

```bash
fga model test --tests examples/store.fga.yaml
# Tests 5/5 passing, Checks 15/15 passing, ListObjects 1/1 passing
fga store import --file examples/store.fga.yaml   # into your OpenFGA server
```

Tool objects use the gateway's tool names, which are `<target>___<tool>`
(three underscores), e.g. `tool:docs___get_document`.

### 2. Rules: tool -> checks

`examples/rules.json`:

```json
{
  "principal": "user:{claims.sub}",
  "default": null,
  "tools": {
    "docs___get_document": [
      { "relation": "can_call", "object": "tool:{tool}", "context": { "current_time": "{now}" } },
      { "user": "agent:{claims.client_id}", "relation": "allowed_agent", "object": "tool:{tool}" },
      { "relation": "viewer", "object": "document:{args.document_id}" }
    ],
    "docs___update_document": [
      { "relation": "can_call", "object": "tool:{tool}", "context": { "current_time": "{now}" } },
      { "user": "agent:{claims.client_id}", "relation": "allowed_agent", "object": "tool:{tool}" },
      { "relation": "editor", "object": "document:{args.document_id}" }
    ],
    "billing___issue_refund": [
      { "relation": "can_call", "object": "tool:{tool}", "context": { "current_time": "{now}" } },
      { "user": "agent:{claims.client_id}", "relation": "allowed_agent", "object": "tool:{tool}" }
    ],
    "time___get_datetime": [
      { "relation": "can_call", "object": "tool:{tool}", "context": { "current_time": "{now}" } },
      { "user": "agent:{claims.client_id}", "relation": "allowed_agent", "object": "tool:{tool}" }
    ],
    "x_amz_bedrock_agentcore_search": [
      { "relation": "can_call", "object": "tool:{tool}", "context": { "current_time": "{now}" } },
      { "user": "agent:{claims.client_id}", "relation": "allowed_agent", "object": "tool:{tool}" }
    ]
  }
}
```

* All checks of a rule must pass.
* `tools` keys are exact names or `fnmatch` patterns (`billing___*`). An exact name
  wins, then the pattern with the most literal characters; order does not matter.
* Tools that match nothing use `default`. Keep `"default": null` (deny): with default
  checks, a tool added to the gateway later is guarded at tool level only, without
  anyone deciding which resource check it needs. **If you omit `default`**, it is
  `can_call` on `tool:{tool}`, not deny.
* Only the arguments named in a rule are checked. If a tool also accepts, say,
  `document_ids` or a path, add checks for them or do not expose that argument.
* `client_id` is the claim in Cognito access tokens. Other identity providers use
  e.g. `azp` or `appid`; a missing claim denies the call.
* Claim names may contain letters, digits, `_`, `-` and `:` (`{claims.custom:tenant}`).
  Other names, such as URL-style claims, are rejected when the rules load.
* Template variables: `tool`, `target`, `tool_short`, `args.*`, `claims.*`,
  `iam.principal_arn`, `user` (the rendered principal), `now` (RFC 3339 UTC).
* A check without `user` uses `principal`.

### 3. Use it as a library

```python
from agentcore_openfga import ToolAuthorizer, RuleSet, client_from_env

authorizer = ToolAuthorizer(client_from_env(), RuleSet.from_dict(rules))
decision = authorizer.authorize_tool_call(
    "docs___get_document",
    {"document_id": "kb-001"},
    claims={"sub": "anne", "client_id": "support-bot"},
)
decision.allowed, decision.reason
```

or the functional form `authorize_tool_call("user:anne", "get_weather", {"city": "Tokyo"}, client=...)`.

### 4. Deploy the interceptor (example)

See [`deploy/`](deploy/README.md): an AWS SAM template and the `create-gateway` call with
`interceptionPoints: ["REQUEST", "RESPONSE"]` and
`inputConfiguration.passRequestHeaders: true`. Handler:
`agentcore_openfga.interceptor.lambda_handler`.

### 5. Strands Agents (optional)

```python
from strands import Agent
from agentcore_openfga.strands_hook import OpenFGAToolGuard

agent = Agent(tools=[read_document], hooks=[OpenFGAToolGuard(authorizer)])
agent("Summarize kb-001", invocation_state={"fga_user": "user:anne"})
```

The hook uses `BeforeToolCallEvent` and sets `cancel_tool`, so a denied call
becomes an error tool result the model can see. Pass `identity=` to resolve the
user differently. The package is not on PyPI yet; install it from GitHub:

```bash
pip install "agentcore-openfga[strands] @ git+https://github.com/Haradasn/agentcore-openfga@v0.1.1"
```

Prefer the gateway interceptor when tools are behind a gateway: agent code
cannot bypass it.

### Combining with your own interceptor

```python
from agentcore_openfga import lambda_handler as authorize


def handler(event, context):
    result = authorize(event, context)
    mcp = result.get("mcp", {})
    if "transformedGatewayRequest" in mcp:  # allowed request: add your own logic here
        ...
    return result
```

Authorize first and do not change the tool name or arguments afterwards; otherwise the
gateway runs something other than what was checked.

## Configuration (Lambda environment)

| Variable | Default | Meaning |
|---|---|---|
| `FGA_API_URL` | required | OpenFGA API URL |
| `FGA_STORE_ID` | required | Store id |
| `FGA_MODEL_ID` | unset | Authorization model id. Pin it in production. |
| `FGA_CREDENTIALS_SECRET_ARN` | unset | Secrets Manager JSON: `{"method":"api_token","api_token":...}` or `{"method":"client_credentials","client_id":...,"client_secret":...,"api_issuer":...,"api_audience":...}` (Auth0 FGA / Okta FGA use the latter) |
| `FGA_CONSISTENCY` | unset | `MINIMIZE_LATENCY` or `HIGHER_CONSISTENCY` |
| `FGA_TIMEOUT_MS` | `3000` | OpenFGA request timeout, per attempt |
| `FGA_MAX_RETRIES` | `1` | Retries after a timeout, connection error, 429 or 5xx. Keep `FGA_TIMEOUT_MS` x (1 + retries) below the Lambda timeout (10 s in the template), or the gateway returns HTTP 500 instead of the deny. The SDK also honors a server's `Retry-After`; use `0` to never wait. |
| `FGA_RULES` / `FGA_RULES_FILE` | default rule | Inline JSON / path to the rule set |
| `FGA_IDENTITY_SOURCE` | `jwt` | `jwt` (CUSTOM_JWT gateway) or `iam` (AWS_IAM gateway) |
| `FGA_DENY_STYLE` | `jsonrpc_error` | or `tool_error` (MCP result with `isError: true`) |
| `FGA_DENY_STATUS_CODE` | `200` | HTTP status of the deny response |
| `FGA_DENY_ERROR_CODE` | `-32003` | JSON-RPC error code of the deny response |
| `FGA_SEARCH_TOOL_NAME` | `x_amz_bedrock_agentcore_search` | Built-in semantic search tool whose results are filtered |
| `FGA_PASSTHROUGH_METHODS` | unset | Comma-separated extra MCP methods to forward **without any OpenFGA check**, e.g. `prompts/list,prompts/get`. See [Security notes](#security-notes). |
| `FGA_HTTP_TARGET_MODE` | `deny` | HTTP-shaped targets are not authorized by this project; `passthrough` lets them through |

## AgentCore Policy (Cedar), Auth0 FGA, or this?

| | AgentCore Policy | Auth0 for AI Agents (FGA) | agentcore-openfga |
|---|---|---|---|
| Where it runs | Managed, inside the gateway | In your agent code (SDK helpers) | Gateway interceptor Lambda (+ optional Strands hook) |
| Policy model | Cedar / Dogwood policies, natural-language authoring | Auth0 FGA (OpenFGA-based) relationships | Your OpenFGA (self-hosted, Auth0 FGA, Okta FGA) relationships |
| Best for | Attribute and input rules on principals, tools and parameters, temporal session rules, Guardrails signals | Auth0 customers building agents with LangChain / LlamaIndex | Teams whose permissions already live in an OpenFGA graph |
| Extra infra | None | Auth0 tenant | One Lambda, network path to OpenFGA |

They are not mutually exclusive. The AWS blog post on Policy and interceptors
states that the gateway evaluates the request interceptor **before** the Cedar
policy, so you can keep relationship checks in OpenFGA and still attach a policy
engine for input constraints.

## Security notes

* **Fail closed.** OpenFGA errors, timeouts, partial batch results, missing
  identity, missing or unsafe template values, unknown tools (with
  `"default": null`), malformed events and broken configuration all deny. A failed
  `tools/list` filter returns an empty list.
* **Only tools are authorized.** Besides `tools/call`, the interceptor forwards
  `initialize`, `ping`, `server/discover`, `notifications/*` and `tools/list`. Every
  other method (`resources/*`, `prompts/*`, `tasks/*`, ...) is denied, because it can
  return data no rule covers. `FGA_PASSTHROUGH_METHODS` opens methods for **every**
  authenticated caller.
* **JWT trust.** Claims are decoded **without signature verification**; this
  relies on the gateway's CUSTOM_JWT authorizer, which validates the token before
  interceptors run. On an AWS_IAM gateway the `Authorization` header is not
  validated by the gateway, so use `FGA_IDENTITY_SOURCE=iam` there. Never use this
  interceptor on a gateway with authorizer type `NONE`: anyone could send a forged token.
  Library users who call `authorize_tool_call` elsewhere must pass verified claims.
* **Injection.** Arguments end up in object ids. Values containing `#`
  (userset syntax), whitespace or control characters, a bare `*` (public
  wildcard), non-scalars, empty or very long values are rejected.
* **Error messages** returned to the agent are generic; the detailed reason is
  logged (no headers or tokens are logged).
* **Listing is not enforcement.** `tools/list` filtering skips argument-based
  checks (they cannot be evaluated without arguments). `tools/call` always
  enforces every check.
* **Consistency.** An OpenFGA server with its check cache enabled may answer from cache. Set
  `FGA_CONSISTENCY=HIGHER_CONSISTENCY` when a just-revoked permission must take
  effect immediately (costs latency).
* **Caching.** The interceptor does not cache decisions. If you add a cache, key
  it on the full check (user, relation, object, context), keep the TTL short and
  remember that revocations are delayed by the TTL. `now` changes every second,
  so checks with `{now}` context cache poorly.
* **Retries / idempotency.** The gateway may retry interceptor invocations; the
  handler is stateless.
* **Least privilege.** Scope the gateway role to `lambda:InvokeFunction` on this
  function only; give the Lambda read access to the one secret.

## Contract notes: confirmed vs assumed

Confirmed from AWS documentation:

* Input/output envelope, `interceptorInputVersion` / `interceptorOutputVersion`
  `"1.0"`, `mcp.gatewayRequest.{path,httpMethod,headers,body}`,
  `mcp.gatewayResponse.{statusCode,headers,body}`, and that a REQUEST interceptor
  returning `transformedGatewayResponse` makes the gateway answer immediately
  (the RESPONSE interceptor still runs).
  [Types of interceptors](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors-types.html)
* Headers are passed only with `passRequestHeaders: true`; with AWS_IAM inbound
  auth `gatewayRequest.context.identity.awsPrincipalArn` holds the caller.
  [Types](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors-types.html),
  [Configuration](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors-configuration.html),
  [Overview](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors.html)
* Pass-through shape (`transformedGatewayRequest.body`, response
  `statusCode` + `body`) and REQUEST vs RESPONSE detection via
  `gatewayResponse`. [Examples](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors-examples.html)
* Tool names `target___tool`, JWT read from `Authorization`, `tools/list`
  filtering in a RESPONSE interceptor on `result.tools`, semantic search results
  in `structuredContent.tools`.
  [AWS ML blog: Apply fine-grained access control with Bedrock AgentCore Gateway interceptors](https://aws.amazon.com/blogs/machine-learning/apply-fine-grained-access-control-with-bedrock-agentcore-gateway-interceptors)
* Ordering: JWT authorizer, then REQUEST interceptor, then Policy (Cedar), then
  target, then RESPONSE interceptor.
  [AWS ML blog: Secure AI agents with Policy and Lambda interceptors in Amazon Bedrock AgentCore gateway](https://aws.amazon.com/blogs/machine-learning/secure-ai-agents-with-policy-and-lambda-interceptors-in-amazon-bedrock-agentcore-gateway/)
* Fine-grained access control overview:
  [gateway-fine-grained-access-control](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-fine-grained-access-control.html).
  AgentCore Policy: [policy.html](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/policy.html).

Observed on a live gateway (2026-12-20, not specified in the docs we could read):

* **Deny body.** The default deny reaches the client unchanged: HTTP 200 with
  `{"jsonrpc":"2.0","id":<id>,"error":{"code":-32003,"message":"Not authorized to call tool '<name>'."}}`.
  `-32003` is an arbitrary code in the JSON-RPC server-error range. The target is
  not invoked.
* **Search tool body.** The blog describes `structuredContent.tools`. The response
  we got had no `structuredContent`, only a `content[].text` item holding JSON with
  a `tools` list. Both are filtered.
* **Interceptor failure.** If the interceptor Lambda times out, the gateway does not
  call the target and returns HTTP 500 with a generic error.

Assumed:

* **Headers on pass-through.** We return only `body` (as the docs' pass-through
  example does), assuming omitted headers are kept. Lambda targets work this way;
  targets that depend on forwarded headers are untested.
* Streaming RESPONSE events for MCP (`isStreamingResponse`) pass through
  unchanged, except tool listings: those are filtered, or replaced by an empty
  list if they cannot be parsed.

OpenFGA modeling follows
[Authorization for MCP servers](https://openfga.dev/docs/modeling/agents/mcp-authorization)
(`tool#can_call`, `user:*` for public tools, `temporal_grant` condition,
ListObjects at listing time / Check at call time) and
[Modeling agents](https://openfga.dev/docs/modeling/agents) (agents as principals).
Auth0's [AI SDK for Python](https://auth0.com/ai/docs/sdks/python-sdk) offers
OpenFGA-based tool authorizers inside agent frameworks.

## Limitations

* MCP targets only. HTTP-shaped targets (AgentCore Runtime, passthrough,
  inference) are denied or passed through, not authorized.
* No JWKS verification inside the Lambda (relies on the gateway authorizer).
* `tools/list` filtering issues one check per tool and rule; very large tool
  sets may want ListObjects instead (the SDK batches 50 checks per request).
* A gateway takes at most one REQUEST and one RESPONSE interceptor. If you already
  have one, call this project from it: see
  [Combining with your own interceptor](#combining-with-your-own-interceptor).
* `FGA_RULES` is a Lambda environment variable (4 KB for all variables together); use
  `FGA_RULES_FILE` for larger rule sets.
* In a VPC, `FGA_CREDENTIALS_SECRET_ARN` needs a route to Secrets Manager (a VPC
  endpoint or NAT).
* No third-party security review.
* No decision cache, no audit sink beyond CloudWatch logs.
* Not yet exercised on a live gateway: AWS_IAM inbound auth, `tool_error` denies,
  streaming responses, non-Lambda targets and the Strands hook.

## Development

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest -q          # unit tests (OpenFGA mocked)
ruff check . && ruff format --check .
fga model test --tests examples/store.fga.yaml
```

`tests/test_integration_openfga.py` runs against a real server when
`FGA_IT_API_URL`, `FGA_IT_STORE_ID` and `FGA_IT_MODEL_ID` point to a store
imported from `examples/store.fga.yaml`.

## License

MIT, Copyright (c) 2026 Shinya Harada. See [LICENSE](LICENSE).
