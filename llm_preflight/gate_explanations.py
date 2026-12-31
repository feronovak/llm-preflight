"""Explain gate outcomes and format commands for the requested selection."""

from __future__ import annotations

import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from . import reporting
from .decision import selection_flags
from .record_format import RECORD_SUFFIX, SIGNATURE_NOTE, is_sha256
from .redaction import redact_secrets
from .retirements import snapshot_summary
from .scan.files import display_path

_ATTEST_NEXT = "llm-preflight attest results/<new>.json   (CI does this for you)"


@dataclass(frozen=True)
class GateRequest:
    """What a gate asks of a record, once it can decide."""

    config: str
    current: Mapping[str, Any]
    required: Mapping[str, Any]
    repository: Mapping[str, str]
    record_paths: Sequence[Path]
    today: date
    max_age_days: int


def prompt_reason(change: tuple[str, str | None] | None) -> str:
    kind, name = change or ("", None)
    return {
        "unrecorded": "does not record the request options of its prompts",
        "text": f"the text of prompt {name} changed",
        "request": f"the request options of prompt {name} changed",
        "both": f"the text and the request options of prompt {name} changed",
        "added": f"did not check prompt {name}",
        "removed": f"checked prompt {name}, which is no longer sent",
    }.get(kind, "")


def explain_gate(
    code: str, newest: dict[str, Any] | None, asked: GateRequest
) -> tuple[str, list[str]]:
    """The why and the numbered next steps for a gate decision."""
    if code == "no_record" or newest is None:
        searched = ", ".join(display_path(path) for path in asked.record_paths)
        return f"No preflight record was found in {searched}.", _fresh_check(asked)
    return _EXPLAINERS.get(code, _explain_local_record)(newest, asked)


def run_arguments(config: str, required: Mapping[str, Any]) -> str:
    return " ".join([quote(config), *selection_flags(required)])


def _fresh_check(asked: GateRequest) -> list[str]:
    run = run_arguments(asked.config, asked.required)
    return [
        f"llm-preflight {run} --dry-run   (free: plan and cost)",
        "approve the plan, then run the bounded check",
        _ATTEST_NEXT,
    ]


def _latest(newest: Mapping[str, Any]) -> str:
    return f"The latest record for this contract ({describe_record(newest)})"


def _rerun_gate(asked: GateRequest) -> str:
    run = run_arguments(asked.config, asked.required)
    return f"llm-preflight gate {run} --records DIR"


def _explain_fresh_pass(
    newest: dict[str, Any], asked: GateRequest
) -> tuple[str, list[str]]:
    return (
        (
            f"Run {newest['run_id']} on {newest['repository']} passed this "
            f"contract, its prompts and its routes on {newest['checked_at'][:10]} "
            f"({describe_age(newest['age_days'])}); it stays fresh until "
            f"{newest['valid_until']}. "
            + "".join(
                f"{reporting.describe_route(route)}. " for route in newest["routes"]
            )
            + f"The signature is {SIGNATURE_NOTE}."
        ),
        [],
    )


def _explain_foreign_record(
    newest: dict[str, Any], asked: GateRequest
) -> tuple[str, list[str]]:
    return (
        (
            f"The latest record ({describe_record(newest)}) comes from "
            f"{newest['repository']} on {newest['server_url']}, not "
            f"{asked.repository['repository']} on {asked.repository['serverUrl']}. "
            "A record from another repository proves nothing about this one."
        ),
        [
            "run the bounded check in this repository's CI",
            _ATTEST_NEXT,
            f"download that run's record, then rerun: {_rerun_gate(asked)}",
        ],
    )


def _explain_selection_changed(
    newest: dict[str, Any], asked: GateRequest
) -> tuple[str, list[str]]:
    requires = describe_selection(asked.required)
    fresh_check = _fresh_check(asked)
    if newest["selection"] is None:
        return (
            (
                f"{_latest(newest)} does not record which selection it ran (it was "
                "attested from a result written before 2.22.0), so it cannot "
                f"show that it ran what this gate requires: {requires}."
            ),
            fresh_check,
        )
    ran = describe_selection(newest["selection"])
    if not is_sha256(newest.get("selection_sha256")):
        # The gate compares the hash of the raw selection, not the redacted names.
        return (
            (
                f"{_latest(newest)} recorded {ran}, but does not carry the hash of its "
                "raw selection, so it cannot show that it ran what this gate "
                f"requires: {requires}. Re-run and attest with llm-preflight "
                "2.22.0 or later."
            ),
            fresh_check,
        )
    if ran != requires and ran == describe_selection(redact_secrets(asked.required)):
        return (
            (
                f"The latest record ({describe_record(newest)}) and this gate have "
                "different selections. Their names look the same when masked."
            ),
            fresh_check,
        )
    if ran != requires:
        return (
            (
                f"The latest record ({describe_record(newest)}) ran "
                f"{selection_with_depth(newest['selection'])}; "
                f"this gate requires {selection_with_depth(asked.required)}."
            ),
            [
                *fresh_check,
                f"if CI runs {ran} on purpose, give the gate the same selection",
            ],
        )
    if newest["selection"].get("repetitions") != asked.required.get("repetitions"):
        # Same flags, so the config now sends each prompt more or fewer times.
        return (
            (
                f"The latest record ({describe_record(newest)}) ran {ran} with "
                f"{reporting.counted(newest['selection']['repetitions'], 'repetition')} "
                f"per prompt; {asked.config} now asks for "
                f"{asked.required['repetitions']} under the same selection."
            ),
            fresh_check,
        )
    return (
        (
            f"The latest record ({describe_record(newest)}) recorded {ran}, but that "
            "is not the selection this gate requires."
        ),
        fresh_check,
    )


def _explain_contract_changed(
    newest: dict[str, Any], asked: GateRequest
) -> tuple[str, list[str]]:
    return (
        (
            f"{asked.config} changed (contract {_short(newest['contract_sha256'])} → "
            f"{_short(asked.current['contract_sha256'])}). The latest record "
            f"({describe_record(newest)}) checked a different contract."
        ),
        _fresh_check(asked),
    )


def _explain_routes_changed(
    newest: dict[str, Any], asked: GateRequest
) -> tuple[str, list[str]]:
    return (
        (
            f"The routes in {asked.config} changed (routes "
            f"{_short(newest['routes_sha256'])} → "
            f"{_short(asked.current['routes_sha256'])}). The latest record "
            f"({describe_record(newest)}) checked different routes."
        ),
        _fresh_check(asked),
    )


def _explain_prompt_changed(
    newest: dict[str, Any], asked: GateRequest
) -> tuple[str, list[str]]:
    kind, name = newest["_prompt_change"]
    prompt = f"prompt {name}"
    described = describe_record(newest)
    whys = {
        "unrecorded": (
            f"{_latest(newest)} does not record the request options its prompts were "
            "sent with (it was attested from a result written before "
            "2.22.0), so it cannot show that it checked the current prompts."
        ),
        "text": f"The text of {prompt} changed since the latest record "
        f"({described}) checked it.",
        "request": (
            f"The request options of {prompt} changed since the latest record "
            f"({described}) checked it: its system prompt, temperature, token "
            "limit, presets, provider options or images."
        ),
        "both": f"The text and the request options of {prompt} changed since "
        f"the latest record ({described}) checked it.",
        "added": f"{asked.config} now sends {prompt}, which the latest record "
        f"({described}) did not check.",
        "removed": f"The latest record ({described}) checked {prompt}, which "
        "is no longer sent.",
    }
    return whys[kind], _fresh_check(asked)


def _explain_stale(newest: dict[str, Any], asked: GateRequest) -> tuple[str, list[str]]:
    return (
        (
            f"{_latest(newest)} is older than the {asked.max_age_days} days allowed; "
            f"it was fresh until {newest['valid_until']}."
        ),
        _fresh_check(asked),
    )


def _explain_superseded(
    newest: dict[str, Any], asked: GateRequest
) -> tuple[str, list[str]]:
    retired = ", ".join(
        f"{route['provider']}:{route['model']} "
        + (
            f"(retired on {route['retirement_date']})"
            if route["retirement_date"]
            else "(listed as retired)"
        )
        for route in newest["retired_routes"]
    )
    run = run_arguments(asked.config, asked.required)
    return (
        (
            f"{_latest(newest)} checked {retired}, per this verifier's retirement "
            f"snapshot of {snapshot_summary()['newest_as_of']}."
        ),
        [
            (
                f"llm-preflight {run} --dry-run   "
                "(free: retirement verdict, replacement and cost)"
            ),
            (
                "move each retired route to a current model, approve the "
                "plan, then run the bounded check"
            ),
            _ATTEST_NEXT,
        ],
    )


def _explain_failed_record(
    newest: dict[str, Any], asked: GateRequest
) -> tuple[str, list[str]]:
    tests = newest["tests"]
    return (
        (
            f"{_latest(newest)} is FAILED: {tests['failed']} of {sum(tests.values())} "
            "tests failed."
        ),
        [
            f"llm-preflight verify {quote(newest['path'])}   (free: the failed tests)",
            (
                "fix the contract or the route, approve a fresh plan, then run "
                "the bounded check"
            ),
            _ATTEST_NEXT,
        ],
    )


def explain_inconclusive_record(
    newest: dict[str, Any], asked: GateRequest
) -> tuple[str, list[str]]:
    warnings = reporting.counted(newest["blocking_warnings"], "blocking warning")
    return (
        (
            f"{_latest(newest)} is WARNED: the run was inconclusive with {warnings}, "
            "and an inconclusive run never passes the gate."
        ),
        [
            (
                f"llm-preflight verify {quote(newest['path'])}   "
                "(free: the blocking warnings)"
            ),
            (
                "resolve each blocking warning, approve a fresh plan, then run "
                "the bounded check"
            ),
            _ATTEST_NEXT,
        ],
    )


def _explain_inconsistent_record(
    newest: dict[str, Any], asked: GateRequest
) -> tuple[str, list[str]]:
    record = newest["path"]
    return (
        f"{record} fails its integrity check: {newest['reason']}.",
        [
            (f"llm-preflight verify {quote(record)}   (free: every integrity problem)"),
            (
                "discard the record; attest the saved result again or run a "
                "fresh bounded check"
            ),
            _ATTEST_NEXT,
        ],
    )


def _explain_committed_record(
    newest: dict[str, Any], asked: GateRequest
) -> tuple[str, list[str]]:
    record = newest["path"]
    return (
        (
            f"{record} is tracked by Git. A committed record can be "
            "hand-typed, so the gate never accepts one."
        ),
        [
            f"git rm --cached {quote(record)}",
            f"keep records out of Git: add *{RECORD_SUFFIX} to .gitignore",
            "let CI attest each run and upload the record as an artifact",
        ],
    )


def _explain_local_record(
    newest: dict[str, Any], asked: GateRequest
) -> tuple[str, list[str]]:
    return (
        f"{_latest(newest)} has no CI run identity. A local record never passes the gate.",
        [
            "run the bounded check in CI",
            _ATTEST_NEXT,
            f"download the record, then rerun: {_rerun_gate(asked)}",
        ],
    )


_EXPLAINERS = {
    "fresh_pass": _explain_fresh_pass,
    "foreign_record": _explain_foreign_record,
    "selection_changed": _explain_selection_changed,
    "contract_changed": _explain_contract_changed,
    "routes_changed": _explain_routes_changed,
    "prompt_changed": _explain_prompt_changed,
    "stale": _explain_stale,
    "superseded": _explain_superseded,
    "failed_record": _explain_failed_record,
    "inconclusive_record": explain_inconclusive_record,
    "inconsistent_record": _explain_inconsistent_record,
    "committed_record": _explain_committed_record,
}


def describe_selection(selection: Mapping[str, Any]) -> str:
    return " ".join(selection_flags(selection)) or "a default run"


def selection_with_depth(selection: Mapping[str, Any]) -> str:
    """The selection and how many times it sends each prompt."""
    repetitions = reporting.counted(selection["repetitions"], "repetition")
    return f"{describe_selection(selection)} ({repetitions} per prompt)"


def describe_record(entry: Mapping[str, Any]) -> str:
    run = f"run {entry['run_id']}" if entry.get("run_id") else "a local run"
    if entry.get("age_days") is None:
        return run
    return f"{run}, {describe_age(entry['age_days'])}"


def describe_age(days: int) -> str:
    if days == 0:
        return "checked today"
    return f"{reporting.counted(days, 'day')} old"


def _short(digest: str | None) -> str:
    return f"{(digest or '?')[:8]}…"


def quote(text: str) -> str:
    return shlex.quote(text)
