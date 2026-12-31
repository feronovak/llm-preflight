"""Validate saved result shapes before computing or rendering any report."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, cast

from .decision import summary_entries

if TYPE_CHECKING:
    from .shapes import Result


_SCHEMA_VERSION = 1


def validate_result(result: Any) -> Result:
    if not isinstance(result, dict):
        raise TypeError("saved result must be a JSON object")
    if (
        type(result.get("schema_version")) is not int
        or result.get("schema_version") != _SCHEMA_VERSION
    ):
        raise ValueError(
            "saved result schema version 1 is required; unknown major schemas are not supported"
        )
    models = result.get("models")
    if not models or not _is_object_list(models):
        raise ValueError("saved result models must be a non-empty list of objects")
    for model in models:
        _validate_model(model)
    _validate_coverage(result.get("pricing_coverage", {}))
    _validate_baseline(result.get("baseline_diff"))
    return cast("Result", result)


def _is_object_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, dict) for item in value)


def _is_count(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 0


def _validate_model(model: dict[str, Any]) -> None:
    if "summary" in model and not isinstance(model["summary"], dict):
        raise ValueError("saved result model summary must be an object")
    if not _is_object_list(model.get("samples", [])):
        raise ValueError("saved result model samples must be a list of objects")
    profiles = model.get("profiles", [])
    if not _is_object_list(profiles) or any(
        not isinstance(profile.get("summary", {}), dict) for profile in profiles
    ):
        raise ValueError("saved result model profiles must contain summary objects")
    for _profile, summary in summary_entries(model):
        _validate_summary(summary)


def _validate_summary(summary: dict[str, Any]) -> None:
    for field in ("requests", "failed", "contract_only_failures"):
        if field == "contract_only_failures" and field not in summary:
            continue
        if not _is_count(summary.get(field, 0)):
            raise ValueError(
                f"saved result model summary {field} must be a non-negative integer"
            )
    if (
        "valid_output_rate" in summary
        and bounded_rate(summary["valid_output_rate"]) is None
    ):
        raise ValueError("saved result valid_output_rate must be between 0 and 1")


def _validate_coverage(coverage: Any) -> None:
    if not isinstance(coverage, dict):
        raise TypeError("saved result pricing_coverage must be an object")
    if not isinstance(coverage.get("summary", {}), dict):
        raise TypeError("saved result pricing_coverage summary must be an object")
    billable = coverage.get("summary", {}).get("billable")
    if billable is not None and not _is_count(billable):
        raise ValueError("saved result pricing billable count must be non-negative")
    models = coverage.get("models", [])
    if not _is_object_list(models):
        raise ValueError(
            "saved result pricing_coverage models must be a list of objects"
        )
    if any(
        entry.get("status") is not None and not isinstance(entry.get("status"), str)
        for entry in models
    ):
        raise ValueError("saved result pricing status must be a string")


def _validate_baseline(baseline: Any) -> None:
    if baseline is not None and not isinstance(baseline, dict):
        raise ValueError("saved result baseline_diff must be an object")
    if isinstance(baseline, dict) and not _is_object_list(baseline.get("models", [])):
        raise ValueError("saved result baseline_diff models must be a list of objects")


def finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def bounded_rate(value: Any) -> float | None:
    number = finite_number(value)
    return number if number is not None and 0 <= number <= 1 else None
