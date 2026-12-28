from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, cast

from .pricing import (
    sample_cost_evidence,
    unpriced_one_hour_writes,
    unreported_requested_writes,
    valid_token_count,
)

if TYPE_CHECKING:
    from .shapes import (
        Costs,
        ModelSummary,
        OutputChecks,
        SummaryFacts,
        Timings,
        TokenTotals,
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


def _count(values: Iterable[str]) -> dict[str, int]:
    """How often each value occurs, in the order first seen."""
    return dict(Counter(values))


def _output_checks(samples: list[dict[str, Any]]) -> OutputChecks:
    """How many replies passed validation, the consumer and the golden labels."""
    golden_samples = [sample for sample in samples if "golden_expected" in sample]
    confusion = Counter(
        (str(sample["golden_expected"]), str(sample.get("golden_observed", "")))
        for sample in golden_samples
    )
    return {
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
    }


def _timings(successful: list[dict[str, Any]]) -> Timings:
    return cast(
        "Timings",
        {
            field: stats(
                float(sample[field])
                for sample in successful
                if sample.get(field) is not None
            )
            for field in ("latency_seconds", "ttft_seconds", "output_tokens_per_second")
        },
    )


def _token_totals(samples: list[dict[str, Any]]) -> TokenTotals:
    """The tokens the provider reported, and how many samples reported each."""

    def usage_numbers(field: str) -> list[float]:
        return [
            float(sample[field])
            for sample in samples
            if valid_token_count(sample.get(field))
        ]

    return cast(
        "TokenTotals",
        {
            **{
                field: int(sum(usage_numbers(field)))
                for field in (
                    "input_tokens",
                    "cached_input_tokens",
                    "cache_write_input_tokens",
                    "output_tokens",
                )
            },
            "usage_coverage": {
                field: len(usage_numbers(field))
                for field in ("input_tokens", "output_tokens")
            },
        },
    )


def _costs(samples: list[dict[str, Any]], model: dict[str, Any]) -> Costs:
    """The estimated cost, and why any request has none."""
    evidence = [sample_cost_evidence(sample, model) for sample in samples]
    known = [cost for cost, _, _ in evidence if cost is not None]
    unobserved_retries = _retry_count(samples)
    # Named in the coverage only when there is one.
    unpriced = {
        "unpriced_one_hour_requests": sum(
            unpriced_one_hour_writes(sample, model) for sample in samples
        ),
        "unpriced_tier_requests": sum(
            bool(sample.get("unpriced_tier")) for sample in samples
        ),
        "unpriced_hosted_tool_requests": sum(
            bool(sample.get("unpriced_hosted_tool")) for sample in samples
        ),
        "unpriced_cache_lifetime_requests": sum(
            bool(sample.get("unpriced_cache_lifetime")) for sample in samples
        ),
        "unreported_cache_write_requests": sum(
            unreported_requested_writes(sample, model) for sample in samples
        ),
    }
    return {
        "estimated_cost_usd": (
            sum(known)
            if len(known) == len(evidence) and not unobserved_retries
            else None
        ),
        "priced_cost_usd": sum(known) if known else None,
        "cost_coverage": {
            "known_requests": len(known),
            "unobserved_retry_requests": unobserved_retries,
            "missing_usage_requests": sum(
                missing_usage for _, missing_usage, _ in evidence
            ),
            "missing_price_requests": sum(
                missing_price for _, _, missing_price in evidence
            ),
            **{key: count for key, count in unpriced.items() if count},
        },
    }


def _retry_count(samples: list[dict[str, Any]]) -> int:
    return sum(int(sample.get("retry_count") or 0) for sample in samples)


def summarize(samples: list[dict[str, Any]], model: dict[str, Any]) -> ModelSummary:
    successful = [sample for sample in samples if sample["ok"]]
    failed = [sample for sample in samples if not sample["ok"]]
    facts: SummaryFacts = {
        "requests": len(samples),
        "successful": len(successful),
        "failed": len(failed),
        "success_rate": len(successful) / len(samples) if samples else 0,
        **_output_checks(samples),
        **_timings(successful),
        **_token_totals(samples),
        **_costs(samples, model),
        "failure_reasons": _count(
            sample.get("error") or "unknown error" for sample in failed
        ),
        "failure_categories": _count(
            category
            for sample in failed
            if (category := sample.get("failure_category"))
        ),
        "retry_count": _retry_count(samples),
        "retry_reasons": _count(
            reason for sample in samples for reason in sample.get("retry_reasons", [])
        ),
        "failure_hints": _failure_hints(samples),
    }
    return cast("ModelSummary", facts)
