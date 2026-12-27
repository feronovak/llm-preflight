"""Safe, offline renderers for saved benchmark results."""

from __future__ import annotations

import html
import math
import re
from collections import Counter
from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any

from . import clock, constants, model_data, redaction
from . import decision as decisions
from .call_sites import (
    Call,
    leaving_target_lines,
    named_models,
    old_data_line,
    overlay_line,
    text_lines,
)
from .decision import build_decision, legacy_cost_evidence
from .providers import (
    has_openrouter_preset,
    has_openrouter_suffix,
    on_openrouter,
)
from .retirements import (
    DEFAULT_MAX_AGE_DAYS as ROW_MAX_AGE_DAYS,
)
from .retirements import (
    chain_text,
    ci_decision,
    cleared_retirement,
    expiry_notice,
    held_as,
    held_note,
    is_stale_warning,
    oldest_row_age,
    selected_snapshot,
)

_SCHEMA_VERSION = 1
_SOURCE_LABELS = {
    "official snapshot": "official provider snapshot",
    "models overlay": "models data file",
    "live catalog": "live provider catalogue",
    "openrouter catalog": "OpenRouter catalogue",
    "user override": "explicit price override",
    "synthetic fixture": "synthetic fixture data",
    "unknown": "source unavailable",
}
_REGRESSION_LABELS = {
    "latency_p95",
    "success_rate",
    "valid_output_rate",
    "cost",
    "removed",
}


def _validate_result(result: Any) -> dict[str, Any]:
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
    if (
        not isinstance(models, list)
        or not models
        or any(not isinstance(model, dict) for model in models)
    ):
        raise ValueError("saved result models must be a non-empty list of objects")
    for model in models:
        if "summary" in model and not isinstance(model["summary"], dict):
            raise ValueError("saved result model summary must be an object")
        samples = model.get("samples", [])
        if not isinstance(samples, list) or any(
            not isinstance(sample, dict) for sample in samples
        ):
            raise ValueError("saved result model samples must be a list of objects")
        profiles = model.get("profiles", [])
        if not isinstance(profiles, list) or any(
            not isinstance(profile, dict)
            or not isinstance(profile.get("summary", {}), dict)
            for profile in profiles
        ):
            raise ValueError("saved result model profiles must contain summary objects")
        summaries = (
            [profile.get("summary", {}) for profile in profiles]
            if profiles
            else [model.get("summary", {})]
        )
        for summary in summaries:
            for field in ("requests", "failed", "contract_only_failures"):
                if field == "contract_only_failures" and field not in summary:
                    continue
                value = summary.get(field, 0)
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ValueError(
                        f"saved result model summary {field} must be a non-negative integer"
                    )
            if "valid_output_rate" in summary:
                value = summary["valid_output_rate"]
                if _rate(value) is None:
                    raise ValueError(
                        "saved result valid_output_rate must be between 0 and 1"
                    )
    coverage = result.get("pricing_coverage", {})
    if not isinstance(coverage, dict):
        raise TypeError("saved result pricing_coverage must be an object")
    if not isinstance(coverage.get("summary", {}), dict):
        raise TypeError("saved result pricing_coverage summary must be an object")
    billable = coverage.get("summary", {}).get("billable")
    if billable is not None and (
        isinstance(billable, bool) or not isinstance(billable, int) or billable < 0
    ):
        raise ValueError("saved result pricing billable count must be non-negative")
    coverage_models = coverage.get("models", [])
    if not isinstance(coverage_models, list) or any(
        not isinstance(model, dict) for model in coverage_models
    ):
        raise ValueError(
            "saved result pricing_coverage models must be a list of objects"
        )
    if any(
        entry.get("status") is not None and not isinstance(entry.get("status"), str)
        for entry in coverage_models
    ):
        raise ValueError("saved result pricing status must be a string")
    baseline = result.get("baseline_diff")
    if baseline is not None and not isinstance(baseline, dict):
        raise ValueError("saved result baseline_diff must be an object")
    if isinstance(baseline, dict):
        baseline_models = baseline.get("models", [])
        if not isinstance(baseline_models, list) or any(
            not isinstance(model, dict) for model in baseline_models
        ):
            raise ValueError(
                "saved result baseline_diff models must be a list of objects"
            )
    return result


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _rate(value: Any) -> float | None:
    number = _number(value)
    return number if number is not None and 0 <= number <= 1 else None


def _text(value: Any, limit: int = 120) -> str:
    if not isinstance(value, str):
        return "unknown"
    return value[:limit]


def _identifier(value: Any) -> str:
    return re.sub(r"[^A-Za-z0-9._:/@+\-]", "?", _text(value))


def _model_id(model: Mapping[str, Any], models: list[Any] | None = None) -> str:
    """`provider/model`, plus ` (name)` when another entry of `models` shares it."""
    provider = _identifier(model.get("provider", "unknown"))
    model_id = _identifier(model.get("model", "unknown"))
    label = f"{provider}/{model_id}"
    shared = sum(
        isinstance(other, Mapping)
        and (other.get("provider"), other.get("model"))
        == (model.get("provider"), model.get("model"))
        for other in models or []
    )
    if shared > 1:
        return f"{label} ({_identifier(model.get('name', model.get('model')))})"
    return label


def _model_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for model in result["models"]:
        profiles = model.get("profiles") or []
        summaries = (
            [
                (f"profile {index}", profile.get("summary", {}))
                for index, profile in enumerate(profiles, 1)
            ]
            if profiles
            else [("", model.get("summary", {}))]
        )
        for profile_label, summary in summaries:
            if not isinstance(summary, dict):
                continue
            rows.append(
                {
                    "model": _model_id(model, result["models"]),
                    "profile": profile_label,
                    "requests": _number(summary.get("requests")),
                    "failed": _number(summary.get("failed")),
                    "contract_failures": _number(summary.get("contract_only_failures")),
                    "valid_rate": _rate(summary.get("valid_output_rate")),
                    "success_rate": _rate(summary.get("success_rate")),
                    "latency_p50": _number(
                        (summary.get("latency_seconds") or {}).get("p50")
                        if isinstance(summary.get("latency_seconds", {}), dict)
                        else None
                    ),
                    "latency_p95": _number(
                        (summary.get("latency_seconds") or {}).get("p95")
                        if isinstance(summary.get("latency_seconds", {}), dict)
                        else None
                    ),
                    "input_tokens": _usage_value(summary, "input_tokens"),
                    "output_tokens": _usage_value(summary, "output_tokens"),
                    "cost": _number(summary.get("estimated_cost_usd")),
                }
            )
    return rows


def _usage_value(summary: dict[str, Any], field: str) -> float | None:
    if summary.get("cost_coverage", {}).get("unobserved_retry_requests", 0):
        return None
    coverage = summary.get("usage_coverage")
    if isinstance(coverage, dict) and coverage.get(field, 0) < summary.get(
        "requests", 0
    ):
        return None
    return _number(summary.get(field))


def _decision(result: dict[str, Any]) -> tuple[str, str]:
    # Recompute from the schema-v1 evidence; never render free-form decision text.
    decision = build_decision(result)
    state = decision.get("state", "inconclusive")
    reason = decision.get("reason_code", "unknown")
    return _text(state, 24), _text(reason, 60)


def _comparability(result: dict[str, Any]) -> tuple[str, list[str], str]:
    baseline = result.get("baseline_diff")
    if not isinstance(baseline, dict):
        return "not compared", [], "not compared"
    comparability = baseline.get("comparability")
    if not isinstance(comparability, str) or comparability not in {
        "compatible",
        "incompatible",
    }:
        comparability = "unknown"
    baseline_state = (
        "inconclusive"
        if comparability != "compatible"
        else "regression"
        if baseline.get("ok") is False
        else "pass"
        if baseline.get("ok") is True
        else "unknown"
    )
    regressions: set[str] = set()
    for row in baseline.get("models", []):
        if not isinstance(row, dict):
            continue
        values = row.get("regressions", [])
        if isinstance(values, list):
            regressions.update(
                value
                for value in values
                if isinstance(value, str) and value in _REGRESSION_LABELS
            )
    return str(comparability), sorted(regressions), baseline_state


def _pricing_rows(result: dict[str, Any]) -> list[dict[str, str]]:
    coverage = result.get("pricing_coverage") or {}
    entries = coverage.get("models", [])
    if not isinstance(entries, list):
        return []
    rows = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        status = entry.get("status")
        if not isinstance(status, str):
            continue
        source = entry.get("source")
        if not isinstance(source, str):
            source = "unknown"
        source_label = _SOURCE_LABELS.get(source, "recorded pricing source")
        as_of = entry.get("as_of")
        rows.append(
            {
                "model": _model_id(entry, entries),
                "status": status[:40],
                "source": source_label,
                "as_of": _text(as_of, 40) if isinstance(as_of, str) else "undated",
            }
        )
    return rows


def _format_number(value: float | None, digits: int = 3) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}"


def _format_percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def _markdown_text(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("`", "\\`")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _report_data(payload: Any) -> dict[str, Any]:
    result = _validate_result(payload)
    state, reason = _decision(result)
    comparability, regressions, baseline_state = _comparability(result)
    rows = _model_rows(result)
    legacy = legacy_cost_evidence(result)
    if legacy:
        for row in rows:
            row["cost"] = None
            row["input_tokens"] = row["output_tokens"] = None
    requests = sum(row["requests"] or 0 for row in rows)
    input_tokens = (
        None
        if any(row["input_tokens"] is None for row in rows)
        else sum(row["input_tokens"] for row in rows)
    )
    output_tokens = (
        None
        if any(row["output_tokens"] is None for row in rows)
        else sum(row["output_tokens"] for row in rows)
    )
    costs = [row["cost"] for row in rows]
    cost = None if not costs or any(value is None for value in costs) else sum(costs)
    if "cost_coverage" in result:
        # Modern results account for warmups and partial evidence at sample level.
        cost = _number(result.get("total_estimated_cost_usd"))
        requests = sum(
            model.get(phase, {}).get("requests", 0)
            for model in result["models"]
            for phase in ("summary", "warmup_summary")
        )
        usage_summary = {
            "requests": requests,
            "usage_coverage": result.get("usage_coverage", {}),
            "cost_coverage": result.get("cost_coverage", {}),
        }
        input_tokens = _usage_value(
            {**usage_summary, "input_tokens": result.get("total_input_tokens")},
            "input_tokens",
        )
        output_tokens = _usage_value(
            {**usage_summary, "output_tokens": result.get("total_output_tokens")},
            "output_tokens",
        )
    subtotal = (
        _number(result.get("priced_cost_usd")) if cost is None and not legacy else None
    )
    contract_failures = (
        None
        if not rows or any(row["contract_failures"] is None for row in rows)
        else sum(row["contract_failures"] for row in rows)
    )
    weighted_valid = sum(
        (row["requests"] or 0) * row["valid_rate"]
        for row in rows
        if row["valid_rate"] is not None and row["requests"] is not None
    )
    valid_requests = sum(
        row["requests"] or 0
        for row in rows
        if row["valid_rate"] is not None and row["requests"] is not None
    )
    return {
        "decision": state,
        "reason": reason,
        "comparability": comparability,
        "baseline_state": baseline_state,
        "regressions": regressions,
        "models": rows,
        "requests": requests,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost": cost,
        "priced_cost": subtotal,
        "legacy_cost_evidence": legacy,
        "valid_rate": weighted_valid / valid_requests if valid_requests else None,
        "contract_failures": contract_failures,
        "pricing": _pricing_rows(result),
    }


def render_job_summary(payload: Any) -> str:
    """Return a compact GitHub-flavored Markdown summary with no prompt content."""
    data = _report_data(payload)
    lines = [
        "## LLM Preflight",
        "",
        f"**Decision:** {data['decision']} (`{data['reason']}`)",
        f"**Comparability:** {data['comparability']}",
        f"**Baseline comparison:** {data['baseline_state']}",
    ]
    if data["regressions"]:
        lines.append(f"**Baseline regressions:** {', '.join(data['regressions'])}")
    if data["legacy_cost_evidence"]:
        lines.append("Legacy artifact: cost completeness is unverified.")
    lines.extend(
        [
            "",
            "| Model | Contract validity | Requests | Latency p95 | Input/output tokens | Est. cost |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    for row in data["models"]:
        label = _markdown_text(row["model"])
        if row["profile"]:
            label += f" ({row['profile']})"
        tokens = f"{_format_number(row['input_tokens'], 0)}/{_format_number(row['output_tokens'], 0)}"
        row_cost = row["cost"]
        cost = "n/a" if row_cost is None else f"${row_cost:.6f}"
        lines.append(
            f"| `{label}` | {_format_percent(row['valid_rate'])} | "
            f"{_format_number(row['requests'], 0)} | "
            f"{_format_number(row['latency_p95'])}s | {tokens} | {cost} |"
        )
    total_cost = data["cost"]
    cost_text = "n/a" if total_cost is None else f"${total_cost:.6f}"
    if data["priced_cost"] is not None:
        cost_text += f" · Known cost subtotal: ${data['priced_cost']:.6f} (incomplete)"
    lines.extend(
        [
            "",
            (
                f"Requests: {_format_number(data['requests'], 0)} · "
                f"Contract-only failures: {_format_number(data['contract_failures'], 0)} · "
                f"Usage: {_format_number(data['input_tokens'], 0)} input / "
                f"{_format_number(data['output_tokens'], 0)} output tokens · "
                f"Estimated cost: {cost_text}"
            ),
            "",
            "Pricing provenance:",
        ]
    )
    if data["pricing"]:
        lines.extend(
            f"- `{_markdown_text(item['model'])}`: "
            f"{_markdown_text(item['status'])}; {_markdown_text(item['source'])}; "
            f"{_markdown_text(item['as_of'])}"
            for item in data["pricing"]
        )
    else:
        lines.append("- No pricing provenance recorded.")
    lines.extend(
        [
            "",
            (
                "Limitations: results reflect this configured workload and provider route; "
                "small samples are directional, not a universal model ranking."
            ),
            "",
        ]
    )
    return "\n".join(lines)


def render_report_html(payload: Any) -> str:
    """Render a self-contained offline report from a schema-v1 result."""
    data = _report_data(payload)
    escaped = html.escape
    rows = []
    for row in data["models"]:
        label = row["model"]
        if row["profile"]:
            label += f" (profile {row['profile'].split()[-1]})"
        row_cost = row["cost"]
        row_cost_text = "n/a" if row_cost is None else f"${row_cost:.6f}"
        rows.append(
            "<tr>"
            f'<th scope="row">{escaped(label)}</th>'
            f"<td>{escaped(_format_percent(row['valid_rate']))}</td>"
            f"<td>{escaped(_format_number(row['requests'], 0))}</td>"
            f"<td>{escaped(_format_number(row['latency_p50']))} / {escaped(_format_number(row['latency_p95']))} s</td>"
            f"<td>{escaped(_format_number(row['input_tokens'], 0))} / {escaped(_format_number(row['output_tokens'], 0))}</td>"
            f"<td>{escaped(row_cost_text)}</td>"
            "</tr>"
        )
    if not rows:
        rows.append('<tr><td colspan="6">No model measurements recorded.</td></tr>')
    pricing = (
        "".join(
            "<li>"
            f"<code>{escaped(item['model'])}</code>: {escaped(item['status'])}; "
            f"{escaped(item['source'])}; {escaped(item['as_of'])}"
            "</li>"
            for item in data["pricing"]
        )
        or "<li>No pricing provenance recorded.</li>"
    )
    regressions = (
        "<p>Baseline regressions: " + escaped(", ".join(data["regressions"])) + "</p>"
        if data["regressions"]
        else ""
    )
    cost = "n/a" if data["cost"] is None else f"${data['cost']:.6f}"
    legacy_note = (
        "<p>Legacy artifact: cost completeness is unverified.</p>"
        if data["legacy_cost_evidence"]
        else ""
    )
    if data["priced_cost"] is not None:
        cost += f"; Known cost subtotal: ${data['priced_cost']:.6f} (incomplete)"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LLM Preflight report</title>
<style>
body {{ font: 16px/1.5 system-ui, sans-serif; margin: 2rem auto; max-width: 72rem; padding: 0 1rem; color: #17202a; }}
h1, h2 {{ line-height: 1.2; }}
.decision {{ border-left: .35rem solid #6b46c1; padding: .75rem 1rem; background: #f5f1ff; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ border-bottom: 1px solid #d8dee8; padding: .6rem; text-align: left; }}
th {{ background: #f4f6f8; }}
code {{ overflow-wrap: anywhere; }}
.limitations {{ color: #485563; }}
</style>
</head>
<body>
<h1>LLM Preflight report</h1>
<section class="decision" aria-label="Decision">
<h2>Decision: {escaped(data["decision"])}</h2>
<p>Reason: <code>{escaped(data["reason"])}</code></p>
<p>Comparability: {escaped(data["comparability"])}</p>
<p>Baseline comparison: {escaped(data["baseline_state"])}</p>
{regressions}
</section>
<h2>Results</h2>
<p>Contract validity: {escaped(_format_percent(data["valid_rate"]))}; contract-only failures: {escaped(_format_number(data["contract_failures"], 0))}</p>
<table>
<thead><tr><th>Provider/model</th><th>Contract validity</th><th>Requests</th><th>Latency p50 / p95</th><th>Input / output tokens</th><th>Estimated cost</th></tr></thead>
<tbody>{"".join(rows)}</tbody>
</table>
<h2>Totals</h2>
{legacy_note}
<p>Requests: {escaped(_format_number(data["requests"], 0))}; usage: {escaped(_format_number(data["input_tokens"], 0))} input / {escaped(_format_number(data["output_tokens"], 0))} output tokens; estimated cost: {escaped(cost)}</p>
<h2>Pricing provenance</h2>
<ul>{pricing}</ul>
<p class="limitations">Limitations: results reflect this configured workload and provider route; small samples are directional, not a universal model ranking.</p>
</body>
</html>
"""


def describe_route(route: Mapping[str, Any]) -> str:
    """`provider:model` and the model its provider reported answering, if any."""
    label = redaction.printable(f"{route['provider']}:{route['model']}")
    observed = route["observed_model"]
    if observed is None:
        return f"{label} did not report the model that answered"
    if isinstance(observed, list):
        models = redaction.printable(", ".join(observed))
        return f"{label} answered as {models} (responses disagreed)"
    return f"{label} answered as {redaction.printable(observed)}"


def format_seconds(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.3f}s"


def _ranking_metrics(model: dict[str, Any]) -> dict[str, Any]:
    profiles = model.get("profiles") or []
    if not profiles:
        summary = model["summary"]
        reliability = summary.get("valid_output_rate", summary.get("success_rate", 0))
        qualified = reliability == 1 and summary.get("failed", 0) == 0
        return {
            "name": model.get("name", model.get("model", "unknown")),
            "requests": summary.get("requests", 0),
            "reliability": reliability,
            "latency": summary.get("latency_seconds", {}).get("mean"),
            "cost": summary.get("estimated_cost_usd"),
            "qualified": qualified,
            "failed_tests": [] if qualified else ["config prompt"],
        }

    requests = sum(profile["summary"]["requests"] for profile in profiles)
    weighted_latency = sum(
        (profile["summary"]["latency_seconds"].get("mean") or 0)
        * profile["summary"]["requests"]
        for profile in profiles
    )
    valid = sum(
        profile["summary"].get("valid_output_rate", profile["summary"]["success_rate"])
        * profile["summary"]["requests"]
        for profile in profiles
    )
    costs = [profile["summary"].get("estimated_cost_usd") for profile in profiles]
    failed_tests = [
        profile["name"]
        for profile in profiles
        if profile["summary"].get("failed", 0)
        or profile["summary"].get(
            "valid_output_rate", profile["summary"].get("success_rate", 0)
        )
        < 1
    ]
    return {
        "name": model.get("name", model.get("model", "unknown")),
        "requests": requests,
        "reliability": valid / requests if requests else 0,
        "latency": weighted_latency / requests if requests else None,
        "cost": sum(costs) if all(cost is not None for cost in costs) else None,
        "qualified": not failed_tests,
        "failed_tests": failed_tests,
    }


def _mock_evidence_note(result: dict[str, Any]) -> str:
    models = result.get("models", [])
    if models and (
        all(model.get("provider") == "mock" for model in models)
        or result.get("pricing_coverage", {}).get("summary", {}).get("billable") == 0
    ):
        return (
            "Local mock data: no live provider was tested. "
            "Timings are not live-model latency."
        )
    if any(model.get("provider") == "mock" for model in models):
        return "Mock rows are local test data, excluded from provider rankings."
    return ""


def _stopped_summary(cancelled: dict[str, Any]) -> list[str]:
    return [
        "",
        "## Executive summary",
        "",
        "- Decision: **inconclusive**.",
        (
            f"- The run was stopped: {cancelled.get('finished')} of "
            f"{cancelled.get('planned')} requests finished. No model is ranked or "
            "recommended, and the cost is incomplete."
        ),
    ]


def executive_summary(result: dict[str, Any]) -> list[str]:
    if cancelled := result.get("cancelled"):
        return _stopped_summary(cancelled)
    decision = build_decision(result)
    warnings = decision["blocking_warnings"]
    metrics = [_ranking_metrics(model) for model in result["models"]]
    if legacy_cost_evidence(result):
        for item in metrics:
            item["cost"] = None
    for model, item in zip(result["models"], metrics):
        warmup = model.get("warmup_summary", {})
        if warmup.get("requests", 0) and warmup.get("estimated_cost_usd") is None:
            item["cost"] = None
    live_metrics = [
        item
        for model, item in zip(result["models"], metrics)
        if model.get("provider") != "mock"
        and result.get("pricing_coverage", {}).get("summary", {}).get("billable") != 0
    ]
    timed = [
        item
        for item in live_metrics
        if item["qualified"] and item["latency"] is not None and item["requests"]
    ]
    priced = [
        item
        for item in live_metrics
        if item["qualified"]
        and item["cost"] is not None
        and item["requests"]
        and not warnings
    ]
    lines = ["", "## Executive summary", "", f"- Decision: **{decision['state']}**."]
    if note := _mock_evidence_note(result):
        lines.append(f"- {note}")
    mock_only = bool(metrics) and not live_metrics
    if not mock_only:
        lines.extend(f"- Blocking evidence: {warning}" for warning in warnings)
    if mock_only:
        passed = sum(item["qualified"] for item in metrics)
        lines.append(
            f"- Local tests: {passed}/{len(metrics)} models passed every selected test."
        )
    elif timed:
        fastest = min(timed, key=lambda item: item["latency"])
        lines.append(
            f"- Fastest: **{fastest['name']}** — "
            f"{fastest['latency']:.3f}s mean latency."
        )
    else:
        lines.append("- Fastest: unavailable; no model passed every selected test.")
    if not mock_only:
        if warnings:
            lines.append("- Cheapest: unavailable; resolve blocking evidence warnings.")
        elif priced:
            cheapest = min(priced, key=lambda item: item["cost"])
            lines.append(
                f"- Cheapest: **{cheapest['name']}** — ${cheapest['cost']:.6f} estimated total."
            )
        else:
            lines.append(
                "- Cheapest: unavailable; no priced model passed every selected test."
            )
    value_candidates = [item for item in priced if item["latency"] is not None]
    if value_candidates:
        min_latency = min(item["latency"] for item in value_candidates)
        min_cost = min(item["cost"] for item in value_candidates)
        for item in value_candidates:
            speed = (
                1.0
                if item["latency"] == 0
                else min_latency / item["latency"]
                if min_latency > 0
                else 0.0
            )
            cost = min_cost / item["cost"] if item["cost"] else 1.0
            item["value_score"] = (item["reliability"] + speed + cost) / 3
        best = max(value_candidates, key=lambda item: item["value_score"])
        lines.append(
            f"- Best value: **{best['name']}** — "
            f"{best['value_score']:.0%} composite score."
        )
        lines.append(
            f"- Recommended: **{best['name']}** — passed every selected test and "
            "led the qualified value ranking."
        )
    elif mock_only:
        lines.append("- Recommended: unavailable; mock results are local test data.")
    elif warnings:
        lines.extend(
            [
                "- Best value: unavailable; resolve blocking evidence warnings.",
                "- Recommended: unavailable; evidence is incomplete.",
            ]
        )
    else:
        lines.append(
            "- Best value: unavailable; no priced model passed every selected test."
        )
        lines.append(
            "- Recommended: unavailable; no priced model passed every selected test."
        )
    excluded = [item for item in metrics if item["requests"] and not item["qualified"]]
    if excluded:
        details = "; ".join(
            f"**{item['name']}** (failed: {', '.join(item['failed_tests'])})"
            for item in excluded
        )
        lines.append(f"- Excluded from recommendations: {details}.")
    total_cost = result.get("total_estimated_cost_usd")
    priced_cost = result.get("priced_cost_usd")
    if legacy_cost_evidence(result):
        total_cost = priced_cost = None
    unpriced_names = ", ".join(
        model.get("name", model.get("model", "unknown"))
        for model in result.get("unpriced_models", [])
    )
    coverage_keys = {
        key
        for item in result.get("models", [])
        for summary in ("summary", "warmup_summary")
        for key in item.get(summary, {}).get("cost_coverage", {})
    }
    tier_unpriced = [
        item
        for item in result.get("models", [])
        if any(
            "unpriced_tier_requests" in item.get(summary, {}).get("cost_coverage", {})
            for summary in ("summary", "warmup_summary")
        )
    ]
    preset_unpriced = sum(map(has_openrouter_preset, tier_unpriced))
    nitro_unpriced = any(has_openrouter_suffix(item, "nitro") for item in tier_unpriced)
    openrouter_unpriced = any(map(on_openrouter, tier_unpriced))
    unavailable_reason = (
        "legacy cost completeness is unverified"
        if legacy_cost_evidence(result)
        else "missing usage prevents complete cost evidence"
        if result.get("cost_coverage", {}).get("missing_usage_requests", 0)
        else "unobserved retry usage prevents complete cost evidence"
        if result.get("cost_coverage", {}).get("unobserved_retry_requests", 0)
        else "no price is known for a model ID with `@preset/`, whose preset can "
        "name a tier endpoint; no configured price lifts this, so use a model ID "
        "without `@preset/`"
        + (
            ", and check the tier settings of the other models"
            if preset_unpriced < len(tier_unpriced)
            else ""
        )
        if preset_unpriced
        else "no price is known for the service tier; the `:nitro` model suffix can "
        "use a priority endpoint, so check it, any `service_tier`, `serviceTier` or "
        "`speed`, and any tier endpoint in `provider.order` or `provider.only` "
        "against `pricing_metadata.service_tier`"
        if nitro_unpriced
        else "no price is known for the service tier; check `service_tier`, "
        "`serviceTier`, `speed` and any tier endpoint in `provider.order` or "
        "`provider.only` against `pricing_metadata.service_tier`"
        if openrouter_unpriced
        else "no price is known for the service tier; check `service_tier`, "
        "`serviceTier` or `speed` against `pricing_metadata.service_tier`"
        if "unpriced_tier_requests" in coverage_keys
        else "no price is known for cache writes with a longer lifetime; leave out "
        "the `ttl` or `prompt_cache_retention`, or set a `user override` price with "
        "the write rate for that lifetime"
        if "unpriced_cache_lifetime_requests" in coverage_keys
        else "1h cache writes cannot be priced at the bundled 5-minute write rate"
        if "unpriced_one_hour_requests" in coverage_keys
        else "one or more models lack pricing"
    )
    lines.append(
        "- Estimated cost: "
        + (
            (
                f"**${total_cost:.6f}** including warmups; partial because pricing is "
                f"unknown for {unpriced_names}."
                if result.get("cost_confidence") == "partial"
                else f"**${total_cost:.6f}** including warmups."
            )
            if total_cost is not None
            else (
                f"unavailable; {unavailable_reason}. Known cost subtotal: "
                f"**${priced_cost:.6f}** including warmups."
                if priced_cost is not None
                else f"unavailable; {unavailable_reason}."
            )
        )
    )
    if mock_only:
        lines.append(
            "- Next: create a provider config, then review --contract-check and --dry-run."
        )
    elif warnings:
        lines.append(f"- Next (no requests): {decision['safe_next_command']}")
    if value_candidates:
        lines.extend(
            [
                "",
                (
                    "Value equally weights reliability, relative speed, and relative cost "
                    "among models that passed every selected test."
                ),
            ]
        )
    return lines


def _failed_tests(model: dict[str, Any]) -> str:
    failed_profiles = [
        profile["name"]
        for profile in model.get("profiles", [])
        if profile["summary"].get("failed", 0)
        or profile["summary"].get("valid_output_rate", 1) < 1
    ]
    if failed_profiles:
        return ", ".join(failed_profiles)
    failure_reasons = model.get("summary", {}).get("failure_reasons", {})
    if failure_reasons:
        reasons = ", ".join(_failure_reason_label(reason) for reason in failure_reasons)
        return reasons if len(reasons) <= 120 else f"{reasons[:117]}..."
    if model.get("summary", {}).get("failed", 0):
        return "request failed"
    if decisions.model_has_test_failure(model):
        return "config prompt"
    return "-"


def _failure_reason_label(reason: str) -> str:
    """Keep terminal dashboards readable without echoing provider error bodies."""
    match = re.search(r"\bHTTP\s+(\d{3})\b", reason)
    if match:
        return f"HTTP {match.group(1)} request failed"
    compact = " ".join(reason.split())
    return compact if len(compact) <= 80 else f"{compact[:77]}..."


def _model_passed(model: dict[str, Any]) -> bool:
    return not decisions.model_failed(model)


def _pass_fail_rows(result: dict[str, Any]) -> list[list[str]]:
    rows = []
    for model in result["models"]:
        if result.get("cancelled"):
            # Unsent requests are not failures, and no stopped model passes.
            if profiles := model.get("profiles"):
                sent = [p for p in profiles if p["summary"].get("requests")]
                model = {**model, "profiles": sent}
            failed = decisions.model_has_api_error(
                model
            ) or decisions.model_has_test_failure(model)
            outcome = "FAIL" if failed else "STOPPED"
        else:
            failed = not _model_passed(model)
            outcome = "FAIL" if failed else "PASS"
        rows.append(
            [
                model.get("name", model.get("model", "unknown")),
                outcome,
                _failed_tests(model) if failed else "-",
            ]
        )
    return rows


def _markdown_pass_fail_dashboard(result: dict[str, Any]) -> list[str]:
    rows = _pass_fail_rows(result)
    lines = [
        "## Pass/fail dashboard",
        "",
        "| Model | Result | Failed tests |",
        "|---|---|---|",
    ]
    lines.extend(f"| {row[0]} | {row[1]} | {row[2]} |" for row in rows)
    return lines


def _contract_diagnostics(result: dict[str, Any]) -> list[str]:
    diagnostics = []
    for model in result["models"]:
        profiles = model.get("profiles", [])
        entries = (
            [(profile["name"], profile["summary"]) for profile in profiles]
            if profiles
            else [("config prompt", model.get("summary", {}))]
        )
        for name, summary in entries:
            if summary.get("contract_only_failures"):
                diagnostics.append(
                    f"- {model['name']}/{name}: {summary['contract_only_failures']} contract-only failure(s); the declared consumer accepted the response."
                )
            if summary.get("consumer_rejections"):
                diagnostics.append(
                    f"- {model['name']}/{name}: {summary['consumer_rejections']} consumer rejection(s); the declared consumer rejected the response and the run failed."
                )
    return diagnostics


def report(result: dict[str, Any]) -> str:
    from . import catalog as model_catalog

    profile_mode = any("profiles" in model for model in result["models"])
    prompt_label = (
        f"**{result['prompt_name']}** (`{result['prompt_sha256'][:12]}`)"
        if result.get("prompt_name")
        else f"`{result['prompt_sha256'][:12]}`"
    )
    lines = [
        f"# {result['benchmark']}",
        "",
        f"Run: `{result['run_id']}`  ",
        f"Time: {result['timestamp']}  ",
        f"Prompt: {prompt_label}",
        "",
    ]
    if note := _mock_evidence_note(result):
        lines.extend([note, ""])
    if profile_mode:
        lines.extend(
            [
                "| Model | Profile | Quality | Success | Latency p95 | TTFT p50 | Tokens/s p50 | Est. cost |",
                "|---|---|---:|---:|---:|---:|---:|---:|",
            ]
        )
    else:
        lines.extend(
            [
                "| Model | Success | Latency p50 | Latency p95 | TTFT p50 | Tokens/s p50 | Est. cost |",
                "|---|---:|---:|---:|---:|---:|---:|",
            ]
        )
    for model in result["models"]:
        if profile_mode:
            for profile in model["profiles"]:
                summary = profile["summary"]
                cost = (
                    None
                    if legacy_cost_evidence(result)
                    else summary["estimated_cost_usd"]
                )
                token_rate = summary["output_tokens_per_second"]["p50"]
                lines.append(
                    f"| {model['name']} | {profile['name']} "
                    f"| {summary['quality_score']:.0%} "
                    f"| {summary['success_rate']:.0%} "
                    f"| {format_seconds(summary['latency_seconds']['p95'])} "
                    f"| {format_seconds(summary['ttft_seconds']['p50'])} "
                    f"| {'n/a' if token_rate is None else f'{token_rate:.1f}'} "
                    f"| {'n/a' if cost is None else f'${cost:.6f}'} |"
                )
            continue
        summary = model["summary"]
        cost = None if legacy_cost_evidence(result) else summary["estimated_cost_usd"]
        token_rate = summary["output_tokens_per_second"]["p50"]
        token_rate_text = "n/a" if token_rate is None else f"{token_rate:.1f}"
        cost_text = "n/a" if cost is None else f"${cost:.6f}"
        lines.append(
            f"| {model['name']} | {summary['success_rate']:.0%} "
            f"| {format_seconds(summary['latency_seconds']['p50'])} "
            f"| {format_seconds(summary['latency_seconds']['p95'])} "
            f"| {format_seconds(summary['ttft_seconds']['p50'])} "
            f"| {token_rate_text} | {cost_text} |"
        )
    if result.get("pricing_warnings"):
        lines.extend(["", "## Pricing warnings", ""])
        for warning in result["pricing_warnings"]:
            lines.append(
                f"- {warning['provider']}/{warning['model']}: {warning['message']}"
            )
    coverage = result.get("pricing_coverage", {})
    summary = coverage.get("summary", {})
    if any(summary.get(status, 0) for status in ("undated", "unknown", "stale")):
        lines.extend(
            [
                "",
                "## Pricing coverage",
                "",
                (
                    f"{summary.get('priced', 0)}/{summary.get('billable', 0)} "
                    "billable selected models have dated current pricing."
                ),
            ]
        )
        for entry in coverage.get("models", []):
            if entry.get("status") == "priced":
                continue
            lines.append(
                f"- {entry['provider']}/{entry['model']}"
                f"{model_catalog.model_name_suffix(entry, coverage['models'])} "
                f"({entry['status']}): {entry['remediation']}"
            )
        if summary.get("exempt", 0):
            lines.append(f"{summary['exempt']} mock fixture(s) are pricing-exempt.")
    diagnostics = _contract_diagnostics(result)
    if diagnostics:
        lines.extend(["", "## Contract diagnostics", ""])
        lines.extend(diagnostics)
    lines.extend(["", *_markdown_pass_fail_dashboard(result)])
    lines.extend(executive_summary(result))
    return "\n".join(lines) + "\n"


def _terminal_table(
    headers: list[str], rows: list[list[str]], row_colors: list[str] | None = None
) -> list[str]:
    widths = [
        max(len(headers[index]), *(len(row[index]) for row in rows))
        if rows
        else len(headers[index])
        for index in range(len(headers))
    ]

    def border(left: str, middle: str, right: str) -> str:
        return left + middle.join("─" * (width + 2) for width in widths) + right

    def row_line(row: list[str]) -> str:
        return (
            "│ "
            + " │ ".join(value.ljust(widths[index]) for index, value in enumerate(row))
            + " │"
        )

    lines = [
        border("┌", "┬", "┐"),
        row_line(headers),
        border("├", "┼", "┤"),
    ]
    for index, row in enumerate(rows):
        line = row_line(row)
        color = row_colors[index] if row_colors else ""
        lines.append(f"{color}{line}\x1b[0m" if color else line)
    lines.append(border("└", "┴", "┘"))
    return lines


def console_report(
    result: dict[str, Any], color: bool = False, *, baseline_failed: bool = False
) -> str:
    """`baseline_failed`: the comparison with `--baseline` sets the exit code."""
    profile_mode = any("profiles" in model for model in result["models"])
    rows: list[list[str]] = []
    statuses: list[float] = []
    if profile_mode:
        headers = [
            "Model",
            "Profile",
            "Quality",
            "Reliable",
            "Latency p95",
            "TTFT p50",
            "Tok/s",
            "Est. cost",
        ]
        for model in result["models"]:
            for profile in model["profiles"]:
                summary = profile["summary"]
                cost = (
                    None
                    if legacy_cost_evidence(result)
                    else summary["estimated_cost_usd"]
                )
                rate = summary["output_tokens_per_second"]["p50"]
                reliability = summary.get("valid_output_rate", summary["success_rate"])
                rows.append(
                    [
                        model["name"],
                        profile["name"],
                        f"{summary.get('quality_score', 0):.0%}",
                        f"{reliability:.0%}",
                        format_seconds(summary["latency_seconds"]["p95"]),
                        format_seconds(summary["ttft_seconds"]["p50"]),
                        "n/a" if rate is None else f"{rate:.1f}",
                        "n/a" if cost is None else f"${cost:.6f}",
                    ]
                )
                statuses.append(reliability)
    else:
        headers = [
            "Model",
            "Valid",
            "Latency p50",
            "Latency p95",
            "TTFT p50",
            "Tok/s",
            "Est. cost",
        ]
        for model in result["models"]:
            summary = model["summary"]
            cost = (
                None if legacy_cost_evidence(result) else summary["estimated_cost_usd"]
            )
            rate = summary["output_tokens_per_second"]["p50"]
            rows.append(
                [
                    model["name"],
                    f"{summary.get('valid_output_rate', summary['success_rate']):.0%}",
                    format_seconds(summary["latency_seconds"]["p50"]),
                    format_seconds(summary["latency_seconds"]["p95"]),
                    format_seconds(summary["ttft_seconds"]["p50"]),
                    "n/a" if rate is None else f"{rate:.1f}",
                    "n/a" if cost is None else f"${cost:.6f}",
                ]
            )
            statuses.append(summary.get("valid_output_rate", summary["success_rate"]))

    colors = None
    if color:
        colors = [
            "\x1b[32m" if status == 1 else "\x1b[33m" if status > 0 else "\x1b[31m"
            for status in statuses
        ]

    def section(title: str) -> str:
        text = f"=== {title} ==="
        return f"\x1b[1;36m{text}\x1b[0m" if color else text

    decision = build_decision(result)
    state = decision.get("state", "unknown")
    exit_code = 0 if state == "pass" else constants.EXIT_CODES.get(state, 1)
    if baseline_failed:
        state, exit_code = f"{state}; baseline comparison: fail", 1
    warnings = decision.get("blocking_warnings", [])
    decision_lines = [f"Decision: {state} (exit {exit_code})"]
    if warnings:
        decision_lines.extend(
            ["Blocking warnings:", *[f"- {warning}" for warning in warnings]]
        )
    else:
        decision_lines.append("Blocking warnings: none.")

    mock_note = _mock_evidence_note(result)
    lines = [
        f"\x1b[1m{result['benchmark']}\x1b[0m" if color else result["benchmark"],
        f"Run {result['run_id']}  •  {result['timestamp']}",
        *([f"Prompt {result['prompt_name']}"] if result.get("prompt_name") else []),
        "",
        *([mock_note, ""] if mock_note else []),
        section("RESULTS"),
        *_terminal_table(headers, rows, colors),
        "",
        section("QUALITY GATE"),
        "Pass/fail dashboard",
        *_terminal_table(
            ["Model", "Result", "Failed tests"],
            _pass_fail_rows(result),
            [
                "\x1b[32m" if row[1] == "PASS" else "\x1b[31m"
                for row in _pass_fail_rows(result)
            ]
            if color
            else None,
        ),
        "",
        section("DECISION"),
        *decision_lines,
        "",
        section("EXECUTIVE SUMMARY"),
    ]
    diagnostics = _contract_diagnostics(result)
    if diagnostics:
        lines.extend(["", section("CONTRACT DIAGNOSTICS"), *diagnostics])
    for line in executive_summary(result)[3:]:
        if not line:
            lines.append("")
            continue
        lines.append(line.replace("**", ""))
    return "\n".join(lines) + "\n"


STALE_NOTE = "a stale snapshot row on an active model is a warning"


STALE_WARNING = f"{STALE_NOTE}; add --require-fresh-data to exit 3"


def _old_row_note(verdict: dict[str, Any]) -> str:
    """`retiring` does not say that its row is old, so text adds it."""
    age = verdict.get("data_age_days") or 0
    if verdict["status"] != "retiring" or age <= ROW_MAX_AGE_DAYS:
        return ""
    row = "snapshot row"
    if verdict.get("data_source") == "overlay":
        row = f"row in {model_data.active_label()}"
    return f"; {row} reviewed {verdict['as_of']} is older than {ROW_MAX_AGE_DAYS} days"


def retirement_phrase(verdict: dict[str, Any]) -> str:
    status = verdict["status"]
    if status in {"retired", "retiring"}:
        when = verdict.get("retirement_date", "(date not recorded)")
        replacement = verdict.get("replacement")
        chain = chain_text(verdict.get("replacement_chain"))
        tail = (
            f"replacement {chain or replacement}"
            if replacement
            else "no single replacement recorded"
        )
        alias = (
            f" (alias of {verdict['matched_id']})" if "matched_id" in verdict else ""
        )
        return f"{status} {when}, {tail}{alias}{_old_row_note(verdict)}"
    if status == "alias_unmapped":
        return f"alias_unmapped (candidates: {', '.join(verdict['alias_candidates'])})"
    if status == "stale":
        return f"snapshot stale ({verdict['reason']})"
    return status


def _retirement_brief(entry: dict[str, Any]) -> str:
    when = entry.get("retirement_date")
    brief = f"{entry['status']} {when}" if when else entry["status"]
    return brief + _old_row_note(entry)


def next_block(payload: dict[str, Any], entries: list[dict[str, Any]]) -> list[str]:
    """Commands plus one line per model that retires without a replacement."""
    commands = payload.get("next_commands", [])
    missing = list(
        dict.fromkeys(
            (entry["model"], entry["retirement"]["source_url"])
            for entry in entries
            if entry["retirement"]["status"] in {"retired", "retiring"}
            and "replacement" not in entry["retirement"]
        )
    )
    chains = list(
        dict.fromkeys(
            f"  {entry['model']}: replacement {text}"
            for entry in entries
            if entry["retirement"]["status"] in {"retired", "retiring"}
            and (text := chain_text(entry["retirement"].get("replacement_chain")))
        )
    )
    if not commands and not missing:
        return []
    lines = ["Next:"]
    lines.extend(f"  {command}" for command in commands)
    lines.extend(
        f"  {model}: no single replacement recorded; see {url}"
        for model, url in missing
    )
    lines.extend(chains)
    return lines


_AUDIT_MODEL_LIMIT = 10


_AUDIT_LOCATION_LIMIT = 3


_AUDIT_FILE_SELECTION = {
    "git": "Files: tracked by git, plus untracked files .gitignore does not exclude.",
    "filesystem": (
        "Files: every file under the path; .gitignore is not applied because {reason}."
    ),
    "file": "Files: the named file.",
}


_AUDIT_NOTHING_READ = {
    "git": "git lists no tracked or unignored source file under the path",
    "filesystem": "the path holds no source file outside skipped directories",
}


_AUDIT_NOTHING_UTF8 = "no selected file is readable UTF-8 text within the size limit"


_AUDIT_CI_EXIT = {
    0: "no referenced model has a retirement finding in the snapshot",
    1: "a referenced model is retired",
    3: "a referenced model is retiring or its snapshot row is stale",
}


_AUDIT_CI_NOTHING_READ = "no file was audited, so nothing is verified."


def counted(count: int, noun: str, plural: str | None = None) -> str:
    return f"{count} {noun if count == 1 else plural or noun + 's'}"


def _audit_ci_reason(
    code: int,
    unknown_ids: int,
    unmapped_ids: int,
    retiring_refs: int,
    runtime_built: int,
    unreadable: int = 0,
) -> str:
    notes = []
    base = _AUDIT_CI_EXIT[code]
    if code == 3 and (unmapped_ids or unreadable) and not retiring_refs:
        base = ""
    if code == 3 and unreadable:
        what = counted(
            unreadable, "selected file or folder", "selected files or folders"
        )
        notes.append(f"{what} could not be read")
    if code == 3 and unmapped_ids:
        notes.append(
            f"{counted(unmapped_ids, 'alias', 'aliases')} could not be mapped "
            "to a snapshot row"
        )
    notes.extend(_unverified_notes(unknown_ids, runtime_built))
    return "; ".join([part for part in [base, *notes] if part]) + "."


def _unverified_notes(unknown_ids: int, runtime_built: int) -> list[str]:
    """What an audit could not check, for the exit line."""
    notes = []
    if unknown_ids:
        notes.append(
            f"{counted(unknown_ids, 'reference')} "
            f"{'has' if unknown_ids == 1 else 'have'} no snapshot row and "
            f"{'is' if unknown_ids == 1 else 'are'} not verified"
        )
    if runtime_built:
        notes.append(
            f"{counted(runtime_built, 'runtime-built reference')} "
            f"{'is' if runtime_built == 1 else 'are'} not verified"
        )
    return notes


def _audit_exit_line(
    decision: str,
    ci: bool,
    audited: bool = True,
    unknown_ids: int = 0,
    unmapped_ids: int = 0,
    retiring_refs: int = 0,
    runtime_built: int = 0,
    exits_on: str | None = None,
    unreadable: int = 0,
) -> str:
    """`exits_on` is the decision `--ci` exits on when stale rows only warn."""
    code = constants.EXIT_CODES.get(exits_on or decision, 0)
    if exits_on == "pass" != decision:
        notes = [STALE_WARNING, *_unverified_notes(unknown_ids, runtime_built)]
        flag = "(--ci)" if ci else "— --ci also exits 0 on this decision"
        return f"Exit 0 {flag}: {'; '.join(notes)}."
    if ci:
        reason = (
            _audit_ci_reason(
                code,
                unknown_ids,
                unmapped_ids,
                retiring_refs,
                runtime_built,
                unreadable,
            )
            if audited
            else _AUDIT_CI_NOTHING_READ
        )
        return f"Exit {code} (--ci): {reason}"
    if code:
        return f"Exit 0 — add --ci to exit {code} on this decision."
    return "Exit 0 — --ci also exits 0 on this decision."


def _audit_groups(references: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """References grouped by model ID, most-referenced first, then first seen."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in references:
        groups.setdefault(item["model"], []).append(item)
    return sorted(groups.values(), key=len, reverse=True)


def _audit_group_lines(
    group: list[dict[str, Any]], show_all: bool, with_next: bool
) -> list[str]:
    verdict = group[0]["retirement"]
    lines = [
        (
            f"  {group[0]['model']} ({counted(len(group), 'reference')}) — "
            f"{retirement_phrase(verdict)}"
        )
    ]
    shown = group if show_all else group[:_AUDIT_LOCATION_LIMIT]
    lines.extend(f"    {item['path']}:{item['line']}" for item in shown)
    if len(group) > len(shown):
        lines.append(
            f"    {counted(len(group) - len(shown), 'more location')} — use --all"
        )
    if with_next:
        lines.append(f"    Next: {verdict.get('next_command', verdict['next_step'])}")
    return lines


def _audit_coverage_line(coverage: dict[str, int]) -> str:
    return (
        f"Coverage: {counted(coverage['found'], 'model reference')} found, "
        f"{coverage['unknown']} unknown, {coverage['runtime_built']} runtime-built, "
        f"{coverage['skipped']} skipped."
    )


def _audit_unknown_lines(references: list[dict[str, Any]], show_all: bool) -> list[str]:
    """The references the Decision line counts as unknown."""
    unknown = [i for i in references if i["retirement"]["status"] == "unknown"]
    if not unknown:
        return []
    named = [item for item in unknown if item["model"]]
    nameless = [item for item in unknown if not item["model"]]
    unpriced = sum(item["status"] == "pricing_unknown" for item in unknown)
    head = f"Unknown (no data): {counted(len(unknown), 'reference')}"
    if unpriced:
        head += f", {unpriced} also without a bundled price"
    if not show_all:
        return [f"{head} — use --all to list them."]
    lines = [f"{head}:"]
    for group in _audit_groups(named):
        lines.extend(_audit_group_lines(group, show_all, with_next=False))
    if nameless:
        lines.append(f"  name not shown ({counted(len(nameless), 'reference')})")
        lines.extend(f"    {item['path']}:{item['line']}" for item in nameless)
    return lines


def _audit_unresolved_lines(unresolved: list[dict[str, Any]]) -> list[str]:
    lines = []
    for heading, kind in (("Runtime-built:", "runtime_built"), ("Skipped:", "skipped")):
        places = [item for item in unresolved if item["kind"] == kind]
        if places:
            lines.append(heading)
            lines.extend(f"    {item['path']}:{item['line']}" for item in places)
    return lines


def _audit_verdicts(audit: dict[str, Any]) -> list[dict[str, Any]]:
    if not model_data.found():  # only `held_as` reads more, and only for such a file
        return [item["retirement"] for item in audit["references"]]
    return [{**item, **item["retirement"]} for item in audit["references"]]


def _calls_line(summary: dict[str, int]) -> str:
    breaking, review = summary["still_breaks"], summary["needs_review"]
    line = (
        f"Calls: {summary['found']} found; "
        f"{breaking} still {_verb(breaking, 'break')}, "
        f"{review} {_verb(review, 'need')} review, "
        f"{summary['swap_only']} {_verb(summary['swap_only'], 'need')} only the new ID"
    )
    if summary["ok"]:
        line += f", {summary['ok']} unchanged"
    if summary["files_not_parsed"]:
        files = counted(summary["files_not_parsed"], "Python file")
        line += f"; {files} not parsed, so not checked"
    return f"{line}."


def _verb(count: int, verb: str) -> str:
    return f"{verb}s" if count == 1 else verb


def _audit_call_lines(
    audit: dict[str, Any], show_all: bool, calls: list[Call] | None, today: date
) -> list[str]:
    summary = audit["call_summary"]
    if not summary["found"] and not summary["files_not_parsed"]:
        return []
    lines = [_calls_line(summary)]
    named = named_models(audit["references"], today)
    if note := overlay_line(audit["call_sites"], named, today, calls):
        lines.append(note)
    sites = audit["call_sites"]
    if note := old_data_line(sites):
        lines.append(note)
    lines.extend(leaving_target_lines(sites))
    if not show_all:  # what breaks first, then what a rule found may break
        sites = sorted(
            (site for site in sites if site["findings"] or "bundled" in site),
            key=lambda site: "still_breaks" != site.get("bundled", site)["result"],
        )
    shown = sites if show_all else sites[:_AUDIT_MODEL_LIMIT]
    if shown:
        lines.append("Call sites:" if show_all else "Calls with findings:")
    for site in shown:
        lines.extend(text_lines(site))
    hidden = audit["call_summary"]["found"] - len(shown)
    if hidden and not show_all:
        lines.append(f"{counted(hidden, 'more call')} — use --all")
    return lines


def held_calls(audit: dict[str, Any]) -> list[dict[str, Any]]:
    """The calls a models data file found by default cleared, which it may not."""
    if not model_data.found():
        return []
    return [site for site in audit["call_sites"] if "bundled" in site]


def held_text(sites: list[dict[str, Any]]) -> str:
    """Why those calls still set the exit code, and what lets the file decide."""
    names = sorted({site["model"] or "a model not shown" for site in sites})
    label = model_data.active_label()
    return (
        f"{counted(len(sites), 'call')} still {_verb(len(sites), 'break')} by the "
        f"bundled data ({', '.join(names)}); {label} was found by default and "
        f"cannot clear that, --models-data {label} can"
    )


def _call_site_exit_line(
    summary: dict[str, int],
    decision_line: str,
    decision_code: int,
    stale: bool,
    held: list[dict[str, Any]],
) -> str:
    """The one exit line under `--fail-on-call-sites`: its code and every cause."""
    breaking = summary["still_breaks"]
    # A held call is counted as breaking, not also under review.
    review = summary["needs_review"] - sum(
        site["result"] == "needs_review" for site in held
    )
    reviewed = (
        f"; {counted(review, 'call')} {_verb(review, 'need')} review" if review else ""
    )
    if not breaking and not held:
        return f"{decision_line.removesuffix('.')}{reviewed}."
    broken = f"{counted(breaking, 'call')} still {_verb(breaking, 'break')}"
    if held:
        broken = f"{broken}; {held_text(held)}" if breaking else held_text(held)
    if not decision_code:
        # A breaking call outranks a stale row, so no flag changes this exit.
        warned = f"; {STALE_NOTE}" if stale else ""
        return f"Exit 1 (--fail-on-call-sites): {broken}{reviewed}{warned}."
    reason = decision_line.partition(": ")[2].removesuffix(".")
    return f"Exit 1 (--ci): {reason}; {broken} (--fail-on-call-sites){reviewed}."


def audit_exits_on(
    audit: dict[str, Any], require_fresh: bool, today: date | None = None
) -> str:
    """The decision `--ci` exits on: stale rows only warn when all files were read."""
    strict = require_fresh or bool(audit["files_unreadable"])
    return ci_decision(audit["decision"], _audit_verdicts(audit), strict, today)


def audit_held_note(audit: dict[str, Any], today: date | None = None) -> str | None:
    return held_note(_audit_verdicts(audit), today or clock.today_utc())


def audit_exit_code(
    audit: dict[str, Any],
    fail_on_call_sites: bool,
    require_fresh: bool = False,
    today: date | None = None,
) -> int:
    """The `--ci` exit code: a breaking call outranks the retirement decision."""
    if fail_on_call_sites and (
        audit["call_summary"]["still_breaks"] or held_calls(audit)
    ):
        return 1
    exits_on = audit_exits_on(audit, require_fresh, today)
    return constants.EXIT_CODES.get(exits_on, 0)


def format_audit_source(
    audit: dict[str, Any],
    show_all: bool = False,
    ci: bool = False,
    require_fresh: bool = False,
    fail_on_call_sites: bool = False,
    calls: list[Call] | None = None,
    today: date | None = None,
) -> str:
    """`calls` are what the audit's `call_sites` were judged from."""
    today = today or clock.today_utc()
    files_lines = [
        _AUDIT_FILE_SELECTION[audit["file_selection"]].format(
            reason=audit["file_selection_reason"]
        )
    ]
    unreadable = audit["files_unreadable"]
    if unreadable:
        files_lines.append(
            f"Not audited: {counted(unreadable, 'file or folder', 'files or folders')} "
            "that could not be opened or read as UTF-8 text, or over the size limit."
        )
    if not audit["files_scanned"]:
        why = (
            _AUDIT_NOTHING_UTF8
            if unreadable
            else _AUDIT_NOTHING_READ[audit["file_selection"]]
        )
        lines = [
            f"Decision: inconclusive — nothing was audited: {why}. "
            + oldest_row_age(today),
            _audit_exit_line(audit["decision"], ci, audited=False),
            *files_lines,
        ]
        return "\n".join(lines) + "\n"
    references = audit["references"]
    statuses = [item["retirement"]["status"] for item in references]
    retired = statuses.count("retired")
    retiring = statuses.count("retiring") + statuses.count("stale")
    unknown = statuses.count("unknown")
    unmapped = statuses.count("alias_unmapped")
    unmapped_ids = len(
        {
            item["model"]
            for item, verdict in zip(references, _audit_verdicts(audit))
            if "alias_unmapped" in {verdict["status"], held_as(verdict, today)}
        }
    )
    decision = audit["decision"]
    if decision == "none":
        why = "no reference is in the retirement snapshot"
        if unknown:
            total = counted(len(references), "model reference")
            has = "has" if unknown == 1 else "have"
            why = f"{unknown} of {total} {has} no snapshot row"
        decision = f"none ({why})"
    lines = [
        (
            f"Decision: {decision} — {counted(audit['files_scanned'], 'file')} "
            f"audited; {counted(len(references), 'model reference')}: "
            f"{retired} retired, {retiring} retiring or stale, {unknown} unknown"
            f"{f', {unmapped} alias unmapped' if unmapped else ''}. "
            f"{oldest_row_age(today)}"
        ),
        _audit_exit_line(
            audit["decision"],
            ci,
            True,
            unknown,
            unmapped_ids,
            retiring
            - (
                0
                if require_fresh
                else sum(map(is_stale_warning, _audit_verdicts(audit)))
            ),
            audit["coverage"]["runtime_built"],
            audit_exits_on(audit, require_fresh, today),
            unreadable,
        ),
        *files_lines,
        _audit_coverage_line(audit["coverage"]),
        *_audit_call_lines(audit, show_all, calls, today),
    ]
    if held := audit_held_note(audit, today):
        lines[1] = f"{lines[1].removesuffix('.')}; {held}."
    if fail_on_call_sites:
        code = audit_exit_code(audit, False, require_fresh, today)
        exits_on = audit_exits_on(audit, require_fresh, today)
        lines[1] = _call_site_exit_line(
            audit["call_summary"],
            lines[1],
            code,
            exits_on == "pass" != audit["decision"],
            held_calls(audit),
        )
    retired_groups = _audit_groups(
        [item for item in references if item["retirement"]["status"] == "retired"]
    )
    retiring_groups = _audit_groups(
        [
            item
            for item in references
            if item["retirement"]["status"] in {"retiring", "stale"}
        ]
    )
    limit = len(retired_groups) + len(retiring_groups)
    if not show_all:
        limit = min(limit, _AUDIT_MODEL_LIMIT)
    retired_shown = retired_groups[:limit]
    retiring_shown = retiring_groups[: limit - len(retired_shown)]
    for heading, shown in (
        ("Retired:", retired_shown),
        ("Retiring or stale:", retiring_shown),
    ):
        if shown:
            lines.append(heading)
        for group in shown:
            lines.extend(_audit_group_lines(group, show_all, with_next=True))
    unmapped_groups = _audit_groups(
        [
            item
            for item in references
            if item["retirement"]["status"] == "alias_unmapped"
        ]
    )
    if unmapped_groups:
        lines.append("Alias not mapped:")
        for group in unmapped_groups:
            lines.extend(_audit_group_lines(group, show_all, with_next=True))
    hidden_retired = len(retired_groups) - len(retired_shown)
    hidden_retiring = len(retiring_groups) - len(retiring_shown)
    if hidden_retired or hidden_retiring:
        lines.append(
            f"{counted(hidden_retired + hidden_retiring, 'more model')} "
            f"({hidden_retired} retired, {hidden_retiring} retiring or stale) "
            "— use --all"
        )
    lines.extend(_audit_unknown_lines(references, show_all))
    unpriced = [
        item
        for item in audit["findings"]
        if item["retirement"]["status"]
        not in {"retired", "retiring", "stale", "alias_unmapped", "unknown"}
    ]
    unpriced_groups = _audit_groups(unpriced)
    if unpriced and show_all:
        lines.append("Pricing unknown, no retirement finding:")
        for group in unpriced_groups:
            lines.extend(_audit_group_lines(group, show_all, with_next=False))
    elif unpriced:
        lines.append(
            "Pricing unknown, no retirement finding: "
            f"{counted(len(unpriced), 'reference')} to "
            f"{counted(len(unpriced_groups), 'model ID')} — use --all to list them."
        )
    if show_all:
        lines.extend(_audit_unresolved_lines(audit["unresolved"]))
    verdicts = [item["retirement"] for item in references]
    lines.extend(
        dict.fromkeys(
            f"Overlay: {message}"
            for item in references
            if (
                message := cleared_retirement(
                    f"{item['provider']}:{item['model']}", item["retirement"]
                )
            )
        )
    )
    append_expiry_notice(lines, selected_snapshot(verdicts), verdicts, today)
    return "\n".join(lines) + "\n"


def _expiring_overlay(
    snapshot: dict[str, Any], verdicts: list[dict[str, Any]]
) -> str | None:
    """The overlay file's label when its row sets the snapshot's last valid day."""
    overlay = model_data.active()
    if overlay is None or not snapshot.get("valid_until"):
        return None
    valid_until = date.fromisoformat(snapshot["valid_until"])
    oldest = (valid_until - timedelta(days=ROW_MAX_AGE_DAYS)).isoformat()
    answers = any(
        verdict.get("data_source") == "overlay"
        and verdict["status"] != "retired"
        and verdict.get("as_of") == oldest
        for verdict in verdicts
    )
    return overlay.label if answers else None


def append_expiry_notice(
    lines: list[str],
    snapshot: dict[str, Any],
    verdicts: list[dict[str, Any]],
    today: date | None = None,
) -> None:
    notice = expiry_notice(
        snapshot, today or clock.today_utc(), _expiring_overlay(snapshot, verdicts)
    )
    if notice:
        lines.append(notice)


def _limit_lines(limits: dict[str, Any] | None) -> list[str]:
    if limits is None:
        return []
    caps = []
    if limits["max_requests"] is not None:
        caps.append(f"max_requests {limits['max_requests']}")
    if limits["max_estimated_cost_usd"] is not None:
        caps.append(
            f"max_estimated_cost_usd ${float(limits['max_estimated_cost_usd']):.6f}"
        )
    return [
        *([f"Limits: {'; '.join(caps)}"] if caps else []),
        *(f"Limit breach: {violation}" for violation in limits["violations"]),
    ]


def format_dry_run_plan(plan: dict[str, Any], today: date | None = None) -> str:
    from . import catalog as model_catalog
    from . import plan as planning

    today = today or clock.today_utc()
    if len(plan["models"]) <= 10:
        models = ", ".join(
            model_catalog.model_label(model, plan["models"]) for model in plan["models"]
        )
    else:
        providers = Counter(
            model.get("provider", "openai_compatible") for model in plan["models"]
        )
        summary = ", ".join(
            f"{provider}: {count}" for provider, count in providers.items()
        )
        models = f"{len(plan['models'])} selected ({summary})"
    estimated_cost = plan["estimated_cost_usd"]
    maximum_cost = plan["maximum_estimated_cost_usd"]
    cost = (
        "unavailable"
        if estimated_cost is None
        else f"${estimated_cost:.6f} nominal"
        + ("" if maximum_cost is None else f"; up to ${maximum_cost:.6f}")
    )
    lines = [
        f"=== RUN PLAN === {oldest_row_age(today)}",
        f"Benchmark: {planning.plan_benchmark(plan)}",
        f"Models: {models}",
        f"Tests: {', '.join(plan['tests'])}",
        (
            f"Requests: {plan['requests']} nominal; up to "
            f"{plan['possible_requests']} with {plan['retry_max_attempts']} attempts"
        ),
        f"Cost: {cost}",
        *_limit_lines(plan.get("budget_limits")),
        f"Stop on: {plan['stop_on'] if plan['stop_on'] not in (None, 'none') else 'never'}",
        f"Saved responses: {plan['save_responses']}",
    ]
    coverage = plan.get("pricing_coverage", {})
    ignored = [
        w for w in plan["pricing_warnings"] if w.get("code") == "owner_price_ignored"
    ]
    if coverage and ignored:
        lines.append("Pricing warnings:")
        lines.extend(f"- {w['provider']}/{w['model']}: {w['message']}" for w in ignored)
    if plan["pricing_warnings"] and not coverage:
        warning_count = len(plan["pricing_warnings"])
        lines.append(f"Pricing warnings: {warning_count} models need pricing review.")
        lines.extend(
            f"- {warning['model']}: {warning['message']}"
            for warning in plan["pricing_warnings"][:10]
        )
        if warning_count > 10:
            lines.append(f"- ... and {warning_count - 10} more (use --json for all)")
    if plan["configuration_warnings"]:
        lines.append("Configuration warnings:")
        lines.extend(
            f"- {warning['provider']}/{warning['model']}: {warning['message']}"
            for warning in plan["configuration_warnings"]
        )
    summary = coverage.get("summary", {})
    if any(summary.get(status, 0) for status in ("undated", "unknown", "stale")):
        lines.append(
            "Pricing coverage: "
            f"{summary.get('priced', 0)}/{summary.get('billable', 0)} billable "
            "selected models have dated current pricing."
        )
        if summary.get("exempt", 0):
            lines.append(f"{summary['exempt']} mock fixture(s) are pricing-exempt.")
        lines.extend(
            f"- {entry['provider']}/{entry['model']}"
            f"{model_catalog.model_name_suffix(entry, coverage['models'])} ({entry['status']}): "
            f"{entry['remediation']}"
            for entry in coverage.get("models", [])
            if entry.get("status") != "priced"
        )
    retirements = plan.get("retirements", {})
    summary_counts = retirements.get("summary", {})
    verdicts = (
        planning.output_retirements(plan, today) if retirements.get("models") else []
    )
    flagged = [
        entry
        for entry in verdicts
        if entry["status"] in {"retired", "retiring", "stale", "alias_unmapped"}
    ]
    if flagged:
        unmapped = summary_counts.get("alias_unmapped", 0)
        lines.append(
            "Retirements: "
            f"{summary_counts.get('retired', 0)} retired; "
            f"{summary_counts.get('retiring', 0) + summary_counts.get('stale', 0)} "
            f"retiring or stale; {summary_counts.get('unknown', 0)} unknown"
            f"{f'; {unmapped} alias unmapped' if unmapped else ''}."
        )
        for entry in flagged:
            lines.append(
                f"- {entry['provider']}/{entry['model']}: {_retirement_brief(entry)} — "
                f"{entry['next_step']}"
            )
        lines.extend(
            next_block(
                retirements, [{"model": e["model"], "retirement": e} for e in flagged]
            )
        )
    append_expiry_notice(
        lines, retirements.get("snapshot", {}), retirements.get("models", []), today
    )
    lines.extend(
        f"Overlay: {message}"
        for entry in verdicts
        if (
            message := cleared_retirement(
                f"{entry['provider']}:{entry['model']}", entry
            )
        )
    )
    return "\n".join(lines) + "\n"


def format_verify(report: dict[str, Any]) -> str:
    integrity = report["integrity"]
    freshness = report["freshness"]
    result = report["result"] or "unknown result"
    state = "intact" if integrity["ok"] else "broken"
    lines = [
        f"Verify: integrity {state}; freshness {freshness['state']}.",
        f"Record:    {report['record']} ({result})",
    ]
    lines.append(f"Integrity: {'intact' if integrity['ok'] else 'broken'}")
    lines.extend(f"           - {problem}" for problem in integrity["problems"])
    subject_states = {
        "matches": "matches",
        "differs": "changed since the check",
        "absent": "not present, not checked",
    }
    for subject in integrity["subjects"]:
        lines.append(
            f"Subject:   {subject['role']} {subject['name']}: "
            f"{subject_states[subject['state']]}"
        )
    lines.extend(f"Route:     {describe_route(route)}" for route in report["routes"])
    if freshness["state"] == "unknown":
        lines.append("Freshness: unknown — the record has no valid checkedAt")
    else:
        age = freshness["age_days"]
        lines.append(
            f"Freshness: {freshness['state']} — checked {freshness['checked_at'][:10]}, "
            f"{age} day{'' if age == 1 else 's'} ago; fresh until "
            f"{freshness['valid_until']} (limit {freshness['max_age_days']} days)"
        )
    for route in freshness["retired_routes"]:
        retired = (
            f"retired on {route['retirement_date']}"
            if route["retirement_date"]
            else "listed as retired"
        )
        lines.append(f"           - {route['provider']}:{route['model']} {retired}")
    origin = (
        f"GitHub Actions {report['url']}"
        if report["origin"] == "github-actions"
        else "local, no CI run identity"
        if report["origin"] == "local"
        else "unknown"
    )
    lines.append(f"Origin:    {origin}")
    if report["origin"] == "local":
        lines.append("Repository: none — a local record")
    elif report["repository"] is not None:
        lines.append(f"Repository: {report['repository']} on {report['server_url']}")
    lines.append(
        f"Snapshot:  retirement snapshot {report['retirement_snapshot']} (this verifier)"
    )
    lines.append(f"Signature: {report['signature']}")
    return "\n".join(redaction.printable(line) for line in lines) + "\n"


# Bandit B105 misreads the "pass" key as a hard-coded password; without the
# suppression, `make audit` fails.
GATE_EXIT_CODES = {"pass": 0, "blocked": 1, "undecided": 3}  # nosec B105


_GATE_HEADLINES = {
    # B105 misreads the "pass" key as a password.
    "pass": "pass — a fresh passing preflight matches this contract.",  # nosec B105
    "blocked": "blocked — no fresh passing preflight for this contract.",
    "undecided": "cannot decide — an input is missing or could not be read.",
}


def format_gate(report: dict[str, Any]) -> str:
    lines = [
        f"Gate: {_GATE_HEADLINES[report['decision']]}",
        f"Why:  {report['why']}",
    ]
    for number, step in enumerate(report["next"], 1):
        lines.append(f"{'Next: ' if number == 1 else '      '}{number}. {step}")
    lines.append(f"Exit {GATE_EXIT_CODES[report['decision']]}.")
    return "\n".join(redaction.printable(line) for line in lines) + "\n"
