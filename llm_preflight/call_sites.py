"""Advisory check of SDK calls: what still breaks after a model swap.

`scan.calls` reads the calls; `judge` tests them against the rules and
per-model behaviour of the models data. No model ID is named here, and nothing
imports or runs the scanned code. Anything that cannot be read is listed as not
checked, never as clean.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any, cast

from . import constants, redaction
from .argument_rules import (
    downgrade_unconfirmed_breaks,
    finding,
    may_be_lifted,
    rule_findings,
    starts_with_forced_call,
)
from .model_data import (
    BUNDLED_REQUEST_LISTS,
    active,
    applied,
    behaviour,
    behaviour_models,
    call_rules,
    catalog_id,
    provider_for,
)
from .retirements import DEFAULT_MAX_AGE_DAYS, is_old_row, retirement_verdict
from .scan.calls import ABSENT, Call

if TYPE_CHECKING:
    from .shapes import AuditReference, AuditReport, CallAudit


_KWARGS = "**kwargs"
_BEHAVIOUR_DATA = "behaviour data"
_JUDGED = ("target_model", "target_reason", "result", "findings", "not_checked")
# Reasons of a call judged against one model, which may not be printed.
_OWN_MODEL = "the call's own model"
_REPLACEMENT = "named replacement of a retired or retiring model"
_CHOSEN = "model chosen as the target"
_LEAVING = ", which is "  # before the status of a chosen target that is leaving
_REVIEWED = "; behaviour data reviewed "  # ends the reason of an old row


def _row(provider: str, model: str, today: date) -> tuple[dict[str, Any], str] | None:
    """The model's behaviour row; an alias reads the row its verdict matched."""
    row = behaviour(provider, model)
    if row is None:
        matched = retirement_verdict(provider, model, today).get("matched_id")
        row = behaviour(provider, matched) if matched else None
    return row


def _thinks_by_default(provider: str, model: str, today: date) -> bool | None:
    """Whether a call that omits `thinking` thinks; None when unknown."""
    row = _row(provider, model, today)
    for (owner, _, name), rule in call_rules().items():
        reads = owner == provider and rule["match"] == "reads_first_block"
        if reads and row and name in row[0]:
            return not row[0][name]["accepts"]
    # Some models have no behaviour row; their default is listed.
    key = model_key(provider, model, today)[1]
    for thinks, kind in ((True, "default"), (False, "no_default")):
        if key in BUNDLED_REQUEST_LISTS.get(f"{provider}_{kind}_thinking", []):
            return thinks
    return None


def _turned_on(
    call: Call, model: str, target: str, today: date
) -> tuple[list[dict[str, Any]], set[str]]:
    """A `max_tokens` that may be too low once the target thinks by default."""
    found = _row(call.provider, target, today)
    if found is None:
        return [], set()
    row = found[0]
    for (provider, api, name), rule in call_rules().items():
        wording = rule.get("turned_on")
        if (provider, api) != (call.provider, call.api) or wording is None:
            continue
        cap, cap_changed = call.read(wording["field"])
        thinking, changed = call.read(rule["arguments"][0])
        if (
            name not in row
            or row[name]["accepts"]
            or cap is ABSENT
            or (type(cap) is int and cap == 0 and not cap_changed)  # no reply
            or thinking is not ABSENT
            or changed
            or call.unread  # `thinking` may be in an argument list or body
            or call.unread_fields  # that was read only in part
            or starts_with_forced_call(call, rule, row, thinking)
        ):
            continue
        before = _thinks_by_default(call.provider, model, today)
        if before is None:
            return [], {"model"}
        if before:
            continue
        item = finding(wording["field"], wording, "may_break", wording["field"])
        item |= {key: wording[key] for key in ("source_url", "as_of")}
        overlay = active()  # the layer of the rule, which holds this wording
        added = overlay is not None and (provider, api, name) in overlay.call_rules
        return [item | {"data_source": "overlay" if added else "bundled"}], set()
    return [], set()


def _unread_targets(provider: str, named: dict[str, set[str]]) -> list[str]:
    """What a call with an unreadable model is judged against."""
    return sorted(named.get(provider) or behaviour_models(provider))


# A provider, and the model every call of that provider is judged against.
Chosen = tuple[str, str]


def chosen_model(model: str, today: date, routes: frozenset[str]) -> Chosen:
    """A target model the user chose, with its provider; ValueError when the
    check holds no behaviour row for it. The message does not repeat `model`.

    The ID is returned lower case and without a route, the form a report may
    offer as a call's new ID.
    """
    providers = sorted({provider for provider, _, _ in call_rules()})
    named = provider_for(model)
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


@dataclass(frozen=True)
class _Context:
    """What every call of one audit is judged with, and what may be printed."""

    today: date
    named: dict[str, set[str]]  # the models the scan names, by provider
    listed: frozenset[str]  # the IDs that may be printed, case-folded
    routes: frozenset[str]  # the words that may stand before one
    chosen: Chosen | None

    def printable(self, provider: str, model: str | None) -> str | None:
        """Only a model the tables or the overlay know is ever printed, with
        nothing but known route words before it."""
        if model is None:
            return None
        *route, name = model.split("/")
        if not all(word.casefold() in self.routes for word in route):
            return None
        if name.casefold() in self.listed:
            return model
        status = retirement_verdict(provider, model, self.today)["status"]
        return None if status == "unknown" else model


_Findings = dict[tuple[str, str], dict[str, Any]]  # by rule and field


@dataclass
class _Judged:
    """What judging a call against its targets gives."""

    findings: _Findings
    unread: set[str]
    old_rows: list[str]  # review dates
    no_row: str | None = None  # the reason, when a target has no behaviour row


def _unread(call: Call, model_unread: bool, targets: list[str]) -> set[str]:
    """What of a call is unread before any rule is tried."""
    unread = set(call.unread_fields)
    unread |= {_KWARGS} if call.unread else set()
    return unread | ({"model"} if model_unread or not targets else set())


def _keep_certain(
    findings: _Findings, found: list[dict[str, Any]], call: Call, uncertain: bool
) -> None:
    """Add what one target shows, keeping the certain one of two."""
    for item in found:
        if uncertain or may_be_lifted(call, item["field"]):
            item["effect"] = "may_break"
        key = (item["rule"], item["field"])
        kept = findings.setdefault(key, item)
        if item["effect"] == "breaks" != kept["effect"]:
            findings[key] = item


def _judge(
    call: Call,
    model: str | None,
    targets: list[str],
    is_chosen: bool,
    context: _Context,
) -> _Judged:
    """Test the call against the behaviour row of each target."""
    model_unread = model is None or call.changed("model")
    judged = _Judged({}, _unread(call, model_unread, targets), [])
    # With no model here or in the scan, only what every listed model shows holds.
    shared_only = (
        model is None and not is_chosen and not context.named.get(call.provider)
    )
    shared: set[tuple[str, str]] | None = None
    # An `extra_body` not read in full can replace any argument written out.
    # Unreadable arguments may hold one, unless the call writes its own.
    hidden_body = call.unread and not call.body_read
    uncertain = model_unread or hidden_body or bool(call.unread_fields)
    for target in targets:
        row = _row(call.provider, target, context.today)
        if row is None:
            judged.unread.add("model")
            shown = context.printable(call.provider, target)
            judged.no_row = f"no behaviour row for {shown or 'this model'}"
            continue
        reviewed = row[0]["as_of"]
        if is_old_row(reviewed, context.today):
            judged.old_rows.append(reviewed)
        found, missed = rule_findings(call, *row)
        judged.unread |= missed
        if model is not None and not model_unread:
            added, missed = _turned_on(call, model, target, context.today)
            found += added
            judged.unread |= missed
        keys = {(item["rule"], item["field"]) for item in found}
        shared = keys if shared is None else shared & keys
        _keep_certain(judged.findings, found, call, uncertain)
    if shared_only:
        judged.findings = {
            k: v for k, v in judged.findings.items() if k in (shared or ())
        }
    return judged


def _target_model(
    call: Call,
    model: str | None,
    targets: list[str],
    is_chosen: bool,
    context: _Context,
) -> str | None:
    """The ID the report offers as the call's new one, before it is printed."""
    if not targets or (model is None and not is_chosen):
        return None
    # A chosen target may spell the call's own model another way: no new ID then.
    if (
        is_chosen
        and model is not None
        and model_key(call.provider, model, context.today)
        == model_key(call.provider, targets[0], context.today)
        and context.printable(call.provider, model)
    ):
        return model
    return targets[0]


def _result(findings: _Findings, unsure: bool, swapped: bool) -> str:
    if any(item["effect"] == "breaks" for item in findings.values()):
        return "still_breaks"
    if findings or unsure:
        return "needs_review"
    return "swap_only" if swapped else "ok"


def _site(call: Call, context: _Context) -> dict[str, Any]:
    model = call.literal("model")
    targets, reason = _targets(
        call, model, context.today, context.named, context.chosen
    )
    is_chosen = reason == _CHOSEN
    leaving = _leaving(call.provider, targets[0], context.today) if is_chosen else ""
    reason += leaving
    judged = _judge(call, model, targets, is_chosen, context)
    findings, unread = judged.findings, judged.unread
    reason = judged.no_row or reason
    if call.first:  # judged whole: it may have named another model
        downgrade_unconfirmed_breaks(
            findings.values(), _site(call.first, context)["findings"]
        )
    if judged.old_rows:  # an old row may miss a break, so it never clears a call
        unread.add(_BEHAVIOUR_DATA)
        reason += f"{_REVIEWED}{min(judged.old_rows)}"
    target_model = _target_model(call, model, targets, is_chosen, context)
    result = _result(findings, bool(unread or leaving), target_model != model)
    return {
        "path": call.path,
        "line": call.line,
        "provider": call.provider,
        "model": context.printable(call.provider, model),
        "target_model": context.printable(call.provider, target_model),
        "target_reason": reason,
        "result": result,
        "findings": list(findings.values()),
        "not_checked": sorted(unread),
    }


def _compared(call: Call, context: _Context) -> dict[str, Any]:
    """One call site. `bundled` holds what the bundle alone says of a call that
    then still breaks and that a models data file cleared."""
    site = _site(call, context)
    if active() and site["result"] != "still_breaks":
        with applied(None):
            bundled = _site(call, context)
        if bundled["result"] == "still_breaks":
            site["bundled"] = {key: bundled[key] for key in _JUDGED}
    return site


def named_models(references: list[AuditReference], today: date) -> dict[str, set[str]]:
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
            model = own if own and _row(cast("str", provider), own, today) else None
        if model:
            # A provider no table knows finds no row above.
            named.setdefault(cast("str", provider), set()).add(model)
    return named


def judge(
    calls: list[Call],
    references: list[AuditReference],
    today: date,
    listed: frozenset[str],
    files_not_parsed: int,
    routes: frozenset[str],
    chosen: Chosen | None = None,
) -> CallAudit:
    """The `call_sites` and `call_summary` of one audit.

    `references` supply the models a call with an unreadable model is judged
    against. `chosen` replaces every other target of its provider's calls.
    """
    named = named_models(references, today)
    overlay = active()
    if overlay:
        listed |= {model.casefold() for _, model in overlay.behaviours}
    context = _Context(today, named, listed, routes, chosen)
    sites = [_compared(call, context) for call in calls]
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
    return provider, str(matched or catalog_id(model)).casefold()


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
        for site, call in zip(sites, calls, strict=False)
        if _own_key(site, call, today) in models
    ]


# Where a file names a model: (path, line, `model_key` name).
Place = tuple[str, int, str]


def uncovered(
    places: list[Place],
    audit: AuditReport,
    calls: list[Call],
    listed: list[dict[str, Any]],
    today: date,
) -> int:
    """How many places no listed call takes its model from."""
    shown = {id(site) for site in listed}
    covered = {
        (call.path, call.model_line(), key[1])
        for site, call in zip(audit["call_sites"], calls, strict=False)
        if id(site) in shown and (key := _own_key(site, call, today))
    }
    return sum(place not in covered for place in places)


def unplaced_note(
    audit: AuditReport,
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
        missed.append(
            f"{files} {noun} that could not be opened or read as UTF-8 text, or over the size limit"
        )
    if not missed:
        return None
    return (
        f"The call list leaves out {', '.join(missed)}; "
        "check by hand or with llm-preflight --audit-source."
    )


def worst_first(site: dict[str, Any]) -> int:
    """Sorts call sites; one only a models data file cleared counts as breaking."""
    return constants.RESULTS.index(site.get("bundled", site)["result"])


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
        _, marker, status = reason.partition(_LEAVING)
        if marker:  # only a chosen target's reason has one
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
    where = f"{redaction.printable(site['path'])}:{site['line']}"
    lines = [f"  {where} ({redaction.printable(model)}) — {site['result']}"]
    for item in site["findings"]:
        lines.append(
            f"    {item['effect']}: {item['rule']} ({item['field']}): "
            f"{item['message']} {item['fix']}"
        )
        lines.append(f"      {item['source_url']} (checked {item['as_of']})")
    if site["result"] == "needs_review" or site["findings"] or site["not_checked"]:
        lines.append(f"    {redaction.printable(_judged_line(site))}")
    if site["not_checked"]:
        lines.append(f"    Not checked: {', '.join(site['not_checked'])}")
    if "bundled" in site:
        alone = {key: value for key, value in site.items() if key != "bundled"}
        lines += ["  By the bundled data alone:", *text_lines(alone | site["bundled"])]
    return lines


def _judged_line(site: dict[str, Any]) -> str:
    """What a call was judged against, and why."""
    reason, marker, reviewed = str(site["target_reason"]).partition(_REVIEWED)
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
        f"Overlay: {redaction.printable(overlay.label)} holds rules or model behaviour that "
        f"judged {judged} {noun}; without it the result may differ."
    )
