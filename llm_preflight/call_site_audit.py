"""Static, offline checks of Anthropic Messages API calls against the Claude 5.5 migration guides.

The checks are advisory: they read literal arguments with ``ast`` and never import project
code or contact a provider. Anything they cannot read is listed as ``not_checked``.
"""

from __future__ import annotations

import ast
from typing import Any

AS_OF = "2026-12-18"
_GUIDE = "https://platform.claude.com/docs/en/models/{}/migration-guide"
_SONNET = "claude-sonnet-5-5"
_OPUS = "claude-opus-5-5"
_HAIKU = "claude-haiku-5-5"
_ALL = (_SONNET, _OPUS, _HAIKU)
_SONNET_OPUS = (_SONNET, _OPUS)
_SMALL_MAX_TOKENS = 256
_METHODS = {"create", "stream", "parse"}
_SAMPLING = ("temperature", "top_p", "top_k")


def _rule(severity: str, message: str, applies_to: tuple[str, ...]) -> dict[str, Any]:
    return {
        "severity": severity,
        "message": message,
        "applies_to": list(applies_to),
        "sources": {m: _GUIDE.format(m.removeprefix("claude-")) for m in applies_to},
        "as_of": AS_OF,
    }


RULES: dict[str, dict[str, Any]] = {
    "sampling_parameters": _rule(
        "breaks", "temperature, top_p and top_k are rejected; remove them.", _ALL
    ),
    "thinking_budget": _rule(
        "breaks",
        "Thinking budgets are rejected; use adaptive thinking and an effort level.",
        _ALL,
    ),
    "thinking_disabled": _rule(
        "breaks",
        'thinking {"type": "disabled"} is rejected; Sonnet 5.5 accepts "between_tools" and '
        "Opus 5.5 always thinks.",
        _SONNET_OPUS,
    ),
    "forced_tool_choice": _rule(
        "breaks",
        "A forced tool_choice is rejected; use auto with a strict tool.",
        _SONNET_OPUS,
    ),
    "assistant_prefill": _rule(
        "breaks",
        "A conversation ending in an assistant turn (prefill) is rejected.",
        _ALL,
    ),
    "first_block_read": _rule(
        "likely_wrong",
        "Reads content[0], which can be a thinking block; select blocks by type.",
        _ALL,
    ),
    "small_max_tokens": _rule(
        "likely_wrong",
        f"max_tokens of {_SMALL_MAX_TOKENS} or less also has to cover thinking and can run out "
        "before any text (heuristic threshold).",
        _ALL,
    ),
}


def _method(func: ast.expr) -> bool:
    parts = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    return len(parts) >= 2 and parts[0] in _METHODS and parts[1] == "messages"


def _literal_dict(node: ast.expr | None, key: str) -> Any:
    """The constant value under key in a dict literal, or None."""
    if not isinstance(node, ast.Dict):
        return None
    for k, v in zip(node.keys, node.values, strict=True):
        if (
            isinstance(k, ast.Constant)
            and k.value == key
            and isinstance(v, ast.Constant)
        ):
            return v.value
    return None


def _ends_with_assistant_turn(node: ast.expr | None) -> bool:
    if not isinstance(node, ast.List) or not node.elts:
        return False
    return _literal_dict(node.elts[-1], "role") == "assistant"


def _reads_first_block(
    tree: ast.Module, call: ast.Call, parents: dict[ast.AST, ast.AST]
) -> bool:
    names: set[str] = set()
    node: ast.AST = call
    while node in parents:
        node = parents[node]
        if isinstance(node, ast.Assign):
            names |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    for found in ast.walk(tree):
        is_first = (
            isinstance(found, ast.Subscript)
            and isinstance(found.value, ast.Attribute)
            and found.value.attr == "content"
            and isinstance(found.slice, ast.Constant)
            and found.slice.value == 0
        )
        if not is_first:
            continue
        base = found.value.value  # type: ignore[attr-defined]
        base = base.value if isinstance(base, ast.Await) else base
        if base is call or (isinstance(base, ast.Name) and base.id in names):
            return True
    return False


def _findings(
    call: ast.Call, tree: ast.Module, parents: dict[ast.AST, ast.AST]
) -> list[str]:
    kwargs = {k.arg: k.value for k in call.keywords if k.arg}
    found = []
    if any(name in kwargs for name in _SAMPLING):
        found.append("sampling_parameters")
    thinking = _literal_dict(kwargs.get("thinking"), "type")
    if thinking == "enabled":
        found.append("thinking_budget")
    if thinking == "disabled":
        found.append("thinking_disabled")
    if _literal_dict(kwargs.get("tool_choice"), "type") in {"any", "tool"}:
        found.append("forced_tool_choice")
    if _ends_with_assistant_turn(kwargs.get("messages")):
        found.append("assistant_prefill")
    if _reads_first_block(tree, call, parents):
        found.append("first_block_read")
    limit = kwargs.get("max_tokens")
    if (
        isinstance(limit, ast.Constant)
        and isinstance(limit.value, int)
        and limit.value <= _SMALL_MAX_TOKENS
    ):
        found.append("small_max_tokens")
    return found


def _not_checked(call: ast.Call) -> list[str]:
    kwargs = {k.arg: k.value for k in call.keywords if k.arg}
    unread = ["**kwargs"] if any(k.arg is None for k in call.keywords) else []
    for name in ("thinking", "tool_choice", "messages"):
        if name in kwargs and not isinstance(kwargs[name], (ast.Dict, ast.List)):
            unread.append(name)
    return unread


def audit_call_sites(source: str, path: str) -> list[dict[str, Any]]:
    """Call sites of the Anthropic Messages API in Python source, with findings per call."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    mentions_claude = "anthropic" in source.lower() or "claude" in source.lower()
    parents = {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }
    sites = []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or not _method(call.func):
            continue
        kwargs = {k.arg: k.value for k in call.keywords if k.arg}
        # Other SDKs also have messages.create, so require a sign that this is Claude.
        if not mentions_claude and "max_tokens" not in kwargs:
            continue
        model = kwargs.get("model")
        sites.append(
            {
                "path": path,
                "line": call.lineno,
                "model": model.value
                if isinstance(model, ast.Constant) and isinstance(model.value, str)
                else None,
                "findings": [
                    {"rule": name, **RULES[name]}
                    for name in _findings(call, tree, parents)
                ],
                "not_checked": _not_checked(call),
            }
        )
    return sorted(sites, key=lambda site: site["line"])
