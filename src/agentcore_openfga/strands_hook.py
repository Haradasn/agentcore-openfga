"""Optional Strands Agents integration: check OpenFGA before every tool call.

Uses the Strands hooks API (verified against ``strands-agents`` 1.70.0):
``HookProvider.register_hooks(registry)``, ``registry.add_callback(BeforeToolCallEvent, cb)``
and ``BeforeToolCallEvent.cancel_tool`` (a string becomes an error tool result).

Needs the ``strands`` extra, see the README for how to install it.

This is useful when tools run *inside* the agent process (local Python tools)
rather than behind an AgentCore Gateway. Behind a gateway, prefer the
interceptor: it cannot be bypassed by the agent code.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

from strands.hooks import BeforeToolCallEvent, HookProvider, HookRegistry

from .core import ToolAuthorizer

logger = logging.getLogger(__name__)

IdentityResolver = Callable[[BeforeToolCallEvent], "str | Mapping[str, Any] | None"]


def _default_resolver(event: BeforeToolCallEvent) -> str | Mapping[str, Any] | None:
    """Read ``fga_user`` (OpenFGA user string) or ``fga_claims`` from invocation state.

    Example: ``agent("...", invocation_state={"fga_user": "user:anne"})``.
    """
    state = event.invocation_state or {}
    return state.get("fga_user") or state.get("fga_claims")


class OpenFGAToolGuard(HookProvider):
    """Cancel tool calls that OpenFGA does not allow (fail closed)."""

    def __init__(
        self,
        authorizer: ToolAuthorizer,
        *,
        identity: IdentityResolver = _default_resolver,
        deny_message: str = "Not authorized to call tool '{tool}'.",
    ) -> None:
        self.authorizer = authorizer
        self.identity = identity
        self.deny_message = deny_message

    def register_hooks(self, registry: HookRegistry, **kwargs: Any) -> None:
        registry.add_callback(BeforeToolCallEvent, self.before_tool_call)

    def before_tool_call(self, event: BeforeToolCallEvent) -> None:
        tool_use = event.tool_use
        name = tool_use.get("name", "")
        message = self.deny_message.format(tool=name)
        try:
            who = self.identity(event)
        except Exception:  # noqa: BLE001 - fail closed
            who = None
        if isinstance(who, str) and who:
            decision = self.authorizer.authorize_tool_call(name, tool_use.get("input"), user=who)
        elif isinstance(who, Mapping) and who:
            decision = self.authorizer.authorize_tool_call(name, tool_use.get("input"), claims=who)
        else:
            logger.info("deny tool=%s reason=missing identity", name)
            event.cancel_tool = message
            return
        logger.info("%s tool=%s reason=%s", "allow" if decision.allowed else "deny", name, decision.reason)
        if not decision.allowed:
            event.cancel_tool = message
