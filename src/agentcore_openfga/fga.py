"""OpenFGA client adapter built on the official ``openfga-sdk`` (sync client)."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from typing import Any

from openfga_sdk import ClientConfiguration
from openfga_sdk.client.models import (
    ClientBatchCheckItem,
    ClientBatchCheckRequest,
    ClientCheckRequest,
)
from openfga_sdk.configuration import RetryParams
from openfga_sdk.credentials import CredentialConfiguration, Credentials
from openfga_sdk.sync import OpenFgaClient

from .core import CheckSpec

VALID_CONSISTENCY = {"MINIMIZE_LATENCY", "HIGHER_CONSISTENCY"}


class OpenFgaCheckError(RuntimeError):
    """A check could not be evaluated (the caller denies)."""


class OpenFgaCheckClient:
    """Implements :class:`agentcore_openfga.core.CheckClient` with ``openfga-sdk``.

    A single check uses the Check API; several checks use the server-side
    BatchCheck API (OpenFGA >= 1.8). Any per-check error raises, so the
    authorizer denies instead of treating an error as "not allowed but fine".
    """

    def __init__(self, client: OpenFgaClient, *, consistency: str | None = None) -> None:
        if consistency is not None and consistency not in VALID_CONSISTENCY:
            raise ValueError(f"consistency must be one of {sorted(VALID_CONSISTENCY)}")
        self._client = client
        self._options: dict[str, Any] = {"consistency": consistency} if consistency else {}

    def check_many(self, checks: Sequence[CheckSpec]) -> list[bool]:
        if not checks:
            return []
        if len(checks) == 1:
            c = checks[0]
            response = self._client.check(
                ClientCheckRequest(
                    user=c.user,
                    relation=c.relation,
                    object=c.object,
                    context=dict(c.context) if c.context else None,
                ),
                self._options or None,
            )
            return [response.allowed is True]

        items = [
            ClientBatchCheckItem(
                user=c.user,
                relation=c.relation,
                object=c.object,
                correlation_id=f"c{i}",
                context=dict(c.context) if c.context else None,
            )
            for i, c in enumerate(checks)
        ]
        response = self._client.batch_check(ClientBatchCheckRequest(checks=items), self._options or None)
        by_id: dict[str, bool] = {}
        for single in response.result:
            if single.error is not None:
                raise OpenFgaCheckError(f"check {single.correlation_id} failed")
            by_id[single.correlation_id] = single.allowed is True
        try:
            return [by_id[f"c{i}"] for i in range(len(checks))]
        except KeyError as exc:
            raise OpenFgaCheckError("missing result in batch check response") from exc


def credentials_from_dict(data: Mapping[str, Any] | None) -> Credentials | None:
    """Build SDK credentials from a dict (e.g. a Secrets Manager JSON secret).

    Supported shapes::

        {"method": "api_token", "api_token": "..."}
        {"method": "client_credentials", "client_id": "...", "client_secret": "...",
         "api_issuer": "...", "api_audience": "..."}
    """
    if not data:
        return None
    method = data.get("method", "none")
    if method == "none":
        return None
    if method == "api_token":
        return Credentials(
            method="api_token",
            configuration=CredentialConfiguration(api_token=data["api_token"]),
        )
    if method == "client_credentials":
        return Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id=data["client_id"],
                client_secret=data["client_secret"],
                api_issuer=data["api_issuer"],
                api_audience=data.get("api_audience"),
                scopes=data.get("scopes"),
            ),
        )
    raise ValueError(f"unsupported credentials method: {method!r}")


def load_secret_json(secret_id: str) -> dict[str, Any]:
    """Read a JSON secret from AWS Secrets Manager (boto3 ships with Lambda)."""
    import boto3  # imported lazily: not needed outside Lambda

    value = boto3.client("secretsmanager").get_secret_value(SecretId=secret_id)["SecretString"]
    data = json.loads(value)
    if not isinstance(data, dict):
        raise ValueError("credentials secret must be a JSON object")
    return data


def client_from_env(env: Mapping[str, str] | None = None) -> OpenFgaCheckClient:
    """Create a check client from environment variables.

    ``FGA_API_URL``, ``FGA_STORE_ID``, ``FGA_MODEL_ID`` (recommended: pin the
    model), optional ``FGA_CREDENTIALS_SECRET_ARN``, ``FGA_CONSISTENCY`` and
    ``FGA_TIMEOUT_MS`` (default 3000, per attempt) and ``FGA_MAX_RETRIES`` (default 1).

    The SDK would retry 3 times: with a server that does not answer that is
    4 x 3 s, longer than the Lambda timeout, so the function would be killed
    before it can return (and log) a deny.
    """
    env = os.environ if env is None else env
    secret_arn = env.get("FGA_CREDENTIALS_SECRET_ARN")
    credentials = credentials_from_dict(load_secret_json(secret_arn)) if secret_arn else None
    configuration = ClientConfiguration(
        api_url=env["FGA_API_URL"],
        store_id=env["FGA_STORE_ID"],
        authorization_model_id=env.get("FGA_MODEL_ID") or None,
        credentials=credentials,
        timeout_millisec=int(env.get("FGA_TIMEOUT_MS", "3000")),
        retry_params=RetryParams(max_retry=int(env.get("FGA_MAX_RETRIES", "1"))),
    )
    return OpenFgaCheckClient(OpenFgaClient(configuration), consistency=env.get("FGA_CONSISTENCY") or None)
