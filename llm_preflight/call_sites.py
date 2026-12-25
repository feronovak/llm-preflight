"""Advisory check of SDK calls: what still breaks after a model swap.

`model_positions` reads the calls; `judge` tests them against the rules and
per-model behaviour of the models data. No model ID is named here, and nothing
imports or runs the scanned code. Anything that cannot be read is listed as not
checked, never as clean.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import date
from pathlib import PurePath
from typing import Any

from . import constants
from .model_data import active, behaviour, behaviour_models, call_rules
from .model_positions import (
    ABSENT,
    NOTHING_OUTSIDE,
    UNKNOWN,
    Call,
    Module,
    Outside,
    imports_sdk,
    outside_changes,
    python_calls,
)
from .retirements import DEFAULT_MAX_AGE_DAYS, retirement_verdict

_KWARGS = "**kwargs"
# A number the API requires beside the values its limits apply to.
_REQUIRED_NUMBER = "thinking.budget_tokens"
_BLANKS = (" ", "\t", "\n", "\r")  # what a prefill may not end with
_BEHAVIOUR_DATA = "behaviour data"
# Reasons of a call judged against one model, which may not be printed.
_OWN_MODEL = "the call's own model"
_REPLACEMENT = "named replacement of a retired or retiring model"
_CHOSEN = "model chosen as the target"
_LEAVING = ", which is "  # before the status of a chosen target that is leaving
_REVIEWED = "; behaviour data reviewed "  # ends the reason of an old row
# Arguments other SDKs' `messages.create` takes and Anthropic's does not.
_OTHER_SDKS = frozenset({"body", "from_", "thread_id", "to"})


def read_calls(
    text: str,
    path: str,
    provider_of: Callable[[str], str | None],
    outside: Outside = NOTHING_OUTSIDE,
) -> list[Call] | None:
    """The calls of one Python file to judge; None when it does not parse.

    A call counts when its file imports the SDK module, when its literal model
    belongs to the SDK's provider, or when it passes `max_tokens` and a model
    that cannot be read. A call with unreadable arguments that meets none of
    these is marked `needs_evidence` (see `with_evidence`).
    """
    calls = python_calls(text)
    if calls is None:
        return None
    again = calls
    if outside != NOTHING_OUTSIDE:
        # Paired by position: the file alone decides which calls count.
        reread = python_calls(text, outside) or calls
        again = [replace(new, first=old) for old, new in zip(calls, reread)]
    found = []
    for old, new in zip(calls, again):
        if _counts(old, provider_of):
            found.append(replace(new, path=path))
        elif _may_count(old):
            found.append(replace(new, path=path, needs_evidence=True))
    return found


def _counts(call: Call, provider_of: Callable[[str], str | None]) -> bool:
    """Whether a call counts on what its own file shows."""
    if "model" not in call.arguments and not call.unread:
        return False
    return call.imported or _may_be_providers(call, provider_of)


def _may_count(call: Call) -> bool:
    """Whether unreadable arguments may hide a call to the provider."""
    return (
        call.unread
        and not call.imported
        and call.literal("model") is None
        and not call.via_threads
        and not _OTHER_SDKS & call.arguments.keys()
    )


def with_evidence(
    calls: list[Call], references: list[dict[str, Any]], sources: Iterable[str]
) -> list[Call]:
    """The calls, without those marked `needs_evidence` for a provider that no
    scanned file imports or names a model of.

    `sources` are the texts of the scanned Python files.
    """
    pending = {call.provider for call in calls if call.needs_evidence}
    if not pending:
        return calls
    used = {item["provider"] for item in references}
    texts = list(sources)
    used |= {
        provider
        for provider in pending - used
        if any(imports_sdk(text, provider) for text in texts)
    }
    return [call for call in calls if not call.needs_evidence or call.provider in used]


def changed_outside(
    calls: list[Call], sources: dict[str, str], root: str
) -> dict[str, Outside]:
    """By path, the module constants of `calls` that a scanned file changes.

    `sources` are the scanned Python files, and `root` the scanned directory's name.
    """
    wanted: dict[str, set[str]] = {}
    for call in calls:
        if call.scope.constants:
            wanted.setdefault(call.path, set()).update(call.scope.constants)
    if not wanted:
        return {}
    modules = {path: _module(path, root) for path in sources}
    by_name: dict[str, list[str]] = {}
    for path, module in modules.items():
        by_name.setdefault(module[-1], []).append(path)
    spelled = [_spells(path, modules[path], names) for path, names in wanted.items()]
    stems = {modules[path][-1] for path in wanted}
    known = set(modules.values()) - {(root,)}  # the scanned directory itself
    found: dict[str, dict[str, set[str]]] = {}
    for path, text in sources.items():
        if not any(spells(text) for spells in spelled):
            continue
        init = ("__init__",) if _is_package(path) else ()
        changes = set(outside_changes(text, modules[path] + init, root, stems))
        for module, name, kind in changes:
            for target in _named(module, path, modules, by_name, known):
                if target in wanted and name in wanted[target] | {"*"}:
                    found.setdefault(target, {}).setdefault(kind, set()).add(name)
    return {
        path: Outside(**{kind: frozenset(names) for kind, names in kinds.items()})
        for path, kinds in found.items()
    }


def _is_package(path: str) -> bool:
    return PurePath(path).stem == "__init__"


def _module(path: str, root: str) -> Module:
    """A file's dotted name below the scanned root; a package is its directory."""
    file = PurePath(path)
    parts = (*file.parent.parts, file.stem)  # `with_suffix` rejects `..py`
    return (parts[:-1] if _is_package(path) else parts) or (root,)


def _spells(path: str, module: Module, names: set[str]) -> Callable[[str], bool]:
    """Whether a text can name the module and one of its constants at all.

    A cheap test that spares parsing every file a second time.
    """
    words = sorted({*names, "setattr", "delattr"})
    constant = re.compile(rf"\b(?:{'|'.join(map(re.escape, words))})\b")

    def changes(text: str) -> bool:
        return any(w in text for w in words) and bool(constant.search(text))

    if _is_package(path):  # `from . import NAME` does not spell the package
        return changes
    last = module[-1]
    stem = re.compile(rf"\b{re.escape(last)}\b")
    # The plain search first: it is far cheaper over many files.
    return lambda text: last in text and bool(stem.search(text)) and changes(text)


def _named(
    module: Module,
    importer: str,
    modules: dict[str, Module],
    by_name: dict[str, list[str]],
    known: set[Module],
) -> list[str]:
    """The files an import in `importer` can mean.

    A module beside the importer comes first, with any of the same name in a
    directory above it: which one is meant depends on where Python is started.
    Then every file whose path ends in the whole name. Last, a file whose whole
    path ends the name, as with `app.py` scanned inside `pkg`, unless the part
    before it is a scanned module, which then holds the name itself.
    """
    here: Module | None = PurePath(importer).parent.parts
    if not module[0]:  # relative to a package named at run time
        module, here = module[1:], None
    paths = by_name.get(module[-1], [])
    if here is not None and any(modules[p] == here + module for p in paths):
        above = {here[:depth] + module for depth in range(len(here) + 1)}
        return [p for p in paths if modules[p] in above]
    if fits := [p for p in paths if modules[p][-len(module) :] == module]:
        return fits
    for size in range(len(module) - 1, 0, -1):
        if fits := [p for p in paths if modules[p] == module[-size:]]:
            before = module[:-size]
            holds = before in known or (here is not None and here + before in known)
            return [] if holds else fits
    return []


def _may_be_providers(call: Call, provider_of: Callable[[str], str | None]) -> bool:
    """Without the import: the provider's literal model, or an unreadable one
    in a call that passes `max_tokens`, which the SDK requires."""
    model = call.literal("model")
    if model is None:
        return "model" in call.arguments and "max_tokens" in call.arguments
    return provider_of(model) == call.provider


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
        for name, (value, changed) in zip(names, read)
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


def _starts_with_forced_call(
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
        or _starts_with_forced_call(call, rule, row, thinking)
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
        found = dict(zip(keys, outer.node.values))
    if key not in found:
        return None, outer.changed
    inner = call.scope.resolve(found[key])
    return inner.node, outer.changed or inner.changed or None in found


def _last_text(call: Call, name: str) -> tuple[str, bool]:
    """What the last written turn ends with, and whether that may differ."""
    messages = call.arguments[name].node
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
        if argument != _REQUIRED_NUMBER:
            return [], set()
        wording = {
            "message": f"The API requires {argument} here.",
            "fix": f"Set {argument} to {limits['minimum']} or more.",
        }
        effect = "may_break" if changed else "breaks"
        return [(argument, effect, wording)], {root} if changed else set()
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


def _finding(
    name: str, rule: dict[str, Any], effect: str, where: str
) -> dict[str, Any]:
    return {
        "rule": name,
        "effect": effect,
        "field": where,
        "message": rule["message"],
        "fix": rule["fix"],
    }


def _findings(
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
            (_finding(name, rule, effect, where), entry["source_url"])
            for where, effect in found
        ]
        for (conditional, missed), url in _conditions(call, rule, entry):
            unread |= missed
            hits += [
                (_finding(name, wording, effect, where), url)
                for where, effect, wording in conditional
            ]
        findings.extend(
            {**item, "source_url": url, "as_of": row["as_of"], "data_source": source}
            for item, url in hits
        )
    return findings, unread


def _add_no_break(
    findings: Iterable[dict[str, Any]], alone: list[dict[str, Any]]
) -> None:
    """A value no longer read must not make a call fail: what breaks has to break
    as the file alone reads it too. An unread `extra_body` would otherwise leave
    the argument it replaces to be judged."""
    broke = {(f["rule"], f["field"]) for f in alone if f["effect"] == "breaks"}
    for item in findings:
        if item["effect"] == "breaks" and (item["rule"], item["field"]) not in broke:
            item["effect"] = "may_break"


def _row(provider: str, model: str, today: date) -> tuple[dict[str, Any], str] | None:
    """The model's behaviour row; an alias reads the row its verdict matched."""
    row = behaviour(provider, model)
    if row is None:
        matched = retirement_verdict(provider, model, today).get("matched_id")
        row = behaviour(provider, matched) if matched else None
    return row


def _unread_targets(provider: str, named: dict[str, set[str]]) -> list[str]:
    """What a call with an unreadable model is judged against."""
    return sorted(named.get(provider) or behaviour_models(provider))


# A provider, and the model every call of that provider is judged against.
Chosen = tuple[str, str]


def chosen_model(
    model: str,
    today: date,
    provider_of: Callable[[str], str | None],
    routes: frozenset[str],
) -> Chosen:
    """A target model the user chose, with its provider; ValueError when the
    check holds no behaviour row for it. The message does not repeat `model`.

    The ID is returned lower case and without a route, the form a report may
    offer as a call's new ID.
    """
    providers = sorted({provider for provider, _, _ in call_rules()})
    named = provider_of(model)
    *route, name = model.split("/")
    if all(word.casefold() in routes for word in route) and (named or not route):
        for provider in providers:
            if named in (None, provider) and _row(provider, model, today):
                return provider, name.casefold()
    known = sorted(name for owner in providers for name in behaviour_models(owner))
    raise ValueError(
        "the target model has no behaviour row, so no call can be judged "
        f"against it; choose one of: {', '.join(known)}"
    )


def _targets(
    call: Call,
    model: str | None,
    today: date,
    named: dict[str, set[str]],
    chosen: Chosen | None = None,
) -> tuple[list[str], str]:
    """The models the call is judged against, and why."""
    if chosen and chosen[0] == call.provider:
        return [chosen[1]], _CHOSEN
    if model is None:
        targets = _unread_targets(call.provider, named)
        if not named.get(call.provider):
            return targets, (
                "model not readable and the scan names no model; "
                "judged against the rules every listed model shares"
            )
        return targets, f"model not readable; judged against {', '.join(targets)}"
    verdict = retirement_verdict(call.provider, model, today)
    if replacement := verdict.get("replacement"):
        return [replacement], _REPLACEMENT
    if verdict["status"] in {"retired", "retiring"}:
        return [], "retired or retiring with no single replacement named"
    return [model], _OWN_MODEL


def _leaving(provider: str, model: str, today: date) -> str:
    """What a reason adds for a chosen target that is retired or retiring: its
    status and date. Empty for any other. Such a target never clears a call."""
    verdict = retirement_verdict(provider, model, today)
    if verdict["status"] not in {"retired", "retiring"}:
        return ""
    day = verdict.get("retirement_date")
    dated = f"retirement date {day}" if day else "no retirement date listed"
    return f"{_LEAVING}{verdict['status']}, {dated}"


def _site(
    call: Call,
    today: date,
    named: dict[str, set[str]],
    listed: frozenset[str],
    routes: frozenset[str],
    chosen: Chosen | None,
) -> dict[str, Any]:
    model = call.literal("model")
    model_unread = model is None or call.changed("model")
    targets, reason = _targets(call, model, today, named, chosen)
    is_chosen = reason == _CHOSEN
    leaving = _leaving(call.provider, targets[0], today) if is_chosen else ""
    reason += leaving
    findings: dict[tuple[str, str], dict[str, Any]] = {}
    # With no model here or in the scan, only what every listed model shows holds.
    shared_only = model is None and not is_chosen and not named.get(call.provider)
    shared: set[tuple[str, str]] | None = None
    unread = set(call.unread_fields)
    unread |= {_KWARGS} if call.unread else set()
    unread |= {"model"} if model_unread or not targets else set()
    # An `extra_body` not read in full, which unreadable arguments may also
    # hold, can replace any argument written out.
    uncertain = model_unread or call.unread or bool(call.unread_fields)
    old_rows: list[str] = []  # review dates
    for target in targets:
        row = _row(call.provider, target, today)
        if row is None:
            unread.add("model")
            shown = _printable(call.provider, target, today, listed, routes)
            reason = f"no behaviour row for {shown or 'this model'}"
            continue
        reviewed = row[0]["as_of"]
        if (today - date.fromisoformat(reviewed)).days > DEFAULT_MAX_AGE_DAYS:
            old_rows.append(reviewed)
        found, missed = _findings(call, *row)
        unread |= missed
        keys = {(item["rule"], item["field"]) for item in found}
        shared = keys if shared is None else shared & keys
        for item in found:
            if uncertain:
                item["effect"] = "may_break"
            key = (item["rule"], item["field"])
            kept = findings.setdefault(key, item)
            if item["effect"] == "breaks" != kept["effect"]:  # the certain one
                findings[key] = item
    if shared_only:
        findings = {k: v for k, v in findings.items() if k in (shared or ())}
    if call.first:  # judged whole: it may have named another model
        alone = _site(call.first, today, named, listed, routes, chosen)
        _add_no_break(findings.values(), alone["findings"])
    if old_rows:  # an old row may miss a break, so it never clears a call
        unread.add(_BEHAVIOUR_DATA)
        reason += f"{_REVIEWED}{min(old_rows)}"
    target_model = None
    if targets and (model is not None or is_chosen):
        target_model = targets[0]
    # A chosen target may spell the call's own model another way: no new ID then.
    if (
        is_chosen
        and model is not None
        and model_key(call.provider, model, today)
        == model_key(call.provider, targets[0], today)
        and _printable(call.provider, model, today, listed, routes)
    ):
        target_model = model
    if any(item["effect"] == "breaks" for item in findings.values()):
        result = "still_breaks"
    elif findings or unread or leaving:
        result = "needs_review"
    else:
        result = "swap_only" if target_model != model else "ok"
    return {
        "path": call.path,
        "line": call.line,
        "provider": call.provider,
        "model": _printable(call.provider, model, today, listed, routes),
        "target_model": _printable(call.provider, target_model, today, listed, routes),
        "target_reason": reason,
        "result": result,
        "findings": list(findings.values()),
        "not_checked": sorted(unread),
    }


def _printable(
    provider: str,
    model: str | None,
    today: date,
    listed: frozenset[str],
    routes: frozenset[str],
) -> str | None:
    """Only a model the tables or the overlay know is ever printed, with nothing
    but known route words before it."""
    if model is None:
        return None
    *route, name = model.split("/")
    if not all(word.casefold() in routes for word in route):
        return None
    if name.casefold() in listed:
        return model
    status = retirement_verdict(provider, model, today)["status"]
    return None if status == "unknown" else model


def named_models(references: list[dict[str, Any]], today: date) -> dict[str, set[str]]:
    """The models a scan names, by provider, to judge an unreadable one against.

    A replaced model stands for its named replacement. Any other counts when it
    is not leaving and has a behaviour row.
    """
    named: dict[str, set[str]] = {}
    for item in references:
        verdict, provider = item["retirement"], item["provider"]
        model = verdict.get("replacement")
        if not model and verdict["status"] not in {"retired", "retiring"}:
            own = item["model"]
            model = own if own and _row(provider, own, today) else None
        if model:
            named.setdefault(provider, set()).add(model)
    return named


def judge(
    calls: list[Call],
    references: list[dict[str, Any]],
    today: date,
    listed: frozenset[str],
    files_not_parsed: int,
    routes: frozenset[str],
    chosen: Chosen | None = None,
) -> dict[str, Any]:
    """The `call_sites` and `call_summary` of one audit.

    `references` supply the models a call with an unreadable model is judged
    against. `chosen` replaces every other target of its provider's calls.
    """
    named = named_models(references, today)
    overlay = active()
    if overlay:
        listed |= {model.casefold() for _, model in overlay.behaviours}
    sites = [_site(call, today, named, listed, routes, chosen) for call in calls]
    results = [site["result"] for site in sites]
    return {
        "call_sites": sites,
        "call_summary": {
            "found": len(sites),
            **{name: results.count(name) for name in constants.RESULTS},
            "files_not_parsed": files_not_parsed,
        },
    }


def model_key(provider: str, model: str, today: date) -> tuple[str, str]:
    """A model under any of the spellings its retirement row answers to."""
    matched = retirement_verdict(provider, model, today).get("matched_id")
    return provider, str(matched or model.rsplit("/", 1)[-1]).casefold()


def _own_key(site: dict[str, Any], call: Call, today: date) -> tuple[str, str] | None:
    """The `model_key` of the model a call writes, also one not printed."""
    model = site["model"] or call.literal("model")
    return model_key(site["provider"], model, today) if model else None


def using(
    sites: list[dict[str, Any]],
    calls: list[Call],
    models: set[tuple[str, str]],
    today: date,
) -> list[dict[str, Any]]:
    """The call sites whose model is one of `models` (`model_key` pairs);
    `calls` are what `sites` were judged from, in that order."""
    return [
        site
        for site, call in zip(sites, calls)
        if _own_key(site, call, today) in models
    ]


# Where a file names a model: (path, line, `model_key` name).
Place = tuple[str, int, str]


def uncovered(
    places: list[Place],
    audit: dict[str, Any],
    calls: list[Call],
    listed: list[dict[str, Any]],
    today: date,
) -> int:
    """How many places no listed call takes its model from."""
    shown = {id(site) for site in listed}
    covered = {
        (call.path, call.model_line(), key[1])
        for site, call in zip(audit["call_sites"], calls)
        if id(site) in shown and (key := _own_key(site, call, today))
    }
    return sum(place not in covered for place in places)


def unplaced_note(
    audit: dict[str, Any],
    calls: list[Call],
    providers: set[str],
    unchecked: int = 0,
) -> str | None:
    """What a list of calls by model cannot hold, so it is never read as clean."""
    unreadable = sum(
        call.provider in providers and call.literal("model") is None for call in calls
    )
    missed = []
    if unchecked:
        noun = "reference" if unchecked == 1 else "references"
        covers = "covers" if unchecked == 1 else "cover"
        missed.append(
            f"{unchecked} {noun} to a replaced model that no listed call {covers} "
            "(only Anthropic Messages calls in Python are checked)"
        )
    if unreadable:
        noun = "call" if unreadable == 1 else "calls"
        missed.append(f"{unreadable} {noun} with a model that cannot be read")
    if files := audit["call_summary"]["files_not_parsed"]:
        noun = "file that does" if files == 1 else "files that do"
        missed.append(f"{files} Python {noun} not parse")
    if files := audit["files_unreadable"]:
        noun = "file or folder" if files == 1 else "files or folders"
        missed.append(f"{files} {noun} that could not be opened or read as UTF-8 text")
    if not missed:
        return None
    return (
        f"The call list leaves out {', '.join(missed)}; "
        "check by hand or with llm-preflight --audit-source."
    )


def _escaped(text: str) -> str:
    """Escape control characters so a path cannot forge report lines."""
    return "".join(
        ch if ch.isprintable() else ch.encode("unicode_escape").decode() for ch in text
    )


def old_data_line(sites: list[dict[str, Any]]) -> str | None:
    """How many calls an old behaviour row kept from being cleared."""
    count = sum(_BEHAVIOUR_DATA in site["not_checked"] for site in sites)
    if not count:
        return None
    noun = "call" if count == 1 else "calls"
    return (
        f"Old behaviour data: {count} {noun} judged on a row reviewed more than "
        f"{DEFAULT_MAX_AGE_DAYS} days ago, so never reported ok or swap_only."
    )


def leaving_target_lines(sites: list[dict[str, Any]]) -> list[str]:
    """One line per chosen target that is retired or retiring, so it shows also
    when none of its calls is listed."""
    calls: dict[str, list[str]] = {}  # status and date to target of each call
    for site in sites:
        reason = site["target_reason"].partition(_REVIEWED)[0]
        chosen, marker, status = reason.partition(_LEAVING)
        if marker and chosen == _CHOSEN:
            calls.setdefault(status, []).append(site["target_model"])
    return [
        f"Target {targets[0]} is {status}: {len(targets)} "
        f"{'call' if len(targets) == 1 else 'calls'} judged against it, "
        "never reported ok or swap_only."
        for status, targets in calls.items()
    ]


def text_lines(site: dict[str, Any]) -> list[str]:
    model = site["model"] or "model not shown"
    target = site["target_model"]
    if target and target != site["model"]:
        model = f"{model} -> {target}"
    where = f"{_escaped(site['path'])}:{site['line']}"
    lines = [f"  {where} ({_escaped(model)}) — {site['result']}"]
    for item in site["findings"]:
        lines.append(
            f"    {item['effect']}: {item['rule']} ({item['field']}): "
            f"{item['message']} {item['fix']}"
        )
        lines.append(f"      {item['source_url']} (checked {item['as_of']})")
    if site["result"] == "needs_review" or site["findings"] or site["not_checked"]:
        lines.append(f"    {_escaped(_judged_line(site))}")
    if site["not_checked"]:
        lines.append(f"    Not checked: {', '.join(site['not_checked'])}")
    return lines


def _judged_line(site: dict[str, Any]) -> str:
    """What a call was judged against, and why."""
    reason, marker, reviewed = site["target_reason"].partition(_REVIEWED)
    return _judged_against(reason, site["target_model"]) + marker + reviewed


def _judged_against(reason: str, target: str | None) -> str:
    if reason.startswith("no behaviour row"):
        return reason[0].upper() + reason[1:]
    why, _, against = reason.partition("; judged against ")
    if against:
        return f"Judged against {against} ({why})"
    if not target and reason in (_OWN_MODEL, _REPLACEMENT):
        target = "a model not shown"
    if target:
        return f"Judged against {target} ({reason})"
    return f"Not judged: {reason}"


def overlay_line(
    sites: list[dict[str, Any]],
    named: dict[str, set[str]],
    today: date,
    calls: list[Call] | None = None,
) -> str | None:
    """Name the models data file whose rules or behaviour rows judged a call.

    `calls` are what `sites` were judged from, in that order; they give the
    models of a call whose names are not printed.
    """
    overlay = active()
    if overlay is None:
        return None
    ruled = {provider for provider, _, _ in overlay.call_rules}
    judged = 0
    for index, site in enumerate(sites):
        provider, target = site["provider"], site["target_model"]
        targets = [target] if target else []
        if not target and calls:
            call = calls[index]
            targets, _ = _targets(call, call.literal("model"), today, named)
        rows = [_row(provider, name, today) for name in targets]
        judged += any(
            row and (row[1] == "overlay" or provider in ruled) for row in rows
        )
    if not judged:
        return None
    noun = "call" if judged == 1 else "calls"
    return (
        f"Overlay: {_escaped(overlay.label)} holds rules or model behaviour that "
        f"judged {judged} {noun}; without it the result may differ."
    )
