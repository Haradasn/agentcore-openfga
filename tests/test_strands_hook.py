"""Tests for the Strands hook, including one run through a real strands Agent loop."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

pytest.importorskip("strands")

from strands import Agent, tool  # noqa: E402
from strands.hooks import BeforeToolCallEvent, HookRegistry  # noqa: E402
from strands.models.model import Model  # noqa: E402

from agentcore_openfga.core import CheckTemplate, RuleSet, ToolAuthorizer  # noqa: E402
from agentcore_openfga.strands_hook import OpenFGAToolGuard  # noqa: E402

from .conftest import FakeCheckClient  # noqa: E402

RULES = RuleSet(
    principal="user:{claims.sub}",
    tools={
        "read_document": (
            CheckTemplate("can_call", "tool:{tool}"),
            CheckTemplate("viewer", "document:{args.document_id}"),
        )
    },
)
ALLOWED = {
    ("user:anne", "can_call", "tool:read_document"),
    ("user:anne", "viewer", "document:kb-001"),
}


def _event(name, tool_input, state):
    return BeforeToolCallEvent(
        agent=MagicMock(),
        selected_tool=None,
        tool_use={"toolUseId": "t1", "name": name, "input": tool_input},
        invocation_state=state,
    )


def _guard():
    return OpenFGAToolGuard(ToolAuthorizer(FakeCheckClient(ALLOWED), RULES))


@pytest.mark.parametrize(
    ("state", "tool_input", "cancelled"),
    [
        ({"fga_user": "user:anne"}, {"document_id": "kb-001"}, False),
        ({"fga_claims": {"sub": "anne"}}, {"document_id": "kb-001"}, False),
        ({"fga_user": "user:anne"}, {"document_id": "secret"}, True),
        ({"fga_user": "user:bob"}, {"document_id": "kb-001"}, True),
        ({}, {"document_id": "kb-001"}, True),
        ({"fga_user": "user:anne"}, "not-an-object", True),
    ],
)
def test_before_tool_call(state, tool_input, cancelled):
    registry = HookRegistry()
    registry.add_hook(_guard())
    event, _ = registry.invoke_callbacks(_event("read_document", tool_input, state))
    assert bool(event.cancel_tool) is cancelled
    if cancelled:
        assert event.cancel_tool == "Not authorized to call tool 'read_document'."


def test_resolver_error_fails_closed():
    def broken(event):
        raise RuntimeError("no identity")

    guard = OpenFGAToolGuard(ToolAuthorizer(FakeCheckClient(ALLOWED), RULES), identity=broken)
    event = _event("read_document", {"document_id": "kb-001"}, {"fga_user": "user:anne"})
    guard.before_tool_call(event)
    assert event.cancel_tool


# -- end to end through the Strands agent loop ---------------------------------


class ScriptedModel(Model):
    """A model that asks for one tool call, then answers with plain text."""

    def __init__(self, document_id: str):
        self.document_id = document_id
        self.tool_results: list[dict] = []

    def update_config(self, **model_config):
        pass

    def get_config(self):
        return {}

    async def structured_output(self, output_model, prompt, system_prompt=None, **kwargs):
        raise NotImplementedError
        yield  # pragma: no cover

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        for message in messages:
            for block in message.get("content", []):
                if "toolResult" in block:
                    self.tool_results.append(block["toolResult"])
        yield {"messageStart": {"role": "assistant"}}
        if not self.tool_results:
            yield {
                "contentBlockStart": {"start": {"toolUse": {"toolUseId": "call-1", "name": "read_document"}}}
            }
            yield {
                "contentBlockDelta": {
                    "delta": {"toolUse": {"input": json.dumps({"document_id": self.document_id})}}
                }
            }
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "tool_use"}}
        else:
            yield {"contentBlockStart": {"start": {}}}
            yield {"contentBlockDelta": {"delta": {"text": "done"}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "end_turn"}}


@pytest.mark.parametrize(("document_id", "should_run"), [("kb-001", True), ("secret", False)])
def test_agent_loop(document_id, should_run):
    executed = []

    @tool
    def read_document(document_id: str) -> str:
        """Read a document by id."""
        executed.append(document_id)
        return f"contents of {document_id}"

    model = ScriptedModel(document_id)
    agent = Agent(model=model, tools=[read_document], hooks=[_guard()], callback_handler=None)
    agent("read it", invocation_state={"fga_user": "user:anne"})

    assert (executed == [document_id]) is should_run
    assert len(model.tool_results) == 1
    status = model.tool_results[0]["status"]
    assert status == ("success" if should_run else "error")
    if not should_run:
        assert "Not authorized" in model.tool_results[0]["content"][0]["text"]
