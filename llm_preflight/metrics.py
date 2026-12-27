from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any, cast

from .pricing import (
    sample_cost_evidence,
    unpriced_one_hour_writes,
    valid_token_count,
)


def percentile(values: Iterable[float], p: float) -> float | None:
    ordered = sorted(values)
    if not ordered:
        return None
    position = (len(ordered) - 1) * p
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def stats(values: Iterable[float]) -> dict[str, float | None]:
    data = list(values)
    if not data:
        return {"mean": None, "min": None, "p50": None, "p95": None, "max": None}
    return {
        "mean": sum(data) / len(data),
        "min": min(data),
        "p50": percentile(data, 0.50),
        "p95": percentile(data, 0.95),
        "max": max(data),
    }


def _failure_hints(samples: list[dict[str, Any]]) -> list[str]:
    hints: list[str] = []

    def add(hint: str) -> None:
        if hint not in hints:
            hints.append(hint)

    for sample in samples:
        failed_output = not sample["ok"] or sample.get("valid_output") is False
        if not failed_output:
            continue
        error = str(
            sample.get("error") or sample.get("evaluation_error") or ""
        ).casefold()
        preview = str(sample.get("response_preview") or "").strip()
        preview_folded = preview.casefold()
        output_tokens = sample.get("output_tokens")
        if preview.startswith("```"):
            add("response appears to be fenced Markdown instead of raw output")
        if (
            "did not match regex" in error or "invalid json" in error or "json" in error
        ) and (
            preview_folded.startswith(("no markdown", "note:"))
            or "i must output" in preview_folded
        ):
            add("reasoning or commentary appeared before the expected answer")
        if "unsupported" in error and "parameter" in error:
            add("provider rejected an unsupported request parameter")
        if "rate limit" in error or "rate limited" in error:
            add("provider rate limit or transient throttling occurred")
        if (
            output_tokens == 0
            and sample.get("input_tokens")
            and not preview
            and (not sample.get("error"))
        ):
            add("provider returned no visible content after a billable request")
    return hints


def summarize(samples: list[dict[str, Any]], model: dict[str, Any]) -> dict[str, Any]:
    successful = [sample for sample in samples if sample["ok"]]
    failure_reasons: dict[str, int] = {}
    retry_reasons: dict[str, int] = {}
    failure_categories: dict[str, int] = {}
    for sample in samples:
        for reason in sample.get("retry_reasons", []):
            retry_reasons[reason] = retry_reasons.get(reason, 0) + 1
        if sample["ok"]:
            continue
        reason = sample.get("error") or "unknown error"
        failure_reasons[reason] = failure_reasons.get(reason, 0) + 1
        category = sample.get("failure_category")
        if category:
            failure_categories[category] = failure_categories.get(category, 0) + 1

    def successful_numbers(field: str) -> list[float]:
        return [
            float(sample[field])
            for sample in successful
            if sample.get(field) is not None
        ]

    def usage_numbers(field: str) -> list[float]:
        return [
            float(sample[field])
            for sample in samples
            if valid_token_count(sample.get(field))
        ]

    input_tokens = sum(usage_numbers("input_tokens"))
    output_tokens = sum(usage_numbers("output_tokens"))
    evidence = [sample_cost_evidence(sample, model) for sample in samples]
    sample_costs = [cost for cost, _, _ in evidence]
    known_sample_costs = [
        cast(float, value) for value in sample_costs if value is not None
    ]
    one_hour_requests = sum(
        unpriced_one_hour_writes(sample, model) for sample in samples
    )
    unpriced_tier_requests = sum(bool(s.get("unpriced_tier")) for s in samples)
    unpriced_lifetime_requests = sum(
        bool(s.get("unpriced_cache_lifetime")) for s in samples
    )
    unobserved_retries = sum(int(sample.get("retry_count") or 0) for sample in samples)
    cost = (
        sum(known_sample_costs)
        if len(known_sample_costs) == len(sample_costs) and not unobserved_retries
        else None
    )
    golden_samples = [sample for sample in samples if "golden_expected" in sample]
    confusion: dict[tuple[str, str], int] = {}
    for sample in golden_samples:
        key = (str(sample["golden_expected"]), str(sample.get("golden_observed", "")))
        confusion[key] = confusion.get(key, 0) + 1

    return {
        "requests": len(samples),
        "successful": len(successful),
        "failed": len(samples) - len(successful),
        "success_rate": len(successful) / len(samples) if samples else 0,
        "valid_output_rate": (
            sum(sample.get("valid_output", sample["ok"]) is True for sample in samples)
            / len(samples)
            if samples
            else 0
        ),
        "contract_only_failures": sum(
            sample.get("contract_only_failure") is True for sample in samples
        ),
        "consumer_rejections": sum(
            sample.get("consumer_rejection") is True for sample in samples
        ),
        "golden_accuracy": (
            sum(sample.get("golden_valid") is True for sample in golden_samples)
            / len(golden_samples)
            if golden_samples
            else None
        ),
        "golden_confusion": [
            {"expected": expected, "observed": observed, "count": count}
            for (expected, observed), count in sorted(confusion.items())
        ],
        "latency_seconds": stats(successful_numbers("latency_seconds")),
        "ttft_seconds": stats(successful_numbers("ttft_seconds")),
        "output_tokens_per_second": stats(
            successful_numbers("output_tokens_per_second")
        ),
        "input_tokens": int(input_tokens),
        "cached_input_tokens": int(sum(usage_numbers("cached_input_tokens"))),
        "cache_write_input_tokens": int(sum(usage_numbers("cache_write_input_tokens"))),
        "output_tokens": int(output_tokens),
        "usage_coverage": {
            field: len(usage_numbers(field))
            for field in ("input_tokens", "output_tokens")
        },
        "estimated_cost_usd": cost,
        "priced_cost_usd": sum(known_sample_costs) if known_sample_costs else None,
        "cost_coverage": {
            "known_requests": len(known_sample_costs),
            "unobserved_retry_requests": unobserved_retries,
            "missing_usage_requests": sum(
                missing_usage for _, missing_usage, _ in evidence
            ),
            "missing_price_requests": sum(
                missing_price for _, _, missing_price in evidence
            ),
            **(
                {"unpriced_one_hour_requests": one_hour_requests}
                if one_hour_requests
                else {}
            ),
            **(
                {"unpriced_tier_requests": unpriced_tier_requests}
                if unpriced_tier_requests
                else {}
            ),
            **(
                {"unpriced_cache_lifetime_requests": unpriced_lifetime_requests}
                if unpriced_lifetime_requests
                else {}
            ),
        },
        "failure_reasons": failure_reasons,
        "failure_categories": failure_categories,
        "retry_count": sum(int(sample.get("retry_count") or 0) for sample in samples),
        "retry_reasons": retry_reasons,
        "failure_hints": _failure_hints(samples),
    }
