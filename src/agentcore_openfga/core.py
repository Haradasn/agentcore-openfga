"""Core: map an MCP tool call to OpenFGA checks and decide, failing closed."""

from __future__ import annotations

import fnmatch
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from .templates import TemplateError, placeholders, render, validate_template

logger = logging.getLogger(__name__)

#: AgentCore Gateway prefixes tool names with the target name and three
#: underscores (``<target>___<tool>``), see the AWS ML blog post
#: "Apply fine-grained access control with Bedrock AgentCore Gateway interceptors".
GATEWAY_TOOL_SEPARATOR = "___"


@dataclass(frozen=True)
class CheckTemplate:
    """One OpenFGA check, expressed with templates.

    ``user`` defaults to the rule set's principal template.
    ``context`` values are templates too (e.g. ``{"current_time": "{now}"}``)
    and are sent as the OpenFGA condition context.
    """

    relation: str
    object: str
    user: str | None = None
    context: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for template in (self.object, self.user or "", *self.context.values()):
            validate_template(template)

    @property
    def uses_arguments(self) -> bool:
        templates = [self.object, self.user or "", *self.context.values()]
        return any(p == "args" or p.startswith("args.") for t in templates for p in placeholders(t))


@dataclass(frozen=True)
class CheckSpec:
    """A fully rendered OpenFGA check."""

    user: str
    relation: str
    object: str
    context: Mapping[str, str] | None = None


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    checks: tuple[CheckSpec, ...] = ()

    def __bool__(self) -> bool:  # pragma: no cover - convenience
        return self.allowed


class CheckClient(Protocol):
    """Anything that can evaluate OpenFGA checks.

    Must return one boolean per check, in order, and raise on any error
    (transport error, per-check error, ...). Errors are turned into deny.
    """

    def check_many(self, checks: Sequence[CheckSpec]) -> list[bool]: ...


@dataclass(frozen=True)
class RuleSet:
    """Which OpenFGA checks guard which tools.

    * ``principal``: template for the OpenFGA user, e.g. ``user:{claims.sub}``.
    * ``tools``: tool name (exact, or an ``fnmatch`` pattern such as
      ``billing___*``) -> list of checks. *All* checks must pass. An exact
      name wins, then the pattern with the most literal characters.
    * ``default``: checks for tools not matched in ``tools``. ``None`` means
      unknown tools are denied.

    Template variables: ``tool`` (full name as seen by the gateway), ``target``
    and ``tool_short`` (split on ``___``), ``args.*`` (tool arguments),
    ``claims.*`` (JWT claims), ``iam.principal_arn``, ``user`` (the rendered
    principal) and ``now`` (RFC 3339 UTC timestamp).
    """

    principal: str = "user:{claims.sub}"
    tools: Mapping[str, Sequence[CheckTemplate]] = field(default_factory=dict)
    default: Sequence[CheckTemplate] | None = (CheckTemplate("can_call", "tool:{tool}"),)

    def __post_init__(self) -> None:
        validate_template(self.principal)

    def checks_for(self, tool_name: str) -> Sequence[CheckTemplate] | None:
        if tool_name in self.tools:
            return self.tools[tool_name]
        matches = [p for p in self.tools if fnmatch.fnmatchcase(tool_name, p)]
        if matches:
            return self.tools[max(matches, key=_specificity)]
        return self.default

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RuleSet:
        """Build from a JSON-like dict (see ``examples/rules.json``)."""

        def _checks(items: Any) -> tuple[CheckTemplate, ...]:
            if not isinstance(items, list) or not items:
                raise ValueError("each rule must be a non-empty list of checks")
            out = []
            for item in items:
                if not isinstance(item, Mapping):
                    raise ValueError("each check must be an object")
                out.append(
                    CheckTemplate(
                        relation=str(item["relation"]),
                        object=str(item["object"]),
                        user=str(item["user"]) if item.get("user") else None,
                        context={str(k): str(v) for k, v in (item.get("context") or {}).items()},
                    )
                )
            return tuple(out)

        kwargs: dict[str, Any] = {}
        if "principal" in data:
            kwargs["principal"] = str(data["principal"])
        if "tools" in data:
            kwargs["tools"] = {str(k): _checks(v) for k, v in (data["tools"] or {}).items()}
        if "default" in data:
            kwargs["default"] = None if data["default"] is None else _checks(data["default"])
        return cls(**kwargs)


def _specificity(pattern: str) -> int:
    """Number of literal characters in an ``fnmatch`` pattern."""
    return len(re.sub(r"\[[^\]]*\]|[*?]", "", pattern))


def split_tool_name(tool_name: str) -> tuple[str, str]:
    """Split ``target___tool`` into ``(target, tool)``; ``("", name)`` if no prefix."""
    target, sep, short = tool_name.partition(GATEWAY_TOOL_SEPARATOR)
    if not sep:
        return "", tool_name
    return target, short


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class ToolAuthorizer:
    """Evaluate tool calls against OpenFGA using a :class:`RuleSet`."""

    def __init__(
        self,
        client: CheckClient,
        rules: RuleSet | None = None,
        *,
        clock: Callable[[], str] = _now,
    ) -> None:
        self.client = client
        self.rules = rules or RuleSet()
        self._clock = clock

    # -- helpers -----------------------------------------------------------
    def _variables(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None,
        claims: Mapping[str, Any] | None,
        iam_principal_arn: str | None,
    ) -> dict[str, Any]:
        target, short = split_tool_name(tool_name)
        variables: dict[str, Any] = {
            "tool": tool_name,
            "target": target,
            "tool_short": short,
            "args": dict(arguments or {}),
            "claims": dict(claims or {}),
            "now": self._clock(),
        }
        if iam_principal_arn:
            variables["iam"] = {"principal_arn": iam_principal_arn}
        return variables

    def resolve_principal(
        self,
        claims: Mapping[str, Any] | None = None,
        iam_principal_arn: str | None = None,
    ) -> str:
        """Render the principal template; raises TemplateError if identity is missing."""
        variables = self._variables("", None, claims, iam_principal_arn)
        return render(self.rules.principal, variables)

    def _render(
        self, templates: Sequence[CheckTemplate], variables: Mapping[str, Any]
    ) -> tuple[CheckSpec, ...]:
        specs = []
        for t in templates:
            user = render(t.user, variables) if t.user else variables["user"]
            specs.append(
                CheckSpec(
                    user=user,
                    relation=t.relation,
                    object=render(t.object, variables),
                    context={k: render(v, variables) for k, v in t.context.items()} or None,
                )
            )
        return tuple(specs)

    # -- public API --------------------------------------------------------
    def authorize_tool_call(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        user: str | None = None,
        claims: Mapping[str, Any] | None = None,
        iam_principal_arn: str | None = None,
    ) -> Decision:
        """Decide whether the caller may run ``tool_name`` with ``arguments``.

        Pass either ``user`` (an OpenFGA user such as ``user:anne``) or the
        identity (``claims`` / ``iam_principal_arn``) to render the principal
        template from. Every failure path returns a deny decision.
        """
        if not isinstance(tool_name, str) or not tool_name:
            return Decision(False, "missing tool name")
        if arguments is not None and not isinstance(arguments, Mapping):
            return Decision(False, "tool arguments must be an object")

        variables = self._variables(tool_name, arguments, claims, iam_principal_arn)
        try:
            variables["user"] = user or render(self.rules.principal, variables)
        except TemplateError as exc:
            return Decision(False, f"missing or invalid caller identity: {exc}")

        templates = self.rules.checks_for(tool_name)
        if not templates:
            return Decision(False, f"no authorization rule for tool '{tool_name}'")
        try:
            specs = self._render(templates, variables)
        except TemplateError as exc:
            return Decision(False, f"cannot build authorization check: {exc}")

        try:
            results = self.client.check_many(specs)
        except Exception as exc:  # noqa: BLE001 - fail closed on anything
            logger.warning("OpenFGA check failed, denying: %s", type(exc).__name__)
            return Decision(False, f"authorization service error ({type(exc).__name__})", specs)

        if len(results) != len(specs):
            return Decision(False, "authorization service returned an unexpected result", specs)
        for spec, ok in zip(specs, results, strict=True):
            if ok is not True:
                return Decision(False, f"{spec.user} lacks '{spec.relation}' on {spec.object}", specs)
        return Decision(True, "allowed", specs)

    def filter_tools(
        self,
        tools: Sequence[Mapping[str, Any]],
        *,
        user: str | None = None,
        claims: Mapping[str, Any] | None = None,
        iam_principal_arn: str | None = None,
    ) -> list[Mapping[str, Any]]:
        """Return only the tools the caller may call, for ``tools/list``.

        Checks that depend on tool arguments (``{args.*}``) cannot be evaluated
        at listing time and are skipped here; they are still enforced on
        ``tools/call``. On any error the result is an empty list (fail closed).
        """
        base = self._variables("", None, claims, iam_principal_arn)
        try:
            principal = user or render(self.rules.principal, base)
        except TemplateError:
            return []

        all_specs: list[CheckSpec] = []
        per_tool: list[tuple[Mapping[str, Any], slice | None]] = []
        for tool in tools:
            name = tool.get("name") if isinstance(tool, Mapping) else None
            templates = self.rules.checks_for(name) if isinstance(name, str) and name else None
            if not templates:
                per_tool.append((tool, None))
                continue
            static = [t for t in templates if not t.uses_arguments]
            variables = self._variables(name, None, claims, iam_principal_arn)
            variables["user"] = principal
            try:
                specs = self._render(static, variables)
            except TemplateError:
                per_tool.append((tool, None))
                continue
            start = len(all_specs)
            all_specs.extend(specs)
            per_tool.append((tool, slice(start, len(all_specs))))

        results: list[bool] = []
        if all_specs:
            try:
                results = self.client.check_many(all_specs)
            except Exception as exc:  # noqa: BLE001 - fail closed
                logger.warning("OpenFGA batch check failed, hiding all tools: %s", type(exc).__name__)
                return []
            if len(results) != len(all_specs):
                return []

        visible = []
        for tool, sl in per_tool:
            if sl is None:
                continue
            if all(r is True for r in results[sl]):
                visible.append(tool)
        return visible


def authorize_tool_call(
    user: str,
    tool_name: str,
    args: Mapping[str, Any] | None,
    *,
    client: CheckClient,
    rules: RuleSet | None = None,
    claims: Mapping[str, Any] | None = None,
) -> Decision:
    """Functional shortcut for :meth:`ToolAuthorizer.authorize_tool_call`."""
    return ToolAuthorizer(client, rules).authorize_tool_call(tool_name, args, user=user, claims=claims)
