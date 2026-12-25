"""Stable, machine-readable benchmark decisions for automation clients."""

from __future__ import annotations

import re
import shlex
from typing import Any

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


def legacy_cost_evidence(result: dict[str, Any]) -> bool:
    """Schema-v1 artifacts without request coverage cannot prove completeness."""
    return result.get("schema_version") == 1 and "cost_coverage" not in result


def build_decision(result: dict[str, Any]) -> dict[str, Any]:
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
    # A probe gives no verdict, so its failed request is not a failed benchmark.
    failure = None if result.get("capability_probe") else _failure_kind(result)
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


def _blocking_warnings(result: dict[str, Any]) -> list[str]:
    warnings = []
    if result.get("capability_probe"):
        warnings.append(
            "A capability probe only asks whether a model answers; "
            "run a benchmark before using it."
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


def _safe_next_command(
    result: dict[str, Any], *, contract_failure: bool = False
) -> str:
    path = result.get("source_config_path")
    suffix = "--dry-run --json" if contract_failure else "--doctor --json"
    if not isinstance(path, str) or not path:
        return (
            SAFE_NEXT_COMMAND
            if not contract_failure
            else "llm-preflight CONFIG --dry-run --json"
        )
    return f"llm-preflight {shlex.quote(path)} {suffix}"


def _identifier(value: Any) -> str:
    return _SAFE_IDENTIFIER.sub("?", str(value))[:_MAX_IDENTIFIER_LENGTH]


def _failure_kind(result: dict[str, Any]) -> str | None:
    contract_failure = False
    for model in result.get("models", []):
        samples = model.get("samples") or []
        if any(
            sample.get("failure_category") == "incompatible_catalog_type"
            for sample in samples
        ):
            return "incompatible_catalog_type"
        for summary in _summaries(model):
            if summary.get("requests", 0) == 0 or summary.get("failed", 0):
                return "api_failure"
            if summary.get("valid_output_rate", 1) < 1:
                contract_failure = True
        if not model.get("profiles") and any(
            sample.get("valid_output") is False for sample in samples
        ):
            contract_failure = True
    return "contract_failure" if contract_failure else None


def _summaries(model: dict[str, Any]) -> list[dict[str, Any]]:
    profiles = model.get("profiles") or []
    if profiles:
        return [profile.get("summary", {}) for profile in profiles]
    return [model.get("summary", {})]


def model_failed(model: dict[str, Any]) -> bool:
    profiles = model.get("profiles", [])
    if profiles and any(
        profile["summary"].get("requests") == 0 for profile in profiles
    ):
        return True
    if not profiles and model.get("summary", {}).get("requests") == 0:
        return True
    return model_has_api_error(model) or model_has_test_failure(model)


def model_has_api_error(model: dict[str, Any]) -> bool:
    profiles = model.get("profiles", [])
    if profiles:
        return any(profile["summary"].get("failed", 0) for profile in profiles)
    return bool(model.get("summary", {}).get("failed", 0))


def model_has_test_failure(model: dict[str, Any]) -> bool:
    profiles = model.get("profiles", [])
    if profiles:
        return any(
            profile["summary"].get("valid_output_rate", 1) < 1 for profile in profiles
        )
    return any(
        sample.get("valid_output") is False for sample in model.get("samples", [])
    )


def result_failed(result: dict[str, Any]) -> bool:
    return any(model_failed(model) for model in result["models"])
