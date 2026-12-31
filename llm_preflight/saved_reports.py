"""Render validated saved results as job summaries or HTML."""

from __future__ import annotations

import html
import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from .decision import (
    build_decision,
    legacy_cost_evidence,
    summary_entries,
)
from .result_validation import bounded_rate, finite_number, validate_result

if TYPE_CHECKING:
    from .shapes import Result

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
    return finite_number(latency.get(percentile))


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
                    "requests": finite_number(summary.get("requests")),
                    "failed": finite_number(summary.get("failed")),
                    "contract_failures": finite_number(
                        summary.get("contract_only_failures")
                    ),
                    "valid_rate": bounded_rate(summary.get("valid_output_rate")),
                    "success_rate": bounded_rate(summary.get("success_rate")),
                    "latency_p50": _latency(summary, "p50"),
                    "latency_p95": _latency(summary, "p95"),
                    "input_tokens": _usage_value(summary, "input_tokens"),
                    "output_tokens": _usage_value(summary, "output_tokens"),
                    "cost": finite_number(summary.get("estimated_cost_usd")),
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
    return finite_number(summary.get(field))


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


def format_number(value: float | None, digits: int = 3) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}"


def _format_percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def format_cost(value: float | None) -> str:
    return "n/a" if value is None else f"${value:.6f}"


def _row_label(row: dict[str, Any], model: str) -> str:
    return f"{model} ({row['profile']})" if row["profile"] else model


def _total_cost_text(data: dict[str, Any], separator: str) -> str:
    text = format_cost(data["cost"])
    if data["priced_cost"] is not None:
        subtotal = format_cost(data["priced_cost"])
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
    result = validate_result(payload)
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
        cost = finite_number(result.get("total_estimated_cost_usd"))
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
        finite_number(result.get("priced_cost_usd"))
        if cost is None and not legacy
        else None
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
        tokens = f"{format_number(row['input_tokens'], 0)}/{format_number(row['output_tokens'], 0)}"
        lines.append(
            f"| `{label}` | {_format_percent(row['valid_rate'])} | "
            f"{format_number(row['requests'], 0)} | "
            f"{format_number(row['latency_p95'])}s | {tokens} | "
            f"{format_cost(row['cost'])} |"
        )
    lines.extend(
        [
            "",
            (
                f"Requests: {format_number(data['requests'], 0)} · "
                f"Contract-only failures: {format_number(data['contract_failures'], 0)} · "
                f"Usage: {format_number(data['input_tokens'], 0)} input / "
                f"{format_number(data['output_tokens'], 0)} output tokens · "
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
        f"<td>{cell(format_number(row['requests'], 0))}</td>"
        f"<td>{cell(format_number(row['latency_p50']))} / {cell(format_number(row['latency_p95']))} s</td>"
        f"<td>{cell(format_number(row['input_tokens'], 0))} / {cell(format_number(row['output_tokens'], 0))}</td>"
        f"<td>{cell(format_cost(row['cost']))}</td>"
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
<p>Contract validity: {escaped(_format_percent(data["valid_rate"]))}; contract-only failures: {escaped(format_number(data["contract_failures"], 0))}</p>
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
<p>Requests: {escaped(format_number(data["requests"], 0))}; usage: {escaped(format_number(data["input_tokens"], 0))} input / {escaped(format_number(data["output_tokens"], 0))} output tokens; estimated cost: {escaped(_total_cost_text(data, "; "))}</p>"""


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
