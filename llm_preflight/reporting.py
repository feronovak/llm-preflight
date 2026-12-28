"""Safe, offline renderers for saved benchmark results."""

from __future__ import annotations

import html
import math
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, cast

from . import clock, constants, model_data, redaction
from . import decision as decisions
from .call_sites import (
    leaving_target_lines,
    named_models,
    old_data_line,
    overlay_line,
    text_lines,
)
from .decision import build_decision, legacy_cost_evidence, summary_entries
from .pricing import lacks_rate_for_possible_write
from .providers import (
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
from .scan.calls import Call

if TYPE_CHECKING:
    from .shapes import (
        AuditReference,
        AuditReport,
        Decision,
        GateReport,
        ModelSummary,
        Plan,
        Result,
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


def _validate_result(result: Any) -> Result:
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
    if "valid_output_rate" in summary and _rate(summary["valid_output_rate"]) is None:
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


def _latency(summary: Mapping[str, Any], percentile: str) -> float | None:
    latency = summary.get("latency_seconds", {})
    if not isinstance(latency, dict):
        return None
    return _number(latency.get(percentile))


def _model_rows(result: Result) -> list[dict[str, Any]]:
    rows = []
    for model in result["models"]:
        for index, (profile, summary) in enumerate(summary_entries(model), 1):
            if not isinstance(summary, dict):
                continue
            rows.append(
                {
                    "model": _model_id(model, result["models"]),
                    "profile": "" if profile is None else f"profile {index}",
                    "requests": _number(summary.get("requests")),
                    "failed": _number(summary.get("failed")),
                    "contract_failures": _number(summary.get("contract_only_failures")),
                    "valid_rate": _rate(summary.get("valid_output_rate")),
                    "success_rate": _rate(summary.get("success_rate")),
                    "latency_p50": _latency(summary, "p50"),
                    "latency_p95": _latency(summary, "p95"),
                    "input_tokens": _usage_value(summary, "input_tokens"),
                    "output_tokens": _usage_value(summary, "output_tokens"),
                    "cost": _number(summary.get("estimated_cost_usd")),
                }
            )
    return rows


def _usage_value(summary: Mapping[str, Any], field: str) -> float | None:
    if summary.get("cost_coverage", {}).get("unobserved_retry_requests", 0):
        return None
    coverage = summary.get("usage_coverage")
    if isinstance(coverage, dict) and coverage.get(field, 0) < summary.get(
        "requests", 0
    ):
        return None
    return _number(summary.get(field))


def _decision(result: Result) -> tuple[str, str]:
    # Recompute from the schema-v1 evidence; never render free-form decision text.
    decision = build_decision(result)
    state = decision.get("state", "inconclusive")
    reason = decision.get("reason_code", "unknown")
    return _text(state, 24), _text(reason, 60)


def _comparability(result: Result) -> tuple[str, list[str], str]:
    from .compare import only_inconclusive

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
        if comparability != "compatible" or only_inconclusive(baseline)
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


def _pricing_rows(result: Result) -> list[dict[str, str]]:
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


def _format_cost(value: float | None) -> str:
    return "n/a" if value is None else f"${value:.6f}"


def _row_label(row: dict[str, Any], model: str) -> str:
    return f"{model} ({row['profile']})" if row["profile"] else model


def _total_cost_text(data: dict[str, Any], separator: str) -> str:
    text = _format_cost(data["cost"])
    if data["priced_cost"] is not None:
        subtotal = _format_cost(data["priced_cost"])
        text += f"{separator}Known cost subtotal: {subtotal} (incomplete)"
    return text


def _provenance(
    item: dict[str, str], escape: Callable[[str], str], model_markup: str
) -> str:
    """One pricing provenance entry; `model_markup` wraps the escaped model."""
    facts = "; ".join(escape(item[key]) for key in ("status", "source", "as_of"))
    return f"{model_markup.format(escape(item['model']))}: {facts}"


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
        label = _row_label(row, _markdown_text(row["model"]))
        tokens = f"{_format_number(row['input_tokens'], 0)}/{_format_number(row['output_tokens'], 0)}"
        lines.append(
            f"| `{label}` | {_format_percent(row['valid_rate'])} | "
            f"{_format_number(row['requests'], 0)} | "
            f"{_format_number(row['latency_p95'])}s | {tokens} | "
            f"{_format_cost(row['cost'])} |"
        )
    lines.extend(
        [
            "",
            (
                f"Requests: {_format_number(data['requests'], 0)} · "
                f"Contract-only failures: {_format_number(data['contract_failures'], 0)} · "
                f"Usage: {_format_number(data['input_tokens'], 0)} input / "
                f"{_format_number(data['output_tokens'], 0)} output tokens · "
                f"Estimated cost: {_total_cost_text(data, ' · ')}"
            ),
            "",
            "Pricing provenance:",
        ]
    )
    if data["pricing"]:
        lines.extend(
            f"- {_provenance(item, _markdown_text, '`{}`')}" for item in data["pricing"]
        )
    else:
        lines.append("- No pricing provenance recorded.")
    lines.extend(
        [
            "",
            _LIMITATIONS,
            "",
        ]
    )
    return "\n".join(lines)


_HTML_STYLE = """body { font: 16px/1.5 system-ui, sans-serif; margin: 2rem auto; max-width: 72rem; padding: 0 1rem; color: #17202a; }
h1, h2 { line-height: 1.2; }
.decision { border-left: .35rem solid #6b46c1; padding: .75rem 1rem; background: #f5f1ff; }
table { border-collapse: collapse; width: 100%; }
th, td { border-bottom: 1px solid #d8dee8; padding: .6rem; text-align: left; }
th { background: #f4f6f8; }
code { overflow-wrap: anywhere; }
.limitations { color: #485563; }
"""


_LIMITATIONS = (
    "Limitations: results reflect this configured workload and provider route; "
    "small samples are directional, not a universal model ranking."
)


def _html_row(row: dict[str, Any]) -> str:
    cell = html.escape
    return (
        "<tr>"
        f'<th scope="row">{cell(_row_label(row, row["model"]))}</th>'
        f"<td>{cell(_format_percent(row['valid_rate']))}</td>"
        f"<td>{cell(_format_number(row['requests'], 0))}</td>"
        f"<td>{cell(_format_number(row['latency_p50']))} / {cell(_format_number(row['latency_p95']))} s</td>"
        f"<td>{cell(_format_number(row['input_tokens'], 0))} / {cell(_format_number(row['output_tokens'], 0))}</td>"
        f"<td>{cell(_format_cost(row['cost']))}</td>"
        "</tr>"
    )


def _html_decision(data: dict[str, Any]) -> str:
    escaped = html.escape
    regressions = (
        "<p>Baseline regressions: " + escaped(", ".join(data["regressions"])) + "</p>"
        if data["regressions"]
        else ""
    )
    return f"""<section class="decision" aria-label="Decision">
<h2>Decision: {escaped(data["decision"])}</h2>
<p>Reason: <code>{escaped(data["reason"])}</code></p>
<p>Comparability: {escaped(data["comparability"])}</p>
<p>Baseline comparison: {escaped(data["baseline_state"])}</p>
{regressions}
</section>"""


def _html_results(data: dict[str, Any]) -> str:
    escaped = html.escape
    rows = "".join(map(_html_row, data["models"])) or (
        '<tr><td colspan="6">No model measurements recorded.</td></tr>'
    )
    return f"""<h2>Results</h2>
<p>Contract validity: {escaped(_format_percent(data["valid_rate"]))}; contract-only failures: {escaped(_format_number(data["contract_failures"], 0))}</p>
<table>
<thead><tr><th>Provider/model</th><th>Contract validity</th><th>Requests</th><th>Latency p50 / p95</th><th>Input / output tokens</th><th>Estimated cost</th></tr></thead>
<tbody>{rows}</tbody>
</table>"""


def _html_totals(data: dict[str, Any]) -> str:
    escaped = html.escape
    legacy_note = (
        "<p>Legacy artifact: cost completeness is unverified.</p>"
        if data["legacy_cost_evidence"]
        else ""
    )
    return f"""<h2>Totals</h2>
{legacy_note}
<p>Requests: {escaped(_format_number(data["requests"], 0))}; usage: {escaped(_format_number(data["input_tokens"], 0))} input / {escaped(_format_number(data["output_tokens"], 0))} output tokens; estimated cost: {escaped(_total_cost_text(data, "; "))}</p>"""


def _html_provenance(data: dict[str, Any]) -> str:
    items = "".join(
        f"<li>{_provenance(item, html.escape, '<code>{}</code>')}</li>"
        for item in data["pricing"]
    )
    return f"""<h2>Pricing provenance</h2>
<ul>{items or "<li>No pricing provenance recorded.</li>"}</ul>"""


def render_report_html(payload: Any) -> str:
    """Render a self-contained offline report from a schema-v1 result."""
    data = _report_data(payload)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LLM Preflight report</title>
<style>
{_HTML_STYLE}</style>
</head>
<body>
<h1>LLM Preflight report</h1>
{_html_decision(data)}
{_html_results(data)}
{_html_totals(data)}
{_html_provenance(data)}
<p class="limitations">{_LIMITATIONS}</p>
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


def _profile_failed(summary: ModelSummary, unrated: float) -> bool:
    """`unrated` is the rate of a summary that records none."""
    return bool(
        summary.get("failed", 0) or summary.get("valid_output_rate", unrated) < 1
    )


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
        if _profile_failed(
            profile["summary"], profile["summary"].get("success_rate", 0)
        )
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


def _mock_evidence_note(result: Result) -> str:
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


def _ranked_metrics(result: Result) -> list[dict[str, Any]]:
    """Ranking metrics, with no cost where the evidence cannot show it complete."""
    legacy = legacy_cost_evidence(result)
    ranked = []
    for model in result["models"]:
        item = _ranking_metrics(model)
        warmup = model.get("warmup_summary", {})
        if legacy or (
            warmup.get("requests", 0) and warmup.get("estimated_cost_usd") is None
        ):
            item["cost"] = None
        ranked.append(item)
    return ranked


def _live_metrics(
    result: Result, metrics: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The metrics a provider ranking may use: none from a mock row or run."""
    if result.get("pricing_coverage", {}).get("summary", {}).get("billable") == 0:
        return []
    return [
        item
        for model, item in zip(result["models"], metrics, strict=True)
        if model.get("provider") != "mock"
    ]


def _fastest_line(timed: list[dict[str, Any]]) -> str:
    if not timed:
        return "- Fastest: unavailable; no model passed every selected test."
    fastest = min(timed, key=lambda item: item["latency"])
    return f"- Fastest: **{fastest['name']}** — {fastest['latency']:.3f}s mean latency."


def _cheapest_line(priced: list[dict[str, Any]], warnings: list[str]) -> str:
    if warnings:
        return "- Cheapest: unavailable; resolve blocking evidence warnings."
    if not priced:
        return "- Cheapest: unavailable; no priced model passed every selected test."
    cheapest = min(priced, key=lambda item: item["cost"])
    return (
        f"- Cheapest: **{cheapest['name']}** — ${cheapest['cost']:.6f} estimated total."
    )


def _value_score(item: dict[str, Any], min_latency: float, min_cost: float) -> float:
    speed = (
        1.0
        if item["latency"] == 0
        else min_latency / item["latency"]
        if min_latency > 0
        else 0.0
    )
    cost = min_cost / item["cost"] if item["cost"] else 1.0
    return float((item["reliability"] + speed + cost) / 3)


def _value_lines(candidates: list[dict[str, Any]]) -> list[str]:
    min_latency = min(item["latency"] for item in candidates)
    min_cost = min(item["cost"] for item in candidates)
    score, best = max(
        ((_value_score(item, min_latency, min_cost), item) for item in candidates),
        key=lambda scored: scored[0],
    )
    return [
        f"- Best value: **{best['name']}** — {score:.0%} composite score.",
        (
            f"- Recommended: **{best['name']}** — passed every selected test and "
            "led the qualified value ranking."
        ),
    ]


def _no_value_lines(mock_only: bool, warnings: list[str]) -> list[str]:
    if mock_only:
        return ["- Recommended: unavailable; mock results are local test data."]
    if warnings:
        return [
            "- Best value: unavailable; resolve blocking evidence warnings.",
            "- Recommended: unavailable; evidence is incomplete.",
        ]
    return [
        "- Best value: unavailable; no priced model passed every selected test.",
        "- Recommended: unavailable; no priced model passed every selected test.",
    ]


def _excluded_lines(metrics: list[dict[str, Any]]) -> list[str]:
    details = "; ".join(
        f"**{item['name']}** (failed: {', '.join(item['failed_tests'])})"
        for item in metrics
        if item["requests"] and not item["qualified"]
    )
    return [f"- Excluded from recommendations: {details}."] if details else []


def _cost_coverage_keys(model: dict[str, Any]) -> set[str]:
    return {
        key
        for phase in ("summary", "warmup_summary")
        for key in model.get(phase, {}).get("cost_coverage", {})
    }


def _lacks_a_write_rate(result: Result) -> bool:
    """Whether a reply with no write count met a price with no write rate."""
    ledger = result.get("pricing_ledger")
    prices = {
        (entry.get("provider"), entry.get("model")): entry
        for entry in (ledger if isinstance(ledger, list) else [])
        if isinstance(entry, dict)
    }
    return any(
        lacks_rate_for_possible_write(sample, prices[key])
        for model in result.get("models", [])
        if (key := (model.get("provider"), model.get("model"))) in prices
        for sample in model.get("samples", [])
    )


def _unavailable_reason(result: Result) -> str:
    """Why there is no total cost: the first row that applies."""
    keyed = [(model, _cost_coverage_keys(model)) for model in result.get("models", [])]
    keys = {key for _model, model_keys in keyed for key in model_keys}
    tier_unpriced = [
        model for model, model_keys in keyed if "unpriced_tier_requests" in model_keys
    ]
    coverage = result.get("cost_coverage", {})
    rows: tuple[tuple[object, str], ...] = (
        (legacy_cost_evidence(result), "legacy cost completeness is unverified"),
        (
            coverage.get("missing_usage_requests", 0),
            "missing usage prevents complete cost evidence",
        ),
        (
            coverage.get("unobserved_retry_requests", 0),
            "unobserved retry usage prevents complete cost evidence",
        ),
        (
            any(has_openrouter_suffix(model, "nitro") for model in tier_unpriced),
            (
                "no price is known for the service tier; the `:nitro` model suffix can "
                "use a priority endpoint, so check it, any `service_tier`, `serviceTier` or "
                "`speed`, and any tier endpoint in `provider.order` or `provider.only` "
                "against `pricing_metadata.service_tier`"
            ),
        ),
        (
            any(map(on_openrouter, tier_unpriced)),
            (
                "no price is known for the service tier; check `service_tier`, "
                "`serviceTier`, `speed` and any tier endpoint in `provider.order` or "
                "`provider.only` against `pricing_metadata.service_tier`"
            ),
        ),
        (
            "unpriced_tier_requests" in keys,
            (
                "no price is known for the service tier; check `service_tier`, "
                "`serviceTier` or `speed` against `pricing_metadata.service_tier`"
            ),
        ),
        (
            "unpriced_hosted_tool_requests" in keys,
            (
                "the fee for hosted search or a tool the provider runs is not known; run "
                "without it for a known cost"
            ),
        ),
        (
            "unpriced_cache_lifetime_requests" in keys,
            (
                "no price is known for cache writes with a longer lifetime; leave out "
                "the `ttl` or `prompt_cache_retention`, or set a `user override` price with "
                "the write rate for that lifetime"
            ),
        ),
        (
            "unpriced_one_hour_requests" in keys,
            "1h cache writes cannot be priced at the bundled 5-minute write rate",
        ),
        (
            "unreported_cache_write_requests" in keys,
            (
                "the reply gave no cache-write count after the request asked for a "
                "write; keep the request from writing to the cache, or set a `user "
                "override` price with the input and cache-write rates both at the "
                "write rate"
            ),
        ),
        (
            _lacks_a_write_rate(result),
            (
                "the reply gave no cache-write count and the price states no write "
                "rate; add `cache_write_input_cost_per_million` to the price or, "
                "where the model allows it, turn writes off"
            ),
        ),
    )
    return next(
        (reason for applies, reason in rows if applies),
        "one or more models lack pricing",
    )


def _cost_line(result: Result) -> str:
    total_cost = result.get("total_estimated_cost_usd")
    priced_cost = result.get("priced_cost_usd")
    if legacy_cost_evidence(result):
        total_cost = priced_cost = None
    if total_cost is None:
        line = f"- Estimated cost: unavailable; {_unavailable_reason(result)}."
        if priced_cost is not None:
            line += f" Known cost subtotal: **${priced_cost:.6f}** including warmups."
        return line
    line = f"- Estimated cost: **${total_cost:.6f}** including warmups"
    if result.get("cost_confidence") != "partial":
        return f"{line}."
    unpriced = ", ".join(
        model.get("name", model.get("model", "unknown"))
        for model in result.get("unpriced_models", [])
    )
    return f"{line}; partial because pricing is unknown for {unpriced}."


def executive_summary(result: Result, decision: Decision | None = None) -> list[str]:
    """`decision` is `build_decision(result)`, from a caller that already has it."""
    if cancelled := result.get("cancelled"):
        return _stopped_summary(cancelled)
    decision = decision or build_decision(result)
    warnings = decision["blocking_warnings"]
    metrics = _ranked_metrics(result)
    live = _live_metrics(result, metrics)
    mock_only = bool(metrics) and not live
    qualified = [item for item in live if item["qualified"] and item["requests"]]
    timed = [item for item in qualified if item["latency"] is not None]
    priced = [item for item in qualified if item["cost"] is not None and not warnings]
    candidates = [item for item in priced if item["latency"] is not None]
    lines = ["", "## Executive summary", "", f"- Decision: **{decision['state']}**."]
    if note := _mock_evidence_note(result):
        lines.append(f"- {note}")
    if mock_only:
        passed = sum(item["qualified"] for item in metrics)
        lines.append(
            f"- Local tests: {passed}/{len(metrics)} models passed every selected test."
        )
    else:
        lines.extend(f"- Blocking evidence: {warning}" for warning in warnings)
        lines.extend([_fastest_line(timed), _cheapest_line(priced, warnings)])
    lines.extend(
        _value_lines(candidates) if candidates else _no_value_lines(mock_only, warnings)
    )
    lines.extend(_excluded_lines(metrics))
    lines.append(_cost_line(result))
    if mock_only:
        lines.append(
            "- Next: create a provider config, then review --contract-check and --dry-run."
        )
    elif warnings:
        lines.append(f"- Next (no requests): {decision['safe_next_command']}")
    if candidates:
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
        if _profile_failed(profile["summary"], 1)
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


def _pass_fail_rows(result: Result) -> list[list[str]]:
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


def _markdown_pass_fail_dashboard(result: Result) -> list[str]:
    rows = _pass_fail_rows(result)
    lines = [
        "## Pass/fail dashboard",
        "",
        "| Model | Result | Failed tests |",
        "|---|---|---|",
    ]
    lines.extend(f"| {row[0]} | {row[1]} | {row[2]} |" for row in rows)
    return lines


_DIAGNOSTICS = (
    (
        "contract_only_failures",
        "contract-only failure(s); the declared consumer accepted the response.",
    ),
    (
        "consumer_rejections",
        (
            "consumer rejection(s); the declared consumer rejected the response "
            "and the run failed."
        ),
    ),
)


def _contract_diagnostics(result: Result) -> list[str]:
    return [
        f"- {model['name']}/{profile['name'] if profile else 'config prompt'}: "
        f"{summary[key]} {meaning}"
        for model in result["models"]
        for profile, summary in summary_entries(model)
        for key, meaning in _DIAGNOSTICS
        if summary.get(key)
    ]


def _profile_mode(result: Result) -> bool:
    return any("profiles" in model for model in result["models"])


def _table_entries(
    result: Result,
) -> Iterator[tuple[list[str], ModelSummary, float | None]]:
    """The name cells, summary and cost of each results table row."""
    profile_mode = _profile_mode(result)
    legacy = legacy_cost_evidence(result)
    for model in result["models"]:
        for entry in model["profiles"] if profile_mode else [model]:
            names = [model["name"], entry["name"]] if profile_mode else [model["name"]]
            summary = entry["summary"]
            yield names, summary, None if legacy else summary["estimated_cost_usd"]


def _timing_cells(
    summary: ModelSummary, cost: float | None, *percentiles: str
) -> list[str]:
    """The latency, TTFT, token rate and cost cells both tables end with."""
    return [
        *(format_seconds(summary["latency_seconds"][p]) for p in percentiles),
        format_seconds(summary["ttft_seconds"]["p50"]),
        _format_number(summary["output_tokens_per_second"]["p50"], 1),
        _format_cost(cost),
    ]


def _markdown_table(result: Result) -> list[str]:
    profile_mode = _profile_mode(result)
    if profile_mode:
        lines = [
            "| Model | Profile | Quality | Success | Latency p95 | TTFT p50 | Tokens/s p50 | Est. cost |",
            "|---|---|---:|---:|---:|---:|---:|---:|",
        ]
    else:
        lines = [
            "| Model | Success | Latency p50 | Latency p95 | TTFT p50 | Tokens/s p50 | Est. cost |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    percentiles = ("p95",) if profile_mode else ("p50", "p95")
    for names, summary, cost in _table_entries(result):
        quality = [f"{summary['quality_score']:.0%}"] if profile_mode else []
        cells = [
            *names,
            *quality,
            f"{summary['success_rate']:.0%}",
            *_timing_cells(summary, cost, *percentiles),
        ]
        lines.append(f"| {' | '.join(cells)} |")
    return lines


def _needs_coverage(summary: dict[str, Any]) -> bool:
    return any(summary.get(status, 0) for status in ("undated", "unknown", "stale"))


def _coverage_sentence(summary: dict[str, Any]) -> str:
    return (
        f"{summary.get('priced', 0)}/{summary.get('billable', 0)} "
        "billable selected models have dated current pricing."
    )


def _exempt_lines(summary: dict[str, Any]) -> list[str]:
    if not summary.get("exempt", 0):
        return []
    return [f"{summary['exempt']} mock fixture(s) are pricing-exempt."]


def _unpriced_entry_lines(coverage: dict[str, Any]) -> list[str]:
    from . import catalog as model_catalog

    return [
        f"- {entry['provider']}/{entry['model']}"
        f"{model_catalog.model_name_suffix(entry, coverage['models'])} "
        f"({entry['status']}): {entry['remediation']}"
        for entry in coverage.get("models", [])
        if entry.get("status") != "priced"
    ]


def _markdown_pricing(result: Result) -> list[str]:
    lines = []
    if warnings := result.get("pricing_warnings"):
        lines.extend(["", "## Pricing warnings", ""])
        lines.extend(
            f"- {warning['provider']}/{warning['model']}: {warning['message']}"
            for warning in warnings
        )
    coverage = result.get("pricing_coverage", {})
    summary = coverage.get("summary", {})
    if _needs_coverage(summary):
        lines.extend(["", "## Pricing coverage", "", _coverage_sentence(summary)])
        lines.extend(_unpriced_entry_lines(coverage))
        lines.extend(_exempt_lines(summary))
    return lines


def report(result: Result) -> str:
    digest = result["prompt_sha256"][:12]
    prompt_label = (
        f"**{result['prompt_name']}** (`{digest}`)"
        if result.get("prompt_name")
        else f"`{digest}`"
    )
    note = _mock_evidence_note(result)
    diagnostics = _contract_diagnostics(result)
    lines = [
        f"# {result['benchmark']}",
        "",
        f"Run: `{result['run_id']}`  ",
        f"Time: {result['timestamp']}  ",
        f"Prompt: {prompt_label}",
        "",
        *([note, ""] if note else []),
        *_markdown_table(result),
        *_markdown_pricing(result),
        *(["", "## Contract diagnostics", "", *diagnostics] if diagnostics else []),
        "",
        *_markdown_pass_fail_dashboard(result),
        *executive_summary(result),
    ]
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


_CONSOLE_HEADERS = ["Model", "Valid", "Latency p50", "Latency p95"]
_CONSOLE_PROFILE_HEADERS = ["Model", "Profile", "Quality", "Reliable", "Latency p95"]
_CONSOLE_TAIL_HEADERS = ["TTFT p50", "Tok/s", "Est. cost"]
_GREEN, _YELLOW, _RED = "\x1b[32m", "\x1b[33m", "\x1b[31m"


def _console_table(result: Result, color: bool) -> list[str]:
    """The results table, each row coloured by its reliability."""
    profile_mode = _profile_mode(result)
    percentiles = ("p95",) if profile_mode else ("p50", "p95")
    rows = []
    colors = []
    for names, summary, cost in _table_entries(result):
        reliability = summary.get("valid_output_rate", summary["success_rate"])
        quality = [f"{summary.get('quality_score', 0):.0%}"] if profile_mode else []
        rows.append(
            [
                *names,
                *quality,
                f"{reliability:.0%}",
                *_timing_cells(summary, cost, *percentiles),
            ]
        )
        if color:
            colors.append(
                _GREEN if reliability == 1 else _YELLOW if reliability > 0 else _RED
            )
    headers = _CONSOLE_PROFILE_HEADERS if profile_mode else _CONSOLE_HEADERS
    return _terminal_table([*headers, *_CONSOLE_TAIL_HEADERS], rows, colors)


def _console_dashboard(result: Result, color: bool) -> list[str]:
    rows = _pass_fail_rows(result)
    colors = [_GREEN if row[1] == "PASS" else _RED for row in rows] if color else None
    return _terminal_table(["Model", "Result", "Failed tests"], rows, colors)


def _decision_lines(decision: Decision, baseline_failed: bool) -> list[str]:
    state = decision.get("state", "unknown")
    exit_code = 0 if state == "pass" else constants.EXIT_CODES.get(state, 1)
    if baseline_failed:
        state, exit_code = f"{state}; baseline comparison: fail", 1
    lines = [f"Decision: {state} (exit {exit_code})"]
    if warnings := decision.get("blocking_warnings", []):
        return [*lines, "Blocking warnings:", *[f"- {item}" for item in warnings]]
    return [*lines, "Blocking warnings: none."]


def console_report(
    result: Result, color: bool = False, *, baseline_failed: bool = False
) -> str:
    """`baseline_failed`: the comparison with `--baseline` sets the exit code."""

    def section(title: str) -> str:
        text = f"=== {title} ==="
        return f"\x1b[1;36m{text}\x1b[0m" if color else text

    table = _console_table(result, color)
    decision = build_decision(result)
    mock_note = _mock_evidence_note(result)
    diagnostics = _contract_diagnostics(result)
    lines = [
        f"\x1b[1m{result['benchmark']}\x1b[0m" if color else result["benchmark"],
        f"Run {result['run_id']}  •  {result['timestamp']}",
        *([f"Prompt {result['prompt_name']}"] if result.get("prompt_name") else []),
        "",
        *([mock_note, ""] if mock_note else []),
        section("RESULTS"),
        *table,
        "",
        section("QUALITY GATE"),
        "Pass/fail dashboard",
        *_console_dashboard(result, color),
        "",
        section("DECISION"),
        *_decision_lines(decision, baseline_failed),
        "",
        *([section("CONTRACT DIAGNOSTICS"), *diagnostics, ""] if diagnostics else []),
        section("EXECUTIVE SUMMARY"),
    ]
    lines.extend(
        line.replace("**", "") for line in executive_summary(result, decision)[3:]
    )
    return "\n".join(lines) + "\n"


STALE_NOTE = "a stale snapshot row on an active model is a warning"


STALE_WARNING = f"{STALE_NOTE}; add --require-fresh-data to exit 3"


def stale_exit_line(ci: bool, notes: list[str] | None = None) -> str:
    """The exit line when `--ci` only warns about a stale row."""
    flag = "(--ci)" if ci else "— --ci also exits 0 on this decision"
    return f"Exit 0 {flag}: {'; '.join([STALE_WARNING, *(notes or [])])}."


def without_ci_exit_line(code: int) -> str:
    """The exit line of a report run without `--ci`; `code` is what it would add."""
    if code:
        return f"Exit 0 — add --ci to exit {code} on this decision."
    return "Exit 0 — --ci also exits 0 on this decision."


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
    status: str = verdict["status"]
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


_INCONCLUSIVE_EXIT = constants.EXIT_CODES["inconclusive"]


# Headings in print order, with the statuses each one lists.
_AUDIT_SECTIONS = {
    "Retired:": {"retired"},
    "Retiring or stale:": {"retiring", "stale"},
    "Alias not mapped:": {"alias_unmapped"},
}


def counted(count: int, noun: str, plural: str | None = None) -> str:
    return f"{count} {noun if count == 1 else plural or noun + 's'}"


@dataclass(frozen=True)
class _Unverified:
    """What an audit could not verify, counted for the exit line."""

    unknown_ids: int
    unmapped_ids: int
    retiring_refs: int  # without the stale rows that only warn
    runtime_built: int
    unreadable: int


def _audit_ci_reason(code: int, unverified: _Unverified) -> str:
    notes = []
    base = _AUDIT_CI_EXIT[code]
    if code == _INCONCLUSIVE_EXIT:
        if (
            unverified.unmapped_ids or unverified.unreadable
        ) and not unverified.retiring_refs:
            base = ""
        if unverified.unreadable:
            what = counted(
                unverified.unreadable,
                "selected file or folder",
                "selected files or folders",
            )
            notes.append(f"{what} could not be read")
        if unverified.unmapped_ids:
            notes.append(
                f"{counted(unverified.unmapped_ids, 'alias', 'aliases')} could not be "
                "mapped to a snapshot row"
            )
    notes.extend(_unverified_notes(unverified))
    return "; ".join([part for part in [base, *notes] if part]) + "."


def _unverified_notes(unverified: _Unverified) -> list[str]:
    """What an audit could not check, for the exit line."""
    unknown_ids, runtime_built = unverified.unknown_ids, unverified.runtime_built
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
    unverified: _Unverified | None,
    exits_on: str | None = None,
) -> str:
    """`unverified` is None when no file was audited. `exits_on` is the decision
    `--ci` exits on when stale rows only warn."""
    code = constants.EXIT_CODES.get(exits_on or decision, 0)
    if unverified and exits_on == "pass" != decision:
        return stale_exit_line(ci, _unverified_notes(unverified))
    if ci:
        reason = (
            _audit_ci_reason(code, unverified) if unverified else _AUDIT_CI_NOTHING_READ
        )
        return f"Exit {code} (--ci): {reason}"
    return without_ci_exit_line(code)


def _audit_groups(references: list[AuditReference]) -> list[list[AuditReference]]:
    """References grouped by model ID, most-referenced first, then first seen."""
    groups: dict[str, list[AuditReference]] = {}
    for item in references:
        groups.setdefault(cast("str", item["model"]), []).append(item)
    return sorted(groups.values(), key=len, reverse=True)


def _audit_group_lines(
    group: list[AuditReference], show_all: bool, with_next: bool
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


def _audit_unknown_lines(references: list[AuditReference], show_all: bool) -> list[str]:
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


def _audit_verdicts(audit: AuditReport) -> list[dict[str, Any]]:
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
    audit: AuditReport, show_all: bool, calls: list[Call] | None, today: date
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


def held_calls(audit: AuditReport) -> list[dict[str, Any]]:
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


@dataclass(frozen=True)
class AuditExit:
    """How an audit exits, judged once for the text report and stderr."""

    ci: bool
    require_fresh: bool
    fail_on_call_sites: bool
    exits_on: str  # the decision `--ci` exits on
    stale_only: bool  # `--ci` passes a reported decision that only stale rows cause
    held_note: str | None
    held_calls: list[dict[str, Any]]  # none without `--fail-on-call-sites`
    breaks: bool  # a call that breaks exits 1 under `--fail-on-call-sites`

    @property
    def retirement_code(self) -> int:
        """The `--ci` exit code of the retirement decision alone."""
        return constants.EXIT_CODES.get(self.exits_on, 0)

    @property
    def code(self) -> int:
        """The `--ci` exit code: a breaking call outranks the retirement decision."""
        return 1 if self.breaks else self.retirement_code


def audit_exit(
    audit: AuditReport,
    ci: bool = False,
    require_fresh: bool = False,
    fail_on_call_sites: bool = False,
    today: date | None = None,
) -> AuditExit:
    today = today or clock.today_utc()
    verdicts = _audit_verdicts(audit)
    # Stale rows only warn when all files were read.
    strict = require_fresh or bool(audit["files_unreadable"])
    exits_on = ci_decision(audit["decision"], verdicts, strict, today)
    calls = held_calls(audit) if fail_on_call_sites else []
    return AuditExit(
        ci=ci,
        require_fresh=require_fresh,
        fail_on_call_sites=fail_on_call_sites,
        exits_on=exits_on,
        stale_only=exits_on == "pass" != audit["decision"],
        held_note=held_note(verdicts, today),
        held_calls=calls,
        breaks=fail_on_call_sites
        and bool(audit["call_summary"]["still_breaks"] or calls),
    )


def audit_exit_code(
    audit: AuditReport,
    fail_on_call_sites: bool,
    require_fresh: bool = False,
    today: date | None = None,
) -> int:
    return audit_exit(
        audit,
        require_fresh=require_fresh,
        fail_on_call_sites=fail_on_call_sites,
        today=today,
    ).code


def audit_stderr_lines(judged: AuditExit) -> list[str]:
    """What `--ci --json` says beside the JSON."""
    lines = []
    calls_note = held_text(judged.held_calls) if judged.held_calls else None
    if held := "; ".join(filter(None, (judged.held_note, calls_note))):
        lines.append(f"Exit {judged.code} (--ci): {held}.")
    if judged.stale_only:
        # A breaking call outranks a stale row, so no flag changes that exit.
        warning = STALE_NOTE if judged.breaks else STALE_WARNING
        lines.append(f"Warning: {warning}.")
    return lines


def format_audit_source(
    audit: AuditReport,
    show_all: bool = False,
    judged: AuditExit | None = None,
    calls: list[Call] | None = None,
    today: date | None = None,
) -> str:
    """`calls` are what the audit's `call_sites` were judged from."""
    today = today or clock.today_utc()
    judged = judged or audit_exit(audit, today=today)
    if not audit["files_scanned"]:
        lines = [
            _audit_nothing_read_line(audit, today),
            _audit_exit_line(audit["decision"], judged.ci, None),
            *_audit_file_lines(audit),
        ]
        return "\n".join(lines) + "\n"
    references = audit["references"]
    lines = [
        _audit_decision_line(audit, today),
        _audit_verdict_line(audit, judged, today),
        *_audit_file_lines(audit),
        _audit_coverage_line(audit["coverage"]),
        *_audit_call_lines(audit, show_all, calls, today),
        *_audit_retirement_lines(references, show_all),
        *_audit_unknown_lines(references, show_all),
        *_audit_unpriced_lines(audit["findings"], show_all),
        *(_audit_unresolved_lines(audit["unresolved"]) if show_all else []),
        *dict.fromkeys(
            _overlay_lines(
                (f"{item['provider']}:{item['model']}", item["retirement"])
                for item in references
            )
        ),
    ]
    verdicts = [item["retirement"] for item in references]
    append_expiry_notice(lines, selected_snapshot(verdicts), verdicts, today)
    return "\n".join(lines) + "\n"


def _audit_file_lines(audit: AuditReport) -> list[str]:
    """How the files were chosen, and how many of them were not read."""
    lines = [
        _AUDIT_FILE_SELECTION[audit["file_selection"]].format(
            reason=audit["file_selection_reason"]
        )
    ]
    if unreadable := audit["files_unreadable"]:
        lines.append(
            f"Not audited: {counted(unreadable, 'file or folder', 'files or folders')} "
            "that could not be opened or read as UTF-8 text, or over the size limit."
        )
    return lines


def _audit_nothing_read_line(audit: AuditReport, today: date) -> str:
    why = (
        _AUDIT_NOTHING_UTF8
        if audit["files_unreadable"]
        else _AUDIT_NOTHING_READ[audit["file_selection"]]
    )
    return (
        f"Decision: inconclusive — nothing was audited: {why}. {oldest_row_age(today)}"
    )


def _audit_status_counts(references: list[AuditReference]) -> Counter[str]:
    """References by status; a stale row counts as retiring."""
    counts = Counter(item["retirement"]["status"] for item in references)
    counts["retiring"] += counts["stale"]
    return counts


def _audit_decision_line(audit: AuditReport, today: date) -> str:
    references = audit["references"]
    counts = _audit_status_counts(references)
    unknown, unmapped = counts["unknown"], counts["alias_unmapped"]
    decision = audit["decision"]
    if decision == "none":
        why = "no reference is in the retirement snapshot"
        if unknown:
            total = counted(len(references), "model reference")
            has = "has" if unknown == 1 else "have"
            why = f"{unknown} of {total} {has} no snapshot row"
        decision = f"none ({why})"
    return (
        f"Decision: {decision} — {counted(audit['files_scanned'], 'file')} "
        f"audited; {counted(len(references), 'model reference')}: "
        f"{counts['retired']} retired, {counts['retiring']} retiring or stale, "
        f"{unknown} unknown"
        f"{f', {unmapped} alias unmapped' if unmapped else ''}. "
        f"{oldest_row_age(today)}"
    )


def _audit_verdict_line(audit: AuditReport, judged: AuditExit, today: date) -> str:
    """The one exit line, with every cause."""
    references = audit["references"]
    verdicts = _audit_verdicts(audit)
    counts = _audit_status_counts(references)
    unmapped_ids = {
        item["model"]
        for item, verdict in zip(references, verdicts, strict=True)
        if "alias_unmapped" in {verdict["status"], held_as(verdict, today)}
    }
    warned = 0 if judged.require_fresh else sum(map(is_stale_warning, verdicts))
    unverified = _Unverified(
        unknown_ids=counts["unknown"],
        unmapped_ids=len(unmapped_ids),
        retiring_refs=counts["retiring"] - warned,
        runtime_built=audit["coverage"]["runtime_built"],
        unreadable=audit["files_unreadable"],
    )
    line = _audit_exit_line(audit["decision"], judged.ci, unverified, judged.exits_on)
    if judged.held_note:
        line = f"{line.removesuffix('.')}; {judged.held_note}."
    if not judged.fail_on_call_sites:
        return line
    return _call_site_exit_line(
        audit["call_summary"],
        line,
        judged.retirement_code,
        judged.stale_only,
        judged.held_calls,
    )


def _audit_retirement_lines(
    references: list[AuditReference], show_all: bool
) -> list[str]:
    """Retired, retiring and unmapped models; the first two share one limit."""
    groups = {
        heading: _audit_groups(
            [i for i in references if i["retirement"]["status"] in statuses]
        )
        for heading, statuses in _AUDIT_SECTIONS.items()
    }
    retired, retiring, unmapped = groups.values()
    limit = len(retired) + len(retiring)
    if not show_all:
        limit = min(limit, _AUDIT_MODEL_LIMIT)
    shown_retired = retired[:limit]
    shown_retiring = retiring[: limit - len(shown_retired)]
    hidden_retired = len(retired) - len(shown_retired)
    hidden_retiring = len(retiring) - len(shown_retiring)
    shown = (shown_retired, shown_retiring, unmapped)
    lines = []
    for heading, section in zip(groups, shown, strict=True):
        if section:
            lines.append(heading)
        for group in section:
            lines.extend(_audit_group_lines(group, show_all, with_next=True))
    if hidden_retired or hidden_retiring:
        lines.append(
            f"{counted(hidden_retired + hidden_retiring, 'more model')} "
            f"({hidden_retired} retired, {hidden_retiring} retiring or stale) "
            "— use --all"
        )
    return lines


def _audit_unpriced_lines(findings: list[AuditReference], show_all: bool) -> list[str]:
    """Findings for a missing price alone."""
    unpriced = [
        item
        for item in findings
        if item["retirement"]["status"]
        not in {"retired", "retiring", "stale", "alias_unmapped", "unknown"}
    ]
    if not unpriced:
        return []
    groups = _audit_groups(unpriced)
    if not show_all:
        return [
            (
                "Pricing unknown, no retirement finding: "
                f"{counted(len(unpriced), 'reference')} to "
                f"{counted(len(groups), 'model ID')} — use --all to list them."
            )
        ]
    lines = ["Pricing unknown, no retirement finding:"]
    for group in groups:
        lines.extend(_audit_group_lines(group, show_all, with_next=False))
    return lines


def _overlay_lines(
    verdicts: Iterable[tuple[str, dict[str, Any]]],
) -> Iterator[str]:
    """One line for each named verdict that an overlay row cleared."""
    for name, verdict in verdicts:
        if message := cleared_retirement(name, verdict):
            yield f"Overlay: {message}"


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


# The most models, and pricing warnings, the plan lists one by one.
_PLAN_LIST_LIMIT = 10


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


def format_dry_run_plan(plan: Plan, today: date | None = None) -> str:
    from . import plan as planning

    today = today or clock.today_utc()
    retirements = plan.get("retirements", {})
    verdicts = (
        planning.output_retirements(plan, today) if retirements.get("models") else []
    )
    lines = [
        f"=== RUN PLAN === {oldest_row_age(today)}",
        f"Benchmark: {planning.plan_benchmark(plan)}",
        f"Models: {_plan_models(plan['models'])}",
        f"Tests: {', '.join(plan['tests'])}",
        (
            f"Requests: {plan['requests']} nominal; up to "
            f"{plan['possible_requests']} with {plan['retry_max_attempts']} attempts"
        ),
        f"Cost: {_plan_cost(plan)}",
        *_limit_lines(plan.get("budget_limits")),
        f"Stop on: {plan['stop_on'] if plan['stop_on'] not in (None, 'none') else 'never'}",
        f"Saved responses: {plan['save_responses']}",
        *_plan_pricing_warning_lines(plan),
        *_plan_configuration_lines(plan["configuration_warnings"]),
        *_plan_coverage_lines(plan.get("pricing_coverage", {})),
        *_plan_retirement_lines(retirements, verdicts),
    ]
    append_expiry_notice(
        lines, retirements.get("snapshot", {}), retirements.get("models", []), today
    )
    lines.extend(
        _overlay_lines(
            (f"{entry['provider']}:{entry['model']}", entry) for entry in verdicts
        )
    )
    return "\n".join(lines) + "\n"


def _plan_models(models: list[dict[str, Any]]) -> str:
    """Every model by name, or a count per provider for a long list."""
    from . import catalog as model_catalog

    if len(models) <= _PLAN_LIST_LIMIT:
        return ", ".join(model_catalog.model_label(model, models) for model in models)
    providers = Counter(model.get("provider", "openai_compatible") for model in models)
    summary = ", ".join(f"{provider}: {count}" for provider, count in providers.items())
    return f"{len(models)} selected ({summary})"


def _plan_cost(plan: Plan) -> str:
    estimated, maximum = (
        plan["estimated_cost_usd"],
        plan["maximum_estimated_cost_usd"],
    )
    if estimated is None:
        reason = plan.get("unknown_cost_reason")
        limits = plan.get("budget_limits") or {}
        # Under a cost limit the `Limit breach:` line already gives the reason.
        if reason and limits.get("max_estimated_cost_usd") is None:
            return f"unavailable; {reason}"
        return "unavailable"
    upper = "" if maximum is None else f"; up to ${maximum:.6f}"
    return f"${estimated:.6f} nominal{upper}"


def _plan_pricing_warning_lines(plan: Plan) -> list[str]:
    """With a coverage record, only the ignored owner prices are not said there."""
    warnings = plan["pricing_warnings"]
    if plan.get("pricing_coverage", {}):
        ignored = [w for w in warnings if w.get("code") == "owner_price_ignored"]
        if not ignored:
            return []
        return [
            "Pricing warnings:",
            *(f"- {w['provider']}/{w['model']}: {w['message']}" for w in ignored),
        ]
    if not warnings:
        return []
    lines = [f"Pricing warnings: {len(warnings)} models need pricing review."]
    lines.extend(
        f"- {warning['model']}: {warning['message']}"
        for warning in warnings[:_PLAN_LIST_LIMIT]
    )
    if len(warnings) > _PLAN_LIST_LIMIT:
        more = len(warnings) - _PLAN_LIST_LIMIT
        lines.append(f"- ... and {more} more (use --json for all)")
    return lines


def _plan_configuration_lines(warnings: list[dict[str, Any]]) -> list[str]:
    if not warnings:
        return []
    return [
        "Configuration warnings:",
        *(f"- {w['provider']}/{w['model']}: {w['message']}" for w in warnings),
    ]


def _plan_coverage_lines(coverage: dict[str, Any]) -> list[str]:
    summary = coverage.get("summary", {})
    if not _needs_coverage(summary):
        return []
    return [
        f"Pricing coverage: {_coverage_sentence(summary)}",
        *_exempt_lines(summary),
        *_unpriced_entry_lines(coverage),
    ]


def _plan_retirement_lines(
    retirements: dict[str, Any], verdicts: list[dict[str, Any]]
) -> list[str]:
    flagged = [
        entry
        for entry in verdicts
        if entry["status"] in {"retired", "retiring", "stale", "alias_unmapped"}
    ]
    if not flagged:
        return []
    counts = retirements.get("summary", {})
    unmapped = counts.get("alias_unmapped", 0)
    return [
        (
            "Retirements: "
            f"{counts.get('retired', 0)} retired; "
            f"{counts.get('retiring', 0) + counts.get('stale', 0)} "
            f"retiring or stale; {counts.get('unknown', 0)} unknown"
            f"{f'; {unmapped} alias unmapped' if unmapped else ''}."
        ),
        *(
            f"- {entry['provider']}/{entry['model']}: {_retirement_brief(entry)} — "
            f"{entry['next_step']}"
            for entry in flagged
        ),
        *next_block(
            retirements, [{"model": e["model"], "retirement": e} for e in flagged]
        ),
    ]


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


def format_gate(report: GateReport) -> str:
    lines = [
        f"Gate: {_GATE_HEADLINES[report['decision']]}",
        f"Why:  {report['why']}",
    ]
    for number, step in enumerate(report["next"], 1):
        lines.append(f"{'Next: ' if number == 1 else '      '}{number}. {step}")
    lines.append(f"Exit {GATE_EXIT_CODES[report['decision']]}.")
    return "\n".join(redaction.printable(line) for line in lines) + "\n"
