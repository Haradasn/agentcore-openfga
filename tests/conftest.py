from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from agentcore_openfga.core import CheckSpec, RuleSet, ToolAuthorizer

FIXTURES = Path(__file__).parent / "fixtures"
EXAMPLES = Path(__file__).parent.parent / "examples"
FIXED_NOW = "2026-12-19T12:00:00Z"


class FakeCheckClient:
    """In-memory stand-in for OpenFGA: a set of allowed (user, relation, object)."""

    def __init__(self, allowed=(), *, error: Exception | None = None):
        self.allowed = set(allowed)
        self.error = error
        self.calls: list[list[CheckSpec]] = []

    def check_many(self, checks: Sequence[CheckSpec]) -> list[bool]:
        self.calls.append(list(checks))
        if self.error:
            raise self.error
        return [(c.user, c.relation, c.object) in self.allowed for c in checks]


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture
def example_rules() -> RuleSet:
    return RuleSet.from_dict(json.loads((EXAMPLES / "rules.json").read_text()))


# Tuples that make "anne" (via agent "support-bot") match the example store.
ANNE_ALLOWED = {
    ("user:anne", "can_call", "tool:docs___get_document"),
    ("agent:support-bot", "allowed_agent", "tool:docs___get_document"),
    ("user:anne", "viewer", "document:kb-001"),
    ("user:anne", "can_call", "tool:time___get_datetime"),
    ("agent:support-bot", "allowed_agent", "tool:time___get_datetime"),
    ("user:anne", "can_call", "tool:x_amz_bedrock_agentcore_search"),
    ("agent:support-bot", "allowed_agent", "tool:x_amz_bedrock_agentcore_search"),
    ("user:anne", "can_call", "tool:docs___update_document"),
    ("agent:support-bot", "allowed_agent", "tool:docs___update_document"),
}


@pytest.fixture
def anne_client() -> FakeCheckClient:
    return FakeCheckClient(ANNE_ALLOWED)


@pytest.fixture
def make_authorizer(example_rules):
    def _make(client, rules=None):
        return ToolAuthorizer(client, rules or example_rules, clock=lambda: FIXED_NOW)

    return _make
