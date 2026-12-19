# Sample interceptor events

These events follow the MCP interceptor input format (version `1.0`) documented at
<https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors-types.html>.

* `request_*`: REQUEST interceptor input (no `gatewayResponse`).
* `response_*`: RESPONSE interceptor input (`gatewayResponse` present).
* `*_iam.json`: AWS_IAM inbound auth (`gatewayRequest.context.identity.awsPrincipalArn`).
* `*_no_headers.json`: `passRequestHeaders` is false, so there is no `headers` object.
* `http_request.json`: an HTTP-shaped target (base64 body), which this project denies by default.

Assumed, not documented: the body of `response_search_tools.json`. The AWS ML blog
post on interceptors says the built-in semantic search tool returns tools in
`result.structuredContent.tools`; the exact content is our guess.

The bearer tokens are unsigned example JWTs (`sub: anne`, `client_id: support-bot`).
They are not valid credentials. In production the gateway's JWT authorizer
validates the real token before the interceptor runs.
