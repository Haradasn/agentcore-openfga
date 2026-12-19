"""Authorize Amazon Bedrock AgentCore tool calls with OpenFGA."""

from .core import (
    CheckClient,
    CheckSpec,
    CheckTemplate,
    Decision,
    RuleSet,
    ToolAuthorizer,
    authorize_tool_call,
)
from .fga import OpenFgaCheckClient, client_from_env
from .interceptor import Interceptor, InterceptorSettings, lambda_handler

__all__ = [
    "CheckClient",
    "CheckSpec",
    "CheckTemplate",
    "Decision",
    "Interceptor",
    "InterceptorSettings",
    "OpenFgaCheckClient",
    "RuleSet",
    "ToolAuthorizer",
    "authorize_tool_call",
    "client_from_env",
    "lambda_handler",
]

__version__ = "0.1.0"
