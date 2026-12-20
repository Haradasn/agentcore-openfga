"""Extract the caller identity from an AgentCore Gateway interceptor event.

Documented sources (https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors-types.html):

* JWT inbound auth: the gateway passes request headers to the interceptor only
  when ``inputConfiguration.passRequestHeaders`` is ``true``; read the
  ``Authorization`` header from ``mcp.gatewayRequest.headers``.
* AWS_IAM inbound auth: ``mcp.gatewayRequest.context.identity.awsPrincipalArn``.

The JWT is decoded **without verifying its signature**. That is only safe
because the gateway's CUSTOM_JWT authorizer validates the token before the
interceptor runs. Never use ``identity_source="jwt"`` on a gateway whose
inbound auth is AWS_IAM, NONE or AUTHENTICATE_ONLY: only CUSTOM_JWT is known to
validate the token against your issuer, and an unvalidated one can be forged.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CallerIdentity:
    claims: Mapping[str, Any] = field(default_factory=dict)
    iam_principal_arn: str | None = None

    @property
    def is_empty(self) -> bool:
        return not self.claims and not self.iam_principal_arn


def get_header(headers: Any, name: str) -> str | None:
    """Case-insensitive header lookup (HTTP header names are case-insensitive)."""
    if not isinstance(headers, Mapping):
        return None
    wanted = name.lower()
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == wanted and isinstance(value, str):
            return value
    return None


def decode_jwt_claims(token: str) -> dict[str, Any] | None:
    """Decode the payload of a compact JWS without verifying it. ``None`` if malformed."""
    parts = token.split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except (ValueError, binascii.Error, UnicodeError):
        return None
    return claims if isinstance(claims, dict) else None


def bearer_token(headers: Any) -> str | None:
    value = get_header(headers, "Authorization")
    if not value:
        return None
    scheme, _, token = value.strip().partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def identity_from_gateway_request(gateway_request: Any, source: str = "jwt") -> CallerIdentity:
    """Return the caller identity found in ``mcp.gatewayRequest``.

    ``source`` is ``"jwt"`` (Authorization header, CUSTOM_JWT gateways) or
    ``"iam"`` (signing principal, AWS_IAM gateways).
    """
    if not isinstance(gateway_request, Mapping):
        return CallerIdentity()
    if source == "iam":
        context = gateway_request.get("context")
        identity = context.get("identity") if isinstance(context, Mapping) else None
        arn = identity.get("awsPrincipalArn") if isinstance(identity, Mapping) else None
        return CallerIdentity(iam_principal_arn=arn if isinstance(arn, str) and arn else None)
    if source != "jwt":
        raise ValueError("identity source must be 'jwt' or 'iam'")
    token = bearer_token(gateway_request.get("headers"))
    claims = decode_jwt_claims(token) if token else None
    return CallerIdentity(claims=claims or {})
