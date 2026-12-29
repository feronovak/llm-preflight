"""Stable, machine-readable benchmark decisions for automation clients."""

from __future__ import annotations

import re
import shlex
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, Any, TypeVar

from .redaction import REDACTED, mask_base_urls, redact_secrets

if TYPE_CHECKING:
    from .shapes import Decision, ModelSummary, Result

_Row = TypeVar("_Row", bound=Mapping[str, Any])
_Other = TypeVar("_Other", bound=Mapping[str, Any])
SCHEMA_VERSION = 1
SAFE_NEXT_COMMAND = "llm-preflight CONFIG --doctor --json"
_SAFE_IDENTIFIER = re.compile(r"[^A-Za-z0-9._:/@+\-]")
_MAX_IDENTIFIER_LENGTH = 120
_FAIL_REASONS = {
    "contract_failure": (
        "One or more requested models failed the configured output contract."
    ),
    "incompatible_catalog_type": (
        "One or more requested models are incompatible with the text smoke adapter."
    ),
    "api_failure": "One or more requested models failed an API request.",
}


def legacy_cost_evidence(result: Result) -> bool:
    """Schema-v1 artifacts without request coverage cannot prove completeness."""
    return result.get("schema_version") == 1 and "cost_coverage" not in result


def result_model_name(model: dict[str, Any]) -> str:
    """The name a result gives a model: its `name` as text, else its model ID."""
    name = model.get("name")
    return str(model.get("model") if name is None else redact_secrets(name))


def paired_by_route(
    rows: Iterable[_Row], others: Iterable[_Other]
) -> Iterator[tuple[_Row, _Other | None]]:
    """Each row with the entry of `others` that shares its route, else None.

    A result's pricing ledger keeps model order, so the n-th row of a provider
    and model belongs to the n-th entry of that provider and model.
    """
    by_route: dict[tuple[Any, Any], list[_Other]] = {}
    for other in others:
        by_route.setdefault(_route(other), []).append(other)
    taken: Counter[tuple[Any, Any]] = Counter()
    for row in rows:
        route = _route(row)
        own = by_route.get(route, [])
        yield row, own[taken[route]] if taken[route] < len(own) else None
        taken[route] += 1


def _route(row: Mapping[str, Any]) -> tuple[Any, Any]:
    return row.get("provider", "openai_compatible"), row.get("model")


def build_decision(result: Result) -> Decision:
    """Return the v1 decision contract without changing the enclosing schema."""
    warnings = _blocking_warnings(result)
    if result.get("cancelled"):
        # Before any failure: requests that were never sent are not failures.
        return {
            "schema_version": SCHEMA_VERSION,
            "state": "inconclusive",
            "reason_code": "run_cancelled",
            "reason": "The run was stopped; run it again for a verdict.",
            "safe_next_command": _safe_next_command(result),
            "blocking_warnings": [
                "The run was stopped, so its evidence is incomplete.",
                *warnings,
            ],
        }
    failure = _failure_kind(result)
    if failure is not None:
        return {
            "schema_version": SCHEMA_VERSION,
            "state": "fail",
            "reason_code": failure,
            "reason": _FAIL_REASONS.get(failure, _FAIL_REASONS["api_failure"]),
            "safe_next_command": _safe_next_command(
                result, contract_failure=failure == "contract_failure"
            ),
            "blocking_warnings": warnings,
        }
    if warnings:
        return {
            "schema_version": SCHEMA_VERSION,
            "state": "inconclusive",
            "reason_code": "degraded_evidence",
            "reason": "Evidence is degraded; resolve blocking warnings before using this result.",
            "safe_next_command": _safe_next_command(result),
            "blocking_warnings": warnings,
        }
    return {
        "schema_version": SCHEMA_VERSION,
        "state": "pass",
        "reason_code": "benchmark_passed",
        "reason": "All requested models passed with complete, uninterrupted evidence.",
        "safe_next_command": _safe_next_command(result),
        "blocking_warnings": [],
    }


def _blocking_warnings(result: Result) -> list[str]:
    models = result.get("models")
    warnings = [] if models else ["No model was tested."]
    if any(has_null_rate(model) for model in models or []):
        warnings.append(
            "A valid output rate is null, so the output contract was not verified."
        )
    coverage = result.get("pricing_coverage", {})
    billable = coverage.get("summary", {}).get("billable")
    if billable == 0 and result.get("models"):
        warnings.append("Mock-only runs do not provide live-provider evidence.")
    for entry in coverage.get("models", []):
        if entry.get("pricing_exempt") or entry.get("status") not in {
            "unknown",
            "stale",
        }:
            continue
        warnings.append(
            f"Pricing is {entry['status']} for {_identifier(entry['provider'])}:"
            f"{_identifier(entry['model'])}; "
            "resolve its pricing before using this result."
        )
    confidence = result.get("cost_confidence")
    if billable != 0 and legacy_cost_evidence(result):
        warnings.append("Legacy artifact: cost completeness is unverified.")
    if billable != 0 and result.get("cost_coverage", {}).get(
        "unobserved_retry_requests", 0
    ):
        warnings.append("Unobserved retry usage prevents complete cost evidence.")
    if billable != 0 and result.get("cost_coverage", {}).get(
        "missing_usage_requests", 0
    ):
        warnings.append("Missing or invalid usage prevents complete cost evidence.")
    if billable != 0 and confidence != "complete":
        warnings.append(
            f"Cost confidence is {confidence or 'unknown'}; complete cost evidence is required."
        )
    return warnings


def _option(flag: str, value: str) -> list[str]:
    """A flag and its value; joined when argparse would read the value as an option."""
    quoted = shlex.quote(value)
    return [f"{flag}={quoted}"] if value.startswith("-") else [flag, quoted]


def selection_flags(selection: Mapping[str, Any]) -> list[str]:
    """The run flags that reproduce a selection, in the order the CLI applies them."""
    flags = []
    if selection.get("environment"):
        flags += _option("--env", selection["environment"])
    if selection.get("smoke"):
        flags.append("--smoke")
    if selection.get("migrationCheck"):
        flags.append("--migration-check")
    if selection.get("prompt"):
        flags += _option("--prompt", selection["prompt"])
    if selection.get("tests"):
        flags += _option("--tests", selection["tests"])
    return flags


def selection_record(selection: Mapping[str, Any]) -> dict[str, Any]:
    """A result's selection under the keys a record holds, in the hashed order."""
    return {
        "prompt": selection.get("prompt"),
        "tests": selection.get("tests"),
        "environment": selection.get("environment"),
        "migrationCheck": selection.get("migration_check"),
        "smoke": selection.get("smoke"),
        "repetitions": selection.get("repetitions"),
    }


# An option of a selection and the ones it excludes, as record keys.
SelectionRule = tuple[str, tuple[str, ...]]
SELECTION_RULES: tuple[SelectionRule, ...] = (
    ("migrationCheck", ("tests", "prompt")),
    ("tests", ("prompt",)),
)


def selection_conflict(selection: Mapping[str, Any]) -> SelectionRule | None:
    """The first rule a record-form selection breaks; None when it breaks none."""
    for option, excluded in SELECTION_RULES:
        if selection.get(option) and any(selection.get(key) for key in excluded):
            return option, excluded
    return None


def exclusion_text(rule: SelectionRule, names: Mapping[str, str]) -> str:
    """The error for a broken rule, with each option spelled as `names` has it."""
    option, excluded = rule
    others = " or ".join(names[key] for key in excluded)
    return f"{names[option]} cannot be combined with {others}"


def _dry_run_flags(result: Result) -> list[str] | None:
    """The flags that select what `result` ran; None when a name in them is masked."""
    selection = result.get("selection")
    if not isinstance(selection, dict):
        return []
    record = selection_record(selection)
    for name in (record["environment"], record["prompt"], record["tests"]):
        if isinstance(name, str) and (
            REDACTED in name or mask_base_urls(redact_secrets(name)) != name
        ):
            return None
    return selection_flags(record)


def _safe_next_command(result: Result, *, contract_failure: bool = False) -> str:
    # Here, not at the top: it loads the model data, which start-up does without.
    from .retirements import models_data_flag

    path = result.get("source_config_path")
    suffix = "--doctor --json"
    if contract_failure and isinstance(path, str) and path:
        flags = _dry_run_flags(result)
        if flags is not None:
            suffix = " ".join([*flags, "--dry-run", "--json"])
    if not isinstance(path, str) or not path:
        return (
            SAFE_NEXT_COMMAND
            if not contract_failure
            else "llm-preflight CONFIG --dry-run --json"
        )
    return f"llm-preflight {shlex.quote(path)} {suffix}{models_data_flag()}"


def _identifier(value: Any) -> str:
    return _SAFE_IDENTIFIER.sub("?", str(value))[:_MAX_IDENTIFIER_LENGTH]


def _failure_kind(result: Result) -> str | None:
    kinds = [_model_failure(model) for model in result.get("models", [])]
    hard = [kind for kind in kinds if kind not in (None, "contract_failure")]
    return hard[0] if hard else next(filter(None, kinds), None)


def _model_failure(model: dict[str, Any]) -> str | None:
    """Why this model failed, or None. Every verdict on a model starts here."""
    if any(
        sample.get("failure_category") == "incompatible_catalog_type"
        for sample in model.get("samples") or []
    ):
        return "incompatible_catalog_type"
    summaries = _summaries(model)
    if any(not s.get("requests") or s.get("failed") for s in summaries):
        return "api_failure"
    if any(_below_one(s) for s in summaries) or model_has_test_failure(model):
        return "contract_failure"
    return None


def _below_one(summary: ModelSummary) -> bool:
    """A null rate proves nothing either way; `_blocking_warnings` reports it."""
    rate = summary.get("valid_output_rate", 1)
    return rate is not None and rate < 1


def summary_entries(
    model: dict[str, Any],
) -> list[tuple[dict[str, Any] | None, Any]]:
    """Each profile with its summary, or the model's own summary with no profile."""
    if profiles := model.get("profiles"):
        return [(profile, profile.get("summary", {})) for profile in profiles]
    return [(None, model.get("summary", {}))]


def _summaries(model: dict[str, Any]) -> list[ModelSummary]:
    return [summary for _profile, summary in summary_entries(model)]


def has_null_rate(model: dict[str, Any]) -> bool:
    return any(s.get("valid_output_rate", 1) is None for s in _summaries(model))


def model_failed(model: dict[str, Any]) -> bool:
    return _model_failure(model) is not None


def model_has_api_error(model: dict[str, Any]) -> bool:
    profiles = model.get("profiles", [])
    if profiles:
        return any(profile["summary"].get("failed", 0) for profile in profiles)
    return bool(model.get("summary", {}).get("failed", 0))


def model_has_test_failure(model: dict[str, Any]) -> bool:
    profiles = model.get("profiles", [])
    if profiles:
        return any(_below_one(profile["summary"]) for profile in profiles)
    return any(
        sample.get("valid_output") is False for sample in model.get("samples") or []
    )


def result_failed(result: Result) -> bool:
    return any(model_failed(model) for model in result["models"])
