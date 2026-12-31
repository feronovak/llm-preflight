"""Check one SDK call against the constraints of one model behaviour row."""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable
from typing import Any

from .model_data import call_rules
from .scan.calls import ABSENT, UNKNOWN, Call

# A number the API requires beside the values its limits apply to.
_REQUIRED_NUMBER = "thinking.budget_tokens"
_BLANKS = (" ", "\t", "\n", "\r")  # what a prefill may not end with


def _is_accepted(value: Any, accepted: list[Any]) -> bool:
    return any(
        value == item and isinstance(value, bool) == isinstance(item, bool)
        for item in accepted
    )


# What one rule finds in one call: (field, effect) pairs and unread fields.
_Outcome = tuple[list[tuple[str, str]], set[str]]


def _argument_values(
    call: Call, rule: dict[str, Any], accepts: Any, row: dict[str, Any]
) -> _Outcome:
    found, unread = [], set()
    for path in rule["arguments"]:
        value, changed = call.read(path)
        if value is UNKNOWN or changed:  # an absent key may have been added
            unread.add(path.partition(".")[0])
        if value is ABSENT or value is UNKNOWN:
            continue
        if accepts is True or _is_accepted(value, accepts[path]):
            effect = rule.get("accepted_effect")
        else:
            effect = rule.get("effect", "breaks")
        if effect:
            found.append((path, "may_break" if changed else effect))
    return found, unread


def _arguments_together(
    call: Call, rule: dict[str, Any], accepts: Any, row: dict[str, Any]
) -> _Outcome:
    names = rule["arguments"]
    if accepts:
        return [], set()
    read = [call.read(name) for name in names]
    unread = {
        name.partition(".")[0]
        for name, (value, changed) in zip(names, read, strict=True)
        if value is UNKNOWN or changed
    }
    if any(value is ABSENT or value is UNKNOWN for value, _ in read):
        return [], unread
    effect = "may_break" if unread else rule.get("effect", "breaks")
    return [(", ".join(names), effect)], unread


def _last_message_role(
    call: Call, rule: dict[str, Any], accepts: Any, row: dict[str, Any]
) -> _Outcome:
    if accepts:
        return [], set()
    name = rule["arguments"][0]
    role, changed = call.last_role(name)
    if role is ABSENT:
        return [], {name} if changed else set()
    unread = {name} if role is UNKNOWN or changed else set()
    if role is UNKNOWN or role not in rule["roles"]:
        return [], unread
    if not call.writes_last_turn(name):
        built = call.builds_last_turn(name)
        return [(name, "may_break")] if built else [], {name}
    effect = "may_break" if changed else rule.get("effect", "breaks")
    return [(name, effect)], unread


def _thinking_is_off(call: Call, rule: dict[str, Any], thinking: Any) -> bool:
    if thinking not in rule.get("off_values", ()):
        return False
    argument = rule.get("off_only_without", {}).get(thinking)
    if argument is None:
        return True
    # The argument may also arrive in an argument list or body read only in part.
    value, _ = call.read(argument)
    return value is ABSENT and not call.unread and not call.unread_fields


def starts_with_forced_call(
    call: Call, rule: dict[str, Any], row: dict[str, Any], thinking: Any
) -> bool:
    """Whether the call forces a tool in a way the model accepts.

    Such a reply starts with the tool call and has no thinking block.
    """
    name = rule.get("forced_by", "")
    forced = call_rules().get((call.provider, call.api, name))
    if forced is None or name not in row:
        return False
    if thinking is not ABSENT and thinking not in rule.get("forced_with", ()):
        return False
    path = forced["arguments"][0]
    value, changed = call.read(path)
    if changed or value not in rule.get("forced_values", ()):
        return False
    accepts = row[name]["accepts"]
    return accepts is True or _is_accepted(value, accepts[path])


def _reads_first_block(
    call: Call, rule: dict[str, Any], accepts: Any, row: dict[str, Any]
) -> _Outcome:
    """`accepts` says the reply starts with text when the call sets nothing."""
    thinking, changed = call.read(rule["arguments"][0])
    if not changed and (
        _thinking_is_off(call, rule, thinking)
        or starts_with_forced_call(call, rule, row, thinking)
    ):
        return [], set()
    if accepts and not changed and thinking not in rule.get("on_values", ()):
        return [], set()
    if call.reads_first_block:
        return [("content", rule.get("effect", "breaks"))], set()
    return [], {"response"} if call.response_leaves else set()


_Matcher = Callable[[Call, dict[str, Any], Any, dict[str, Any]], _Outcome]
_MATCH: dict[str, _Matcher] = {
    "argument_values": _argument_values,
    "arguments_together": _arguments_together,
    "last_message_role": _last_message_role,
    "reads_first_block": _reads_first_block,
}
# What a condition of a behaviour entry finds: (field, effect, message and fix),
# and the fields it could not read.
_Conditional = tuple[list[tuple[str, str, dict[str, str]]], set[str]]


def _refused_value(
    call: Call, rule: dict[str, Any], refusal: dict[str, Any]
) -> _Conditional:
    """An accepted value the model refuses next to another argument's value."""
    found = []
    unread: set[str] = set()
    other_path = refusal["argument"]
    for path in rule["arguments"]:
        value, changed = call.read(path)
        if value not in refusal["accepted"]:
            continue
        other, other_changed = call.read(other_path)
        if other is UNKNOWN or changed or other_changed:
            unread |= {name.partition(".")[0] for name in (path, other_path)}
        if other in refusal["values"]:
            effect = "may_break" if changed or other_changed else "breaks"
            wording = {
                "message": f"The model rejects this with {other_path} "
                f"{' or '.join(refusal['values'])}.",
                "fix": f"Change {rule['arguments'][0]} or {other_path}.",
            }
            found.append((path, effect, wording))
    return found, unread


def _refused_turn(
    call: Call, rule: dict[str, Any], refusal: dict[str, Any]
) -> _Conditional:
    """A last turn the model takes, but not next to another argument.

    `sdk_argument` is the SDK's own name for it, which is never certain.
    """
    turns, unread = _last_message_role(call, rule, False, {})
    if not turns and not unread:
        return [], set()
    argument = refusal["argument"]
    passed = {argument: call.written(argument)}
    if sdk_argument := refusal.get("sdk_argument"):
        passed[sdk_argument] = call.written(sdk_argument)
    if set(passed.values()) == {"absent"}:
        return [], set()
    unread |= {
        name.partition(".")[0] for name, how in passed.items() if how == "unread"
    }
    if not {"written", "built"} & set(passed.values()):
        return [], unread
    wording = {
        "message": f"The model rejects a prefill sent with {argument}.",
        "fix": f"End with a user turn, or remove {argument}.",
    }
    certain = passed[argument] == "written"
    return [
        (where, effect if certain else "may_break", wording) for where, effect in turns
    ], unread


def _item(call: Call, node: ast.expr, key: str) -> tuple[ast.expr | None, bool]:
    """The value `{...}` or `dict(...)` writes under `key`; may it differ?"""
    outer = call.scope.resolve(node)
    keywords = getattr(outer.node, "keywords", ())
    found: dict[Any, ast.expr] = {k.arg: k.value for k in keywords}  # `**` is None
    if isinstance(outer.node, ast.Dict):
        keys = [k.value if type(k) is ast.Constant else None for k in outer.node.keys]
        found = dict(zip(keys, outer.node.values, strict=False))
    if key not in found:
        return None, outer.changed
    inner = call.scope.resolve(found[key])
    return inner.node, outer.changed or inner.changed or None in found


def _last_text(call: Call, name: str) -> tuple[str, bool]:
    """What the last written turn ends with, and whether that may differ."""
    messages = call.arguments[name].node
    # `last_role` already found a non-empty list.
    node, changed = _item(call, messages.elts[-1], "content")  # type: ignore[attr-defined]
    if isinstance(node, ast.List | ast.Tuple):
        node, changed = _item(call, node.elts[-1], "text")
    if isinstance(node, ast.JoinedStr) and node.values:
        node = node.values[-1]
    value = node.value if isinstance(node, ast.Constant) else None
    return value if isinstance(value, str) else "", changed


def _blank_turn(call: Call, rule: dict[str, Any]) -> _Conditional:
    """A prefill the model takes whose written text ends in whitespace."""
    name = rule["arguments"][0]
    role, changed = call.last_role(name)
    if role not in rule["roles"] or not call.writes_last_turn(name):
        return [], set()
    text, text_changed = _last_text(call, name)
    if not text.endswith(_BLANKS):
        return [], set()
    wording = {
        "message": "The API rejects a prefill that ends in whitespace.",
        "fix": "Remove the whitespace at the end of the last message.",
    }
    unsure = changed or text_changed
    effect = "may_break" if unsure else "breaks"
    return [(name, effect, wording)], {name} if unsure else set()


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _missing_argument(
    argument: str, limits: dict[str, Any], changed: bool
) -> _Conditional:
    if argument != _REQUIRED_NUMBER:
        return [], set()
    wording = {
        "message": f"The API requires {argument} here.",
        "fix": f"Set {argument} to {limits['minimum']} or more.",
    }
    effect = "may_break" if changed else "breaks"
    return [(argument, effect, wording)], {
        argument.partition(".")[0]
    } if changed else set()


def _outside_limits(
    call: Call, rule: dict[str, Any], limits: dict[str, Any]
) -> _Conditional:
    """A number under its minimum, which is refused, or not below another
    argument. A beta header the scan cannot see may allow that, unless the
    entry says `below_certain`."""
    path, argument, below = rule["arguments"][0], limits["argument"], limits["below"]
    value, changed = call.read(path)
    if value not in limits["accepted"]:
        return [], set()
    number, number_changed = call.read(argument)
    root = argument.partition(".")[0]
    if number is ABSENT and not number_changed:
        return _missing_argument(argument, limits, changed)
    changed = changed or number_changed
    if not _number(number):
        return [], {root}
    unread = {root} if changed else set()
    if number < limits["minimum"]:
        wording = {
            "message": f"The model rejects {argument} under {limits['minimum']}.",
            "fix": f"Set {argument} to {limits['minimum']} or more.",
        }
        return [(argument, "may_break" if changed else "breaks", wording)], unread
    cap, cap_changed = call.read(below)
    if cap is not ABSENT and (cap_changed or not _number(cap)):
        unread.add(below)
    if not _number(cap) or number < cap:
        return [], unread
    certain = limits.get("below_certain", False)
    unless = "" if certain else ", unless interleaved thinking allows it"
    wording = {
        "message": f"The model rejects {argument} not below {below}{unless}.",
        "fix": f"Set {argument} below {below}.",
    }
    effect = "breaks" if certain and not (changed or cap_changed) else "may_break"
    return [(argument, effect, wording)], unread


def _conditions(
    call: Call, rule: dict[str, Any], entry: dict[str, Any]
) -> Iterable[tuple[_Conditional, str]]:
    """What each condition of an entry finds, with the page that states it."""
    if (
        rule["match"] == "argument_values"
        and rule["arguments"][0] == "thinking.type"
        and call.read("thinking.type") == (ABSENT, False)
        and call.read(_REQUIRED_NUMBER)[0] is not ABSENT
    ):
        wording = {
            "message": "The API requires thinking.type when a thinking budget is set.",
            "fix": "Choose a supported thinking type or remove the thinking argument.",
        }
        yield ([("thinking.type", "breaks", wording)], set()), entry["source_url"]
    if rule["match"] == "last_message_role" and entry["accepts"]:
        yield _blank_turn(call, rule), entry["source_url"]
    if refusal := entry.get("refused_with"):
        refused = (
            _refused_turn if rule["match"] == "last_message_role" else _refused_value
        )
        yield refused(call, rule, refusal), refusal["source_url"]
    if limits := entry.get("limits"):
        # The entry's page states that the number is required, the limits' its bounds.
        missing = call.read(limits["argument"]) == (ABSENT, False)
        url = entry["source_url"] if missing else limits["source_url"]
        yield _outside_limits(call, rule, limits), url


def finding(name: str, rule: dict[str, Any], effect: str, where: str) -> dict[str, Any]:
    return {
        "rule": name,
        "effect": effect,
        "field": where,
        "message": rule["message"],
        "fix": rule["fix"],
    }


def rule_findings(
    call: Call, row: dict[str, Any], source: str
) -> tuple[list[dict[str, Any]], set[str]]:
    findings: list[dict[str, Any]] = []
    unread: set[str] = set()
    for (provider, api, name), rule in call_rules().items():
        if (provider, api) != (call.provider, call.api):
            continue
        entry = row.get(name)
        if entry is None:
            unread.add(name)  # a rule the row does not name is not accepted
            continue
        found, missed = _MATCH[rule["match"]](call, rule, entry["accepts"], row)
        unread |= missed
        hits = [
            (finding(name, rule, effect, where), entry["source_url"])
            for where, effect in found
        ]
        for (conditional, missed), url in _conditions(call, rule, entry):
            unread |= missed
            hits += [
                (finding(name, wording, effect, where), url)
                for where, effect, wording in conditional
            ]
        findings.extend(
            {**item, "source_url": url, "as_of": row["as_of"], "data_source": source}
            for item, url in hits
        )
    return findings, unread


def downgrade_unconfirmed_breaks(
    findings: Iterable[dict[str, Any]], alone: list[dict[str, Any]]
) -> None:
    """A value no longer read must not make a call fail: what breaks has to break
    as the file alone reads it too. An unread `extra_body` would otherwise leave
    the argument it replaces to be judged."""
    broke = {(f["rule"], f["field"]) for f in alone if f["effect"] == "breaks"}
    for item in findings:
        if item["effect"] == "breaks" and (item["rule"], item["field"]) not in broke:
            item["effect"] = "may_break"


def may_be_lifted(call: Call, where: str) -> bool:
    """Whether unreadable arguments may add an argument a finding depends on."""
    names = (path.partition(".")[0] for path in where.split(", "))
    return call.unread and any(name not in call.arguments for name in names)
