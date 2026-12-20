from __future__ import annotations

import json

import pytest

from agentcore_openfga.core import (
    CheckTemplate,
    RuleSet,
    ToolAuthorizer,
    authorize_tool_call,
    split_tool_name,
)

from .conftest import EXAMPLES, FIXED_NOW, FakeCheckClient

ANNE = {"sub": "anne", "client_id": "support-bot"}


def test_allow_with_argument_derived_object(make_authorizer, anne_client):
    decision = make_authorizer(anne_client).authorize_tool_call(
        "docs___get_document", {"document_id": "kb-001"}, claims=ANNE
    )
    assert decision.allowed, decision.reason
    checks = anne_client.calls[0]
    assert [(c.user, c.relation, c.object) for c in checks] == [
        ("user:anne", "can_call", "tool:docs___get_document"),
        ("agent:support-bot", "allowed_agent", "tool:docs___get_document"),
        ("user:anne", "viewer", "document:kb-001"),
    ]
    assert checks[0].context == {"current_time": FIXED_NOW}
    assert checks[2].context is None


def test_deny_when_resource_check_fails(make_authorizer, anne_client):
    decision = make_authorizer(anne_client).authorize_tool_call(
        "docs___get_document", {"document_id": "secret-9"}, claims=ANNE
    )
    assert not decision.allowed
    assert "viewer" in decision.reason and "document:secret-9" in decision.reason


def test_deny_when_tool_check_fails(make_authorizer, anne_client):
    decision = make_authorizer(anne_client).authorize_tool_call(
        "billing___issue_refund", {"order_id": "o-1"}, claims=ANNE
    )
    assert not decision.allowed
    assert "can_call" in decision.reason


def test_deny_when_agent_not_allowed(make_authorizer):
    client = FakeCheckClient({("user:anne", "can_call", "tool:time___get_datetime")})
    decision = make_authorizer(client).authorize_tool_call(
        "time___get_datetime", {}, claims={"sub": "anne", "client_id": "rogue-bot"}
    )
    assert not decision.allowed
    assert "agent:rogue-bot" in decision.reason


def test_openfga_error_denies(make_authorizer):
    client = FakeCheckClient(error=ConnectionError("boom"))
    decision = make_authorizer(client).authorize_tool_call("time___get_datetime", {}, claims=ANNE)
    assert not decision.allowed
    assert "ConnectionError" in decision.reason


def test_wrong_number_of_results_denies(make_authorizer):
    class Short:
        def check_many(self, checks):
            return [True]

    decision = make_authorizer(Short()).authorize_tool_call("time___get_datetime", {}, claims=ANNE)
    assert not decision.allowed


def test_non_boolean_result_denies(make_authorizer):
    class Truthy:
        def check_many(self, checks):
            return ["yes"] * len(checks)

    decision = make_authorizer(Truthy()).authorize_tool_call("time___get_datetime", {}, claims=ANNE)
    assert not decision.allowed


@pytest.mark.parametrize("claims", [None, {}, {"client_id": "support-bot"}, {"sub": ""}, {"sub": 3.5}])
def test_missing_identity_denies(make_authorizer, anne_client, claims):
    decision = make_authorizer(anne_client).authorize_tool_call("time___get_datetime", {}, claims=claims)
    assert not decision.allowed
    assert "identity" in decision.reason
    assert anne_client.calls == []


def test_missing_argument_denies_without_calling_openfga(make_authorizer, anne_client):
    decision = make_authorizer(anne_client).authorize_tool_call("docs___get_document", {}, claims=ANNE)
    assert not decision.allowed
    assert "args.document_id" in decision.reason
    assert anne_client.calls == []


@pytest.mark.parametrize(
    "value",
    ["kb-001#owner", "kb 001", "*", "", "x" * 201, "a\nb", {"id": "kb-001"}, ["kb-001"], True, None],
)
def test_unsafe_argument_values_deny(make_authorizer, anne_client, value):
    decision = make_authorizer(anne_client).authorize_tool_call(
        "docs___get_document", {"document_id": value}, claims=ANNE
    )
    assert not decision.allowed
    assert anne_client.calls == []


def test_integer_argument_is_accepted(make_authorizer):
    client = FakeCheckClient(
        {
            ("user:anne", "can_call", "tool:docs___get_document"),
            ("agent:support-bot", "allowed_agent", "tool:docs___get_document"),
            ("user:anne", "viewer", "document:42"),
        }
    )
    decision = make_authorizer(client).authorize_tool_call(
        "docs___get_document", {"document_id": 42}, claims=ANNE
    )
    assert decision.allowed


def test_wildcard_subject_claim_cannot_become_public_user(make_authorizer, anne_client):
    decision = make_authorizer(anne_client).authorize_tool_call(
        "time___get_datetime", {}, claims={"sub": "*", "client_id": "support-bot"}
    )
    assert not decision.allowed


def test_arguments_must_be_an_object(make_authorizer, anne_client):
    decision = make_authorizer(anne_client).authorize_tool_call("time___get_datetime", ["x"], claims=ANNE)
    assert not decision.allowed


def test_missing_tool_name_denies(make_authorizer, anne_client):
    assert not make_authorizer(anne_client).authorize_tool_call("", {}, claims=ANNE).allowed


def test_unknown_tool_denied_when_no_default():
    rules = RuleSet(tools={"a___b": (CheckTemplate("can_call", "tool:{tool}"),)}, default=None)
    client = FakeCheckClient({("user:anne", "can_call", "tool:a___b")})
    authorizer = ToolAuthorizer(client, rules)
    assert authorizer.authorize_tool_call("a___b", {}, user="user:anne").allowed
    decision = authorizer.authorize_tool_call("other___tool", {}, user="user:anne")
    assert not decision.allowed and "no authorization rule" in decision.reason


def test_fnmatch_patterns_and_template_variables():
    rules = RuleSet.from_dict(
        {
            "principal": "employee:{claims.email}",
            "tools": {"billing___*": [{"relation": "operator", "object": "service:{target}"}]},
            "default": None,
        }
    )
    client = FakeCheckClient({("employee:a@example.com", "operator", "service:billing")})
    authorizer = ToolAuthorizer(client, rules)
    assert authorizer.authorize_tool_call("billing___refund", {}, claims={"email": "a@example.com"}).allowed
    assert not authorizer.authorize_tool_call("docs___read", {}, claims={"email": "a@example.com"}).allowed


def test_tool_short_variable():
    rules = RuleSet(default=(CheckTemplate("can_call", "action:{tool_short}"),))
    client = FakeCheckClient({("user:anne", "can_call", "action:read")})
    assert ToolAuthorizer(client, rules).authorize_tool_call("docs___read", {}, user="user:anne").allowed


def test_iam_principal():
    rules = RuleSet(principal="iam_role:{iam.principal_arn}")
    arn = "arn:aws:iam::111122223333:role/MyCallerRole"
    client = FakeCheckClient({(f"iam_role:{arn}", "can_call", "tool:t___x")})
    authorizer = ToolAuthorizer(client, rules)
    assert authorizer.authorize_tool_call("t___x", {}, iam_principal_arn=arn).allowed
    assert not authorizer.authorize_tool_call("t___x", {}, claims={"sub": "anne"}).allowed


def test_functional_api():
    client = FakeCheckClient({("user:anne", "can_call", "tool:get_weather")})
    assert authorize_tool_call("user:anne", "get_weather", {"city": "Tokyo"}, client=client).allowed
    assert not authorize_tool_call("user:bob", "get_weather", {}, client=client).allowed


def test_split_tool_name():
    assert split_tool_name("docs___get_document") == ("docs", "get_document")
    assert split_tool_name("plain") == ("", "plain")


def test_filter_tools_skips_argument_checks(make_authorizer, anne_client):
    tools = [{"name": n} for n in ("docs___get_document", "billing___issue_refund", "time___get_datetime")]
    visible = make_authorizer(anne_client).filter_tools(tools, claims=ANNE)
    assert [t["name"] for t in visible] == ["docs___get_document", "time___get_datetime"]
    # one batch, and no document check at listing time
    assert len(anne_client.calls) == 1
    assert all(not c.object.startswith("document:") for c in anne_client.calls[0])


def test_filter_tools_fails_closed(make_authorizer):
    client = FakeCheckClient(error=TimeoutError())
    assert make_authorizer(client).filter_tools([{"name": "time___get_datetime"}], claims=ANNE) == []


def test_filter_tools_without_identity_is_empty(make_authorizer, anne_client):
    assert make_authorizer(anne_client).filter_tools([{"name": "time___get_datetime"}], claims={}) == []


def test_filter_tools_drops_unnamed_and_unruled_tools(anne_client):
    rules = RuleSet(tools={"time___get_datetime": (CheckTemplate("can_call", "tool:{tool}"),)}, default=None)
    authorizer = ToolAuthorizer(anne_client, rules)
    visible = authorizer.filter_tools(
        [{"name": "time___get_datetime"}, {"name": "unknown___x"}, {"description": "no name"}],
        user="user:anne",
    )
    assert [t["name"] for t in visible] == ["time___get_datetime"]


def test_ruleset_from_dict_validation():
    with pytest.raises(ValueError):
        RuleSet.from_dict({"tools": {"x": []}})
    with pytest.raises(ValueError):
        RuleSet.from_dict({"tools": {"x": ["not an object"]}})
    assert RuleSet.from_dict({"default": None}).default is None


def test_example_rules_file_loads():
    rules = RuleSet.from_dict(json.loads((EXAMPLES / "rules.json").read_text()))
    assert rules.checks_for("docs___get_document")[2].uses_arguments
    assert not rules.checks_for("time___get_datetime")[0].uses_arguments


def _rule(relation):
    return [{"relation": relation, "object": "tool:{tool}"}]


@pytest.mark.parametrize("reverse", [False, True])
def test_most_specific_pattern_wins_regardless_of_order(reverse):
    patterns = {
        "*": _rule("a"),
        "docs___*": _rule("b"),
        "docs___delete_*": _rule("c"),
        "docs___x": _rule("d"),
    }
    items = list(patterns.items())
    rules = RuleSet.from_dict({"tools": dict(reversed(items) if reverse else items)})
    matched = {
        t: rules.checks_for(t)[0].relation for t in ("z", "docs___get", "docs___delete_all", "docs___x")
    }
    assert matched == {"z": "a", "docs___get": "b", "docs___delete_all": "c", "docs___x": "d"}


@pytest.mark.parametrize(
    "bad", ["user:{claims.https://x/y}", "user:{claims.sub", "user:{}", "user:claims.sub}"]
)
def test_broken_placeholders_are_rejected_when_rules_load(bad):
    with pytest.raises(ValueError):
        RuleSet.from_dict({"principal": bad})
    with pytest.raises(ValueError):
        RuleSet.from_dict({"default": [{"relation": "r", "object": bad}]})


def test_claim_names_with_a_colon():
    client = FakeCheckClient({("user:t-1", "can_call", "tool:a")})
    rules = RuleSet.from_dict({"principal": "user:{claims.custom:tenant}"})
    assert ToolAuthorizer(client, rules).authorize_tool_call("a", {}, claims={"custom:tenant": "t-1"}).allowed


def test_example_rules_deny_unlisted_tools_and_match_the_readme(example_rules):
    assert example_rules.checks_for("docs___added_later") is None
    readme = (EXAMPLES.parent / "README.md").read_text()
    snippet = readme.split("`examples/rules.json`:\n\n```json\n", 1)[1].split("```", 1)[0]
    assert json.loads(snippet) == json.loads((EXAMPLES / "rules.json").read_text())
