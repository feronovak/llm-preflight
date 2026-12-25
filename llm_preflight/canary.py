"""Structural fingerprints of a contract run, and the drift check between two.

A fingerprint keeps shape, never text: formats, key paths, declared labels,
rates and medians. The report built from two of them carries the same.
"""

from __future__ import annotations

import json
import re
import statistics
from collections import Counter
from collections.abc import Callable
from typing import Any

from . import decision as decisions
from . import redaction
from .runner import result_model_name

FINGERPRINT_KIND = "llm-preflight-canary-fingerprint"
UNDECLARED = "<undeclared>"
MAX_KEY_PATHS = 64
MAX_KEY_DEPTH = 3
MAX_KEY_LENGTH = 80
CONTRACT_FIELDS = (
    "validator_version",
    "contract_sha256",
    "routes_sha256",
    "selection_sha256",
    "prompts",
    "repetitions",
)
DEFAULT_TOLERANCE: dict[str, float] = {
    "min_ok_rate": 0.6,
    "rate_change": 0.25,
    "label_share": 0.34,
    "latency_ratio": 2.0,
    "latency_change_seconds": 1.0,
    "output_tokens_ratio": 1.5,
    "output_tokens_change": 32,
    "input_tokens_relative": 0.02,
    "input_tokens_min_change": 4,
}
_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)


def contract_of(fingerprints: dict[str, Any], selection_sha256: str) -> dict[str, Any]:
    """What a baseline and a run must share before their shapes can be compared."""
    from .profiles import OUTPUT_VALIDATOR_VERSION

    return {
        "validator_version": OUTPUT_VALIDATOR_VERSION,
        "contract_sha256": fingerprints["contract_sha256"],
        "routes_sha256": fingerprints["routes_sha256"],
        "selection_sha256": selection_sha256,
        "prompts": fingerprints["prompts"],
        "repetitions": fingerprints["repetitions"],
    }


def _parse(text: str) -> tuple[bool, Any, bool]:
    """Whether the text is JSON, its value, and whether it was fenced."""
    # The whole reply first: a fence inside a JSON string is data, not a fence.
    try:
        return True, json.loads(text.strip()), False
    except (ValueError, RecursionError):
        pass
    if "```" not in text:
        return False, None, False
    block = _FENCE.search(text)
    if block:
        try:
            return True, json.loads(block[1].strip()), True
        except (ValueError, RecursionError):
            pass
    return False, None, True


def _paths(value: Any, prefix: str, depth: int) -> set[str]:
    found: set[str] = set()
    if depth > MAX_KEY_DEPTH:
        return found
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            found.add(path[:MAX_KEY_LENGTH])
            found |= _paths(child, path, depth + 1)
    elif isinstance(value, list):
        for child in value:
            found |= _paths(child, f"{prefix}[]", depth + 1)
    return found


def _label_source(evaluator: dict[str, Any]) -> dict[str, Any] | None:
    if evaluator.get("type") in {"allowed_values", "json_set"}:
        return evaluator
    for child in evaluator.get("evaluators") or []:
        found = _label_source(child)
        if found:
            return found
    return None


def _labels(text: str, parsed: Any, evaluator: dict[str, Any]) -> list[str]:
    source = _label_source(evaluator)
    if source is None:
        return []
    if source["type"] == "allowed_values":
        declared = {str(value).strip().casefold() for value in source["values"]}
        seen = text.strip().casefold()
        return [seen if seen in declared else UNDECLARED]
    actual = parsed.get(source["key"]) if isinstance(parsed, dict) else None
    if not isinstance(actual, list):
        return []
    declared = {json.dumps(value, sort_keys=True) for value in source["expected"]}
    labels = (json.dumps(item, sort_keys=True) for item in actual)
    return sorted({label if label in declared else UNDECLARED for label in labels})


def _safe_labels(text: str, parsed: Any, evaluator: dict[str, Any]) -> list[str]:
    try:
        return _labels(text, parsed, evaluator)
    except RecursionError:
        return [UNDECLARED]


def shape(text: Any, evaluator: dict[str, Any]) -> dict[str, Any]:
    """The structure of one response: format, fences, key paths, labels."""
    text = text if isinstance(text, str) else ""
    if not text.strip():
        return {"format": "empty", "fenced": False, "keys": [], "labels": []}
    is_json, parsed, fenced = _parse(text)
    keys: set[str] = set()
    if is_json:
        try:
            keys = _paths(parsed, "", 1)
        except RecursionError:
            is_json, parsed = False, None
    if not is_json:
        kind = "text"
    elif isinstance(parsed, dict):
        kind = "json_object"
    elif isinstance(parsed, list):
        kind = "json_array"
    else:
        kind = "json_scalar"
    return {
        "format": kind,
        "fenced": fenced,
        "keys": sorted(keys),
        "labels": _safe_labels(text, parsed, evaluator),
    }


class Observer:
    """Collects one structural record per measured sample; keeps no text."""

    def __init__(self, models: list[dict[str, Any]]) -> None:
        self.records: dict[str, dict[str, list[dict[str, Any]]]] = {}
        entries = Counter(map(route_name, models))
        self._shared = {route for route, count in entries.items() if count > 1}
        names = [self.route(model) for model in models]
        if len(set(names)) < len(names):
            raise ValueError(
                "two models entries have the same canary route name once secrets "
                "are masked; give each a distinct name"
            )

    def route(self, model: dict[str, Any]) -> str:
        """`provider/model`, with the entry's name when entries share both."""
        route = route_name(model)
        if route not in self._shared:
            return route
        return f"{route} ({redaction.printable(result_model_name(model))})"

    def __call__(
        self,
        model: dict[str, Any],
        case_id: str,
        evaluator: dict[str, Any],
        sample: dict[str, Any],
    ) -> None:
        record = {
            "ok": bool(sample.get("ok")),
            "failure": sample.get("failure_category") or "error",
            "valid": bool(sample.get("valid_output")),
            "latency": sample.get("latency_seconds"),
            "input_tokens": sample.get("input_tokens"),
            "output_tokens": sample.get("output_tokens"),
        }
        if record["ok"]:
            record.update(shape(sample.get("response"), evaluator))
        route = self.route(model)
        self.records.setdefault(route, {}).setdefault(case_id, []).append(record)


def route_name(model: dict[str, Any]) -> str:
    return f"{model.get('provider', 'openai_compatible')}/{model['model']}"


def _median(values: list[Any]) -> float | None:
    numbers = [
        float(value)
        for value in values
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    ]
    return round(statistics.median(numbers), 4) if numbers else None


def _case(records: list[dict[str, Any]]) -> dict[str, Any]:
    good = [record for record in records if record["ok"]]
    count = len(good)
    failures = Counter(record["failure"] for record in records if not record["ok"])

    def rate(hits: int) -> float | None:
        return round(hits / count, 4) if count else None

    formats = Counter(record["format"] for record in good)
    keys = Counter(path for record in good for path in record["keys"])
    labels = Counter(label for record in good for label in set(record["labels"]))
    return {
        "samples": len(records),
        "ok": count,
        "failures": dict(sorted(failures.items())),
        "valid_rate": rate(sum(record["valid"] for record in good)),
        "fenced_rate": rate(sum(record["fenced"] for record in good)),
        "format": min(formats, key=lambda name: (-formats[name], name))
        if formats
        else None,
        "keys": sorted(path for path, hits in keys.items() if hits * 2 >= count)[
            :MAX_KEY_PATHS
        ],
        "labels": {label: rate(hits) for label, hits in sorted(labels.items())},
        "latency_p50_seconds": _median([record["latency"] for record in good]),
        "input_tokens_p50": _median([record["input_tokens"] for record in good]),
        "output_tokens_p50": _median([record["output_tokens"] for record in good]),
    }


def build_fingerprint(
    result: dict[str, Any],
    observer: Observer,
    contract: dict[str, Any],
) -> dict[str, Any]:
    """The structural fingerprint of a finished run; it holds no response text."""
    routes = {}
    for model in result["models"]:
        name = observer.route(model)
        routes[name] = {
            "verdict": "failed" if decisions.model_failed(model) else "passed",
            "observed_model": model.get("observed_model"),
            "cases": {
                case: _case(records)
                for case, records in sorted(observer.records.get(name, {}).items())
            },
        }
    return {
        "schema_version": 1,
        "kind": FINGERPRINT_KIND,
        "contract": contract,
        "routes": routes,
    }


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _valid_case(case: Any) -> bool:
    if not isinstance(case, dict):
        return False
    samples: Any = case.get("samples")
    ok: Any = case.get("ok")
    if not (_count(samples) and _count(ok)) or ok > samples:
        return False
    required = (
        "format",
        "latency_p50_seconds",
        "input_tokens_p50",
        "output_tokens_p50",
    )
    if not all(key in case for key in required):
        return False
    rates = (case.get("valid_rate"), case.get("fenced_rate"))
    medians = (
        case.get("latency_p50_seconds"),
        case.get("input_tokens_p50"),
        case.get("output_tokens_p50"),
    )
    labels = case.get("labels")
    return (
        isinstance(case.get("failures"), dict)
        and all(_number(rate) if ok else rate is None for rate in rates)
        and all(value is None or _number(value) for value in medians)
        and (case.get("format") is None or isinstance(case["format"], str))
        and isinstance(case.get("keys"), list)
        and all(isinstance(key, str) for key in case["keys"])
        and isinstance(labels, dict)
        and all(isinstance(k, str) and _number(v) for k, v in labels.items())
    )


def validate_fingerprint(value: Any, label: str) -> dict[str, Any]:
    """The fingerprint if every route and case has the written shape, else a
    ValueError, so a bad file fails at load, before any request."""
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != 1
        or value.get("kind") != FINGERPRINT_KIND
        or not isinstance(value.get("contract"), dict)
        or not isinstance(value.get("routes"), dict)
    ):
        raise ValueError(f"{label} is not a supported canary fingerprint")
    for route in value["routes"].values():
        if (
            not isinstance(route, dict)
            or route.get("verdict") not in {"passed", "failed"}
            or "observed_model" not in route
            or not isinstance(route.get("cases"), dict)
            or not all(_valid_case(case) for case in route["cases"].values())
        ):
            raise ValueError(f"{label} has a malformed route or case")
    return value


def tolerance_of(baseline: dict[str, Any]) -> dict[str, float]:
    """The baseline's tolerances over the defaults; unknown keys are refused."""
    given = baseline.get("tolerance", {})
    if not isinstance(given, dict) or set(given) - set(DEFAULT_TOLERANCE):
        raise ValueError("baseline tolerance has unknown or malformed keys")
    for value in given.values():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError("baseline tolerance values must be numbers of at least 0")
    return {**DEFAULT_TOLERANCE, **given}


def accepted_baseline(fingerprint: dict[str, Any]) -> dict[str, Any]:
    """A fingerprint a human accepted, with the default tolerances written out."""
    return {
        **validate_fingerprint(fingerprint, "fingerprint"),
        "tolerance": dict(DEFAULT_TOLERANCE),
    }


def incomparable(baseline: dict[str, Any], contract: dict[str, Any]) -> list[str]:
    """The contract fields on which a baseline and a run differ."""
    base = baseline["contract"]
    return [
        field for field in CONTRACT_FIELDS if base.get(field) != contract.get(field)
    ]


def _change(
    route: str, case: str | None, field: str, base: Any, now: Any, rule: str
) -> dict[str, Any]:
    return {
        "route": route,
        "case": case,
        "field": field,
        "baseline": base,
        "current": now,
        "tolerance": rule,
    }


def _moved(base: float | None, now: float | None, ratio: float, change: float) -> bool:
    if base is None or now is None:
        return base != now
    low, high = sorted((base, now))
    return (high / low if low else float("inf")) >= ratio and high - low >= change


def _case_changes(
    route: str,
    case: str,
    base: dict[str, Any],
    now: dict[str, Any],
    tol: dict[str, Any],
) -> list[dict[str, Any]]:
    changes = []

    def add(field: str, rule: str) -> None:
        changes.append(_change(route, case, field, base[field], now[field], rule))

    for field in ("format", "keys"):
        if base[field] != now[field]:
            add(field, "any change")
    share = tol["label_share"]
    if {k for k, v in base["labels"].items() if v >= share} != {
        k for k, v in now["labels"].items() if v >= share
    }:
        add("labels", f"label set with share >= {share}")
    for field in ("valid_rate", "fenced_rate"):
        if abs(base[field] - now[field]) >= tol["rate_change"] - 1e-9:
            add(field, f"change >= {tol['rate_change']}")
    if _moved(
        base["latency_p50_seconds"],
        now["latency_p50_seconds"],
        tol["latency_ratio"],
        tol["latency_change_seconds"],
    ):
        add(
            "latency_p50_seconds",
            f"ratio >= {tol['latency_ratio']} and change >= "
            f"{tol['latency_change_seconds']} s",
        )
    if _moved(
        base["output_tokens_p50"],
        now["output_tokens_p50"],
        tol["output_tokens_ratio"],
        tol["output_tokens_change"],
    ):
        add(
            "output_tokens_p50",
            f"ratio >= {tol['output_tokens_ratio']} and change >= "
            f"{tol['output_tokens_change']}",
        )
    before, after = base["input_tokens_p50"], now["input_tokens_p50"]
    limit = max(
        tol["input_tokens_relative"] * (before or 0), tol["input_tokens_min_change"]
    )
    if (before is None) != (after is None) or (
        before is not None and after is not None and abs(after - before) > limit
    ):
        add("input_tokens_p50", "change > max(relative, minimum)")
    return changes


def _comparable(case: dict[str, Any], tol: dict[str, Any]) -> bool:
    return case["ok"] > 0 and case["ok"] / case["samples"] >= tol["min_ok_rate"]


def compare(baseline: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Compare two fingerprints: `stable`, `drift` or `inconclusive`, with fields."""
    validate_fingerprint(baseline, "baseline")
    validate_fingerprint(current, "current")
    tol = tolerance_of(baseline)
    report: dict[str, Any] = {"verdict": "inconclusive", "changes": [], "reasons": []}
    different = incomparable(baseline, current["contract"])
    if different:
        report["reasons"].append("incomparable contract: " + ", ".join(different))
        return report
    if baseline["routes"].keys() != current["routes"].keys():
        report["reasons"].append("incomparable contract: route set")
        return report
    compared = 0
    for route, base_route in sorted(baseline["routes"].items()):
        now_route = current["routes"][route]
        if base_route["cases"].keys() != now_route["cases"].keys():
            report["reasons"].append(f"incomparable contract: cases of {route}")
            return report
        route_ok = True
        for case, base_case in sorted(base_route["cases"].items()):
            now_case = now_route["cases"][case]
            if not (_comparable(base_case, tol) and _comparable(now_case, tol)):
                route_ok = False
                report["reasons"].append(
                    f"{route} / {case}: too few successful requests to compare"
                )
                continue
            compared += 1
            report["changes"] += _case_changes(route, case, base_case, now_case, tol)
        if route_ok and base_route["observed_model"] != now_route["observed_model"]:
            report["changes"].append(
                _change(
                    route,
                    None,
                    "observed_model",
                    base_route["observed_model"],
                    now_route["observed_model"],
                    "any change",
                )
            )
    if report["changes"]:
        report["verdict"] = "drift"
    elif not report["reasons"] and compared:
        report["verdict"] = "stable"
    return report


EXIT_CODES = {"stable": 0, "drift": 1, "inconclusive": 3}


def blocked_report(reason: str) -> dict[str, Any]:
    """An inconclusive report for a run that sent no request."""
    return {"verdict": "inconclusive", "changes": [], "reasons": [reason]}


def with_status(report: dict[str, Any], status: dict[str, Any]) -> dict[str, Any]:
    """Add run-day pricing and retirement status, shown as structure, never drift."""
    return {**report, "status": status}


def format_report(report: dict[str, Any], fmt: str) -> str:
    """Render a report as `text`, `json` or `markdown`; structure only."""
    if fmt == "json":
        return json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    verdict = report["verdict"]
    rows = [
        (
            c["route"],
            c["case"] or "-",
            c["field"],
            c["baseline"],
            c["current"],
            c["tolerance"],
        )
        for c in report["changes"]
    ]
    if fmt == "markdown":
        lines = [f"## Canary: {verdict}", ""]
        if rows:
            lines += [
                "| route | case | field | baseline | current | tolerance |",
                "|---|---|---|---|---|---|",
            ]
            lines += [
                "| " + " | ".join(_cell(item) for item in row) + " |" for row in rows
            ]
            lines.append("")
        lines += [f"- {reason}" for reason in report["reasons"]]
        lines += _status_lines(report, "- ")
        return "\n".join(lines).rstrip() + "\n"
    lines = [f"Canary: {verdict}"]
    for route, case, field, base, now, rule in rows:
        lines.append(
            f"  {route} / {case} {field}: {_cell(base)} -> {_cell(now)} ({rule})"
        )
    lines += [f"  {reason}" for reason in report["reasons"]]
    lines += _status_lines(report, "  ")
    return "\n".join(lines) + "\n"


def _cell(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False).replace("|", "\\|")


def _status_lines(report: dict[str, Any], bullet: str) -> list[str]:
    """Run-day pricing and retirement status, one fact per line."""
    status = report.get("status")
    if not status:
        return []
    lines: list[str] = []
    pricing = status.get("pricing_coverage") or {}
    lines += _status_block(
        bullet,
        "pricing",
        pricing.get("summary") or {},
        pricing.get("models") or [],
        ("priced", "undated", "stale", "unknown", "exempt"),
        _pricing_detail,
    )
    retirements = status.get("retirements") or {}
    lines += _status_block(
        bullet,
        "retirements",
        retirements.get("summary") or {},
        retirements.get("models") or [],
        tuple(retirements.get("summary") or {}),
        _retirement_detail,
    )
    return lines


def _status_block(
    bullet: str,
    label: str,
    summary: dict[str, Any],
    models: list[dict[str, Any]],
    keys: tuple[str, ...],
    detail: Callable[[dict[str, Any]], str],
) -> list[str]:
    counts = ", ".join(f"{summary[key]} {key}" for key in keys if key in summary)
    lines = [f"{bullet}run-day {label}: {counts or 'no models'}"]
    for entry in models:
        lines.append(
            f"{bullet}run-day {label} {entry.get('provider')}/{entry.get('model')}: "
            f"{detail(entry)}"
        )
    return lines


def _pricing_detail(entry: dict[str, Any]) -> str:
    state = "exempt" if entry.get("pricing_exempt") else str(entry.get("status"))
    return _with_notes(state, entry.get("remediation"))


def _retirement_detail(entry: dict[str, Any]) -> str:
    state = str(entry.get("status"))
    if state == "active":
        return state
    return _with_notes(state, entry.get("reason"), entry.get("next_step"))


def _with_notes(state: str, *notes: Any) -> str:
    kept = [str(note) for note in notes if note]
    return f"{state} ({'; '.join(kept)})" if kept else state
