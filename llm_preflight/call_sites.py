"""Advisory check of SDK calls: what still breaks after a model swap.

`model_positions` reads the calls; `judge` tests them against the rules and
per-model behaviour of the models data. No model ID is named here, and nothing
imports or runs the scanned code. Anything that cannot be read is listed as not
checked, never as clean.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import date
from typing import Any

from .model_data import active, behaviour, behaviour_models, call_rules
from .model_positions import ABSENT, UNKNOWN, Call, python_calls
from .retirements import retirement_verdict

RESULTS = ("still_breaks", "needs_review", "swap_only", "ok")
_KWARGS = "**kwargs"


def read_calls(
    text: str, path: str, provider_of: Callable[[str], str | None]
) -> list[Call] | None:
    """The calls of one Python file to judge; None when it does not parse.

    A call counts when its file imports the SDK module, when its literal model
    belongs to the SDK's provider, or when it passes a model that cannot be read.
    """
    calls = python_calls(text)
    if calls is None:
        return None
    return [
        replace(call, path=path)
        for call in calls
        if ("model" in call.arguments or call.unread)
        and (call.imported or _may_be_providers(call, provider_of))
    ]


def _may_be_providers(call: Call, provider_of: Callable[[str], str | None]) -> bool:
    """Without the import: a `model` that is the provider's or cannot be read."""
    model = call.literal("model")
    if model is None:
        return "model" in call.arguments
    return provider_of(model) == call.provider


def _is_accepted(value: Any, accepted: list[Any]) -> bool:
    return any(
        value == item and isinstance(value, bool) == isinstance(item, bool)
        for item in accepted
    )


# What one rule finds in one call: (field, effect) pairs and unread fields.
_Outcome = tuple[list[tuple[str, str]], set[str]]


def _unchecked_with(call: Call, rule: dict[str, Any], value: Any) -> set[str]:
    """The arguments of an accepted value sent with one the data cannot answer for."""
    unread: set[str] = set()
    for path, values in rule.get("unchecked_with", {}).get(value, {}).items():
        other, changed = call.read(path)
        if other is UNKNOWN or changed or other in values:
            unread |= {name.partition(".")[0] for name in (path, *rule["arguments"])}
    return unread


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
            unread |= _unchecked_with(call, rule, value)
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
        return [], {name}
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
        findings.extend(
            {
                "rule": name,
                "effect": effect,
                "field": where,
                "message": rule["message"],
                "fix": rule["fix"],
                "source_url": entry["source_url"],
                "as_of": row["as_of"],
                "data_source": source,
            }
            for where, effect in found
        )
    return findings, unread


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


def _targets(
    call: Call, model: str | None, today: date, named: dict[str, set[str]]
) -> tuple[list[str], str]:
    """The models the call is judged against, and why."""
    if model is None:
        targets = _unread_targets(call.provider, named)
        if not named.get(call.provider):
            return targets, (
                "model not readable and the scan names no replacement; "
                "only rules that hold for every listed model ran"
            )
        return targets, f"model not readable; judged against {', '.join(targets)}"
    verdict = retirement_verdict(call.provider, model, today)
    if replacement := verdict.get("replacement"):
        return [replacement], "named replacement of a retired or retiring model"
    if verdict["status"] in {"retired", "retiring"}:
        return [], "retired or retiring with no single replacement named"
    return [model], "the call's own model"


def _site(
    call: Call, today: date, named: dict[str, set[str]], listed: frozenset[str]
) -> dict[str, Any]:
    model = call.literal("model")
    model_unread = model is None or call.changed("model")
    targets, reason = _targets(call, model, today, named)
    findings: dict[tuple[str, str], dict[str, Any]] = {}
    # With no model and no replacement, only what every listed model shows holds.
    shared_only = model is None and not named.get(call.provider)
    shared: set[tuple[str, str]] | None = None
    unread = set(call.unread_fields)
    unread |= {_KWARGS} if call.unread else set()
    unread |= {"model"} if model_unread or not targets else set()
    for target in targets:
        row = _row(call.provider, target, today)
        if row is None:
            unread.add("model")
            shown = _printable(call.provider, target, today, listed)
            reason = f"no behaviour row for {shown or 'this model'}"
            continue
        found, missed = _findings(call, *row)
        unread |= missed
        keys = {(item["rule"], item["field"]) for item in found}
        shared = keys if shared is None else shared & keys
        for item in found:
            if model_unread:
                item["effect"] = "may_break"
            findings.setdefault((item["rule"], item["field"]), item)
    if shared_only:
        findings = {k: v for k, v in findings.items() if k in (shared or ())}
    target_model = targets[0] if model is not None and targets else None
    if any(item["effect"] == "breaks" for item in findings.values()):
        result = "still_breaks"
    elif findings or unread:
        result = "needs_review"
    else:
        result = "swap_only" if target_model != model else "ok"
    return {
        "path": call.path,
        "line": call.line,
        "provider": call.provider,
        "model": _printable(call.provider, model, today, listed),
        "target_model": _printable(call.provider, target_model, today, listed),
        "target_reason": reason,
        "result": result,
        "findings": list(findings.values()),
        "not_checked": sorted(unread),
    }


def _printable(
    provider: str, model: str | None, today: date, listed: frozenset[str]
) -> str | None:
    """Only a model the tables or the overlay know is ever printed."""
    if model is None:
        return None
    if model.rsplit("/", 1)[-1].casefold() in listed:
        return model
    status = retirement_verdict(provider, model, today)["status"]
    return None if status == "unknown" else model


def named_replacements(references: list[dict[str, Any]]) -> dict[str, set[str]]:
    """The replacements a scan names, by provider."""
    named: dict[str, set[str]] = {}
    for item in references:
        if replacement := item["retirement"].get("replacement"):
            named.setdefault(item["provider"], set()).add(replacement)
    return named


def judge(
    calls: list[Call],
    references: list[dict[str, Any]],
    today: date,
    listed: frozenset[str],
    files_not_parsed: int,
) -> dict[str, Any]:
    """The `call_sites` and `call_summary` of one audit.

    `references` supply the replacements a call with an unreadable model is
    judged against.
    """
    named = named_replacements(references)
    overlay = active()
    if overlay:
        listed |= {model.casefold() for _, model in overlay.behaviours}
    sites = [_site(call, today, named, listed) for call in calls]
    results = [site["result"] for site in sites]
    return {
        "call_sites": sites,
        "call_summary": {
            "found": len(sites),
            **{name: results.count(name) for name in RESULTS},
            "files_not_parsed": files_not_parsed,
        },
    }


def model_key(provider: str, model: str, today: date) -> tuple[str, str]:
    """A model under any of the spellings its retirement row answers to."""
    matched = retirement_verdict(provider, model, today).get("matched_id")
    return provider, str(matched or model.rsplit("/", 1)[-1]).casefold()


def using(
    sites: list[dict[str, Any]], models: set[tuple[str, str]], today: date
) -> list[dict[str, Any]]:
    """The call sites whose model is one of `models` (`model_key` pairs)."""
    return [
        site
        for site in sites
        if site["model"] and model_key(site["provider"], site["model"], today) in models
    ]


def unread_models(calls: list[Call]) -> set[tuple[str, int]]:
    """Where a call's model cannot be read, as (path, line)."""
    return {(call.path, call.line) for call in calls if call.literal("model") is None}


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
        (
            call.path,
            call.model_line(),
            model_key(site["provider"], site["model"], today)[1],
        )
        for site, call in zip(audit["call_sites"], calls)
        if id(site) in shown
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
        noun = "file" if files == 1 else "files"
        missed.append(f"{files} {noun} not readable as UTF-8 text")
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


def text_lines(site: dict[str, Any]) -> list[str]:
    model = site["model"] or "model not shown"
    target = site["target_model"]
    if target and target != site["model"]:
        model = f"{model} -> {target}"
    lines = [f"  {_escaped(site['path'])}:{site['line']} ({model}) — {site['result']}"]
    for item in site["findings"]:
        lines.append(
            f"    {item['effect']}: {item['rule']} ({item['field']}): "
            f"{item['message']} {item['fix']}"
        )
        lines.append(f"      {item['source_url']} (checked {item['as_of']})")
    if site["not_checked"]:
        lines.append(
            f"    Not checked: {', '.join(site['not_checked'])} "
            f"({site['target_reason']})"
        )
    return lines


def overlay_line(
    sites: list[dict[str, Any]],
    named: dict[str, set[str]],
    today: date,
    unread: set[tuple[str, int]] | None = None,
) -> str | None:
    """Name the models data file whose rules or behaviour rows judged a call."""
    overlay = active()
    if overlay is None:
        return None
    ruled = {provider for provider, _, _ in overlay.call_rules}
    judged = 0
    for site in sites:
        provider, target = site["provider"], site["target_model"]
        targets = [target] if target else []
        if not target and (site["path"], site["line"]) in (unread or ()):
            targets = _unread_targets(provider, named)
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
