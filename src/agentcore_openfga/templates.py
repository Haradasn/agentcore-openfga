"""Tiny, strict string templating for OpenFGA user/object identifiers.

Templates look like ``document:{args.document_id}`` or ``user:{claims.sub}``.
Each ``{dotted.path}`` placeholder is looked up in a variables mapping.

The rendering is deliberately strict because the output is used as an
authorization identifier:

* a missing variable is an error (callers deny the request),
* only ``str`` and ``int`` values are accepted (no dicts, lists, bools, None),
* values must not contain whitespace, control characters or ``#`` and must
  not be the bare wildcard ``*``. ``#`` would let an attacker-controlled
  argument turn an object into a userset (``doc:1#owner``) and ``*`` would turn
  a principal into the public wildcard ``user:*``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_:-]+)*)\}")
_FORBIDDEN = re.compile(r"[\s#\x00-\x1f\x7f]")
MAX_VALUE_LENGTH = 200


class TemplateError(ValueError):
    """Raised when a template cannot be rendered safely."""


def lookup(variables: Mapping[str, Any], path: str) -> Any:
    """Resolve a dotted path (``args.document_id``) in nested mappings."""
    current: Any = variables
    for part in path.split("."):
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        else:
            raise TemplateError(f"missing value for '{{{path}}}'")
    return current


def _validate_value(path: str, value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise TemplateError(f"value for '{{{path}}}' must be a string or integer")
    text = str(value)
    if not text:
        raise TemplateError(f"value for '{{{path}}}' is empty")
    if len(text) > MAX_VALUE_LENGTH:
        raise TemplateError(f"value for '{{{path}}}' is too long")
    if text == "*":
        raise TemplateError(f"value for '{{{path}}}' must not be a wildcard")
    if _FORBIDDEN.search(text):
        raise TemplateError(f"value for '{{{path}}}' contains forbidden characters")
    return text


def render(template: str, variables: Mapping[str, Any]) -> str:
    """Render ``template`` with ``variables``; raise TemplateError on any problem."""

    def _sub(match: re.Match[str]) -> str:
        path = match.group(1)
        return _validate_value(path, lookup(variables, path))

    return _PLACEHOLDER.sub(_sub, template)


def validate_template(template: str) -> None:
    """Raise TemplateError if ``template`` has braces that are not a valid placeholder.

    Otherwise a typo, or a claim name the syntax cannot express, would be sent to
    OpenFGA literally and deny every call without an explanation.
    """
    if re.search(r"[{}]", _PLACEHOLDER.sub("", template)):
        raise TemplateError(f"invalid placeholder in template {template!r}")


def placeholders(template: str) -> list[str]:
    """Return the dotted paths used by ``template``."""
    return _PLACEHOLDER.findall(template)
