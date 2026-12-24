from __future__ import annotations

import copy
import json
import math
import os
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any, cast
from unicodedata import east_asian_width

from .catalog import resolve_models
from .client import (
    PROVIDER_DEFAULTS,
    is_output_limit,
    needs_mistral_top_p,
    reply_limit,
    requested_inference_geo,
    sent_provider_options,
    unseen_cost_settings,
    validate_native_request_options,
)
from .contracts import DEFAULT_REQUEST, profile_request_options
from .decision import legacy_cost_evidence
from .eligibility import incompatible_text_smoke_reason
from .model_data import OVERLAY_SOURCE, active_label
from .presets import SUPPORTED_PRESETS, expand_presets
from .pricing import (
    estimate_sample_cost,
    owner_price_warnings,
    pricing_coverage_report,
    resolve_pricing,
    sets_write_rate,
)
from .providers import bedrock_region
from .redaction import mask_base_url, mask_unlisted_base_url
from .retirements import (
    cleared_retirement,
    output_fields,
    retirement_report,
    today_utc,
)
from .runner import (
    benchmark_name,
    profile_selector_text,
    require_text_prompt,
    result_model_name,
    run_counts,
    select_test_profiles,
    validate_config_shape,
)


def apply_smoke_mode(config: dict[str, Any]) -> dict[str, Any]:
    updated = copy.deepcopy(config)
    updated["repetitions"] = 1
    updated["suite_repetitions"] = 1
    updated["warmups"] = 0
    updated["concurrency"] = 1
    name = benchmark_name(updated)
    updated["name"] = name if name.endswith("-smoke") else f"{name}-smoke"
    return updated


def apply_migration_check(config: dict[str, Any]) -> dict[str, Any]:
    """Configure one cheap, comparable response-contract preflight."""
    updated = copy.deepcopy(config)
    updated["profiles"] = "quick-migration-check"
    updated["suite_repetitions"] = 1
    updated["warmups"] = 0
    updated["concurrency"] = 1
    name = benchmark_name(updated)
    updated["name"] = (
        name if name.endswith("-migration-check") else f"{name}-migration-check"
    )
    return updated


def apply_environment(config: dict[str, Any], name: str | None) -> dict[str, Any]:
    if not name:
        return config
    environments = config.get("environments", {})
    if not isinstance(environments, dict):
        raise ValueError("'environments' must be an object")  # noqa: TRY004
    if name not in environments:
        raise ValueError(f"unknown environment {name!r}")
    updated = copy.deepcopy(config)
    overlay = environments[name]
    if not isinstance(overlay, dict):
        raise ValueError(f"environments.{name} must be an object")  # noqa: TRY004
    for key, value in overlay.items():
        updated[key] = copy.deepcopy(value)
    validate_config_shape(updated)
    return updated


def apply_model_aliases(config: dict[str, Any]) -> dict[str, Any]:
    aliases = config.get("aliases", {})
    if not aliases:
        return config
    updated = copy.deepcopy(config)
    resolved = []
    for model in updated.get("models", []):
        if isinstance(model, str):
            if model not in aliases:
                raise ValueError(f"unknown model alias {model!r}")
            resolved.append(copy.deepcopy(aliases[model]))
        else:
            resolved.append(model)
    updated["models"] = resolved
    return updated


def apply_provider_presets(config: dict[str, Any]) -> dict[str, Any]:
    presets = [str(preset) for preset in config.get("presets", [])]
    if not presets:
        return config
    unknown = sorted(set(presets) - SUPPORTED_PRESETS)
    if unknown:
        raise ValueError(f"unknown presets: {', '.join(unknown)}")

    updated = copy.deepcopy(config)
    updated["request"] = expand_presets(updated.get("request", {}), presets)
    return updated


def filter_changed_models(
    models: list[dict[str, Any]], previous: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    seen = {
        (model.get("provider", "openai_compatible"), model["model"])
        for model in previous
    }
    return [
        model
        for model in models
        if (model.get("provider", "openai_compatible"), model["model"]) not in seen
    ]


def _retry_max_attempts(request: dict[str, Any]) -> int:
    retry = request.get("retry", {})
    if retry is True:
        retry = {}
    if not isinstance(retry, dict):
        return 2
    return max(1, int(retry.get("max_attempts", 2)))


def _budget_work(
    config: dict[str, Any], models: list[dict[str, Any]]
) -> list[tuple[str, dict[str, Any]]]:
    """Return every nominal request shape, including warmups, for cost safety."""
    # Same default as the runner: presets expand onto an empty request.
    request = dict(
        config.get("request", {} if config.get("presets") else DEFAULT_REQUEST)
    )
    warmups, repetitions, suite_repetitions = run_counts(config)
    selector = config.get("profiles")
    if not selector:
        return [(config.get("prompt", ""), request)] * (repetitions + warmups)

    work: list[tuple[str, dict[str, Any]]] = []
    keep_top_p = needs_mistral_top_p(models)
    for profile in select_test_profiles(config, profile_selector_text(selector)):
        options = profile_request_options(
            request,
            profile,
            config.get("presets"),
            keep_mistral_top_p=keep_top_p,
        )
        work.extend([(profile["cases"][0]["prompt"], options)] * warmups)
        if "concurrency_levels" in profile:
            for level in profile["concurrency_levels"]:
                work.extend(
                    (
                        profile["cases"][index % len(profile["cases"])]["prompt"],
                        options,
                    )
                    for index in range(max(suite_repetitions, level))
                )
        else:
            work.extend(
                (case["prompt"], options)
                for case in profile["cases"]
                for _ in range(suite_repetitions)
            )
    return work


def estimate_prompt_tokens(text: str) -> int:
    """Expected input count: wide letters are one token; others are 4 chars."""
    if not text:
        return 0
    wide = 0
    other = 0
    for char in text:
        if east_asian_width(char) in {"W", "F"}:
            wide += 1
        else:
            other += 1
    return wide + other // 4


# Tokens a provider may add to a request beyond its text. A provider listed here
# has recorded runs in `docs/data`; each figure leaves at least half again over
# the most they show. Every other provider gets the default.
_PROVIDER_ADDED_TOKENS = {
    "anthropic": 64,
    "gemini": 64,
    "minimax": 300,
    "moonshot": 100,
    "qwen": 64,
    "xai": 2000,
}
_DEFAULT_ADDED_TOKENS = 32
# The author prefix of an OpenRouter model ID, for the providers listed above.
_OPENROUTER_AUTHORS = {
    "anthropic": "anthropic",
    "google": "gemini",
    "minimax": "minimax",
    "moonshotai": "moonshot",
    "qwen": "qwen",
    "x-ai": "xai",
}


def _added_tokens(model: dict[str, Any]) -> int:
    """The allowance for one request; a routed model gets its author's."""
    provider = str(model.get("provider", "openai_compatible"))
    if provider == "openrouter":
        # "~author/name-latest" is OpenRouter's alias form.
        author = str(model.get("model", "")).lstrip("~").partition("/")[0]
        provider = _OPENROUTER_AUTHORS.get(author.lower(), provider)
    return _PROVIDER_ADDED_TOKENS.get(provider, _DEFAULT_ADDED_TOKENS)


def _max_input_tokens(model: dict[str, Any], *texts: str) -> int:
    """Upper bound on input: a text token covers at least one UTF-8 byte."""
    return _added_tokens(model) + sum(
        len(text.encode("utf-8", "surrogatepass")) for text in texts if text
    )


def _options_text(model: dict[str, Any], options: dict[str, Any]) -> str:
    """Sent ``provider_options``: tool definitions and schemas are billed input."""
    sent = sent_provider_options(model, options)
    if not sent:
        return ""
    return json.dumps(sent, ensure_ascii=False, separators=(",", ":"))


def _system_text(system_prompt: Any, *, ensure_ascii: bool) -> str:
    if isinstance(system_prompt, str):
        return system_prompt
    return json.dumps(
        system_prompt,
        ensure_ascii=ensure_ascii,
        separators=(",", ":"),
        sort_keys=True,
    )


def _priced_tokens(
    model: dict[str, Any],
    options: dict[str, Any],
    input_tokens: int,
    output_tokens: int,
) -> float | None:
    """One request's cost, at the dearer of the input and cache-write rates."""
    sample: dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        # Absent means unreported, which prices Gemini 4 as unknown.
        "cache_write_input_tokens": 0,
    }
    geo = requested_inference_geo(model, options)
    if geo:
        sample["inference_geo"] = geo
    ordinary_cost = estimate_sample_cost(sample, model)
    if sets_write_rate(model):
        write_cost = estimate_sample_cost(
            {**sample, "cache_write_input_tokens": input_tokens}, model
        )
        if ordinary_cost is None or write_cost is None:
            return None
        return max(ordinary_cost, write_cost)
    return ordinary_cost


def _unknown_cost_settings(model: dict[str, Any], options: dict[str, Any]) -> list[str]:
    """The settings of one request that leave its cost unknown."""
    settings = []
    # Providers meter image inputs differently; do not turn file dimensions into
    # a made-up token count for a spend gate.
    if options.get("input_images"):
        settings.append("request.input_images")
    if not is_output_limit(reply_limit(options)):
        legacy = "max_tokens" in options and "max_output_tokens" not in options
        settings.append(f"request.{'max_tokens' if legacy else 'max_output_tokens'}")
    return settings + unseen_cost_settings(model, options)


def unknown_cost_reason(
    config: dict[str, Any], models: list[dict[str, Any]] | None = None
) -> str | None:
    """Which settings leave the cost unknown; None when only a price is missing."""
    models = models if models is not None else resolve_models(config)
    work = _budget_work(config, models)
    settings = {
        setting
        for model in models
        for _, options in work
        for setting in _unknown_cost_settings(model, options)
    }
    if not settings:
        return None
    return f"the cost is unknown because of {', '.join(sorted(settings))}"


def _request_costs(
    model: dict[str, Any], prompt: str, options: dict[str, Any]
) -> tuple[float | None, float | None]:
    """One request's expected cost and the most one attempt can cost."""
    validate_native_request_options(model, options)
    if _unknown_cost_settings(model, options):
        return None, None
    # The estimate runs before the run's own prompt check.
    require_text_prompt(prompt)
    limit = reply_limit(options)
    system_prompt = options.get("system_prompt", "")
    expected_tokens = max(
        1,
        estimate_prompt_tokens(prompt)
        + estimate_prompt_tokens(_system_text(system_prompt, ensure_ascii=True)),
    )
    maximum_tokens = _max_input_tokens(
        model,
        prompt,
        _system_text(system_prompt, ensure_ascii=False),
        _options_text(model, options),
    )
    return (
        _priced_tokens(model, options, expected_tokens, limit),
        _priced_tokens(model, options, maximum_tokens, limit),
    )


def estimate_budget(
    config: dict[str, Any], models: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Estimate against an already-resolved pricing ledger when supplied."""
    pricing_resolution = resolve_pricing(
        models if models is not None else resolve_models(config)
    )
    models = pricing_resolution["models"]
    work = _budget_work(config, models)
    requests = len(work) * len(models)
    possible_requests = len(models) * sum(
        _retry_max_attempts(options) for _, options in work
    )
    retry_max_attempts = max(
        (_retry_max_attempts(options) for _, options in work), default=1
    )
    costs: list[float | None] = []
    maximum_costs: list[float | None] = []
    for model in models:
        request_costs = [
            _request_costs(model, prompt, options) for prompt, options in work
        ]
        expected = [cost for cost, _ in request_costs if cost is not None]
        costs.append(sum(expected) if len(expected) == len(work) else None)
        highest = [
            cost * _retry_max_attempts(options)
            for (_, cost), (_, options) in zip(request_costs, work)
            if cost is not None
        ]
        maximum_costs.append(sum(highest) if len(highest) == len(work) else None)
    cost = (
        None
        if any(item is None for item in costs)
        else sum(cast(float, item) for item in costs)
    )
    maximum_cost = (
        None
        if any(item is None for item in maximum_costs)
        else sum(cast(float, item) for item in maximum_costs)
    )
    return {
        "requests": requests,
        "possible_requests": possible_requests,
        "retry_max_attempts": retry_max_attempts,
        "estimated_cost_usd": cost,
        "maximum_estimated_cost_usd": (maximum_cost),
        "pricing_ledger": pricing_resolution["ledger"],
        "pricing_fingerprint": pricing_resolution["fingerprint"],
    }


COVERAGE_REFUSAL = (
    "pricing coverage is incomplete; run --pricing-check and resolve "
    "unknown, undated, or stale model prices before a paid benchmark"
)


def _cap(key: str, value: Any, kind: type[int | float]) -> Any:
    try:
        number = kind(value)
        if not math.isfinite(number):
            raise ValueError(key)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{key} must be a number, not {value!r}") from None
    return number


def budget_limits(
    config: dict[str, Any],
    budget: dict[str, Any],
    models: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The configured caps and every refusal `check_budget` makes, in its order."""
    max_requests = config.get("max_requests")
    max_cost = config.get("max_estimated_cost_usd")
    request_cap = (
        None if max_requests is None else _cap("max_requests", max_requests, int)
    )
    cost_cap = (
        None if max_cost is None else _cap("max_estimated_cost_usd", max_cost, float)
    )
    violations = []
    if config.get("require_current_pricing"):
        coverage = pricing_coverage_report(
            models if models is not None else resolve_models(config),
            require_current_pricing=True,
        )
        if not coverage["enforcement_ok"]:
            violations.append(COVERAGE_REFUSAL)
    if request_cap is not None and budget["possible_requests"] > request_cap:
        violations.append(
            f"possible requests {budget['possible_requests']} exceed max_requests {max_requests}"
        )
    cost = budget["maximum_estimated_cost_usd"]
    if cost_cap is not None:
        if cost is None:
            reason = unknown_cost_reason(config, models) or "pricing is unknown"
            violations.append(f"{reason}; cannot enforce max_estimated_cost_usd")
        elif cost > cost_cap:
            violations.append(
                f"estimated cost ${cost:.6f} exceeds max_estimated_cost_usd ${cost_cap:.6f}"
            )
    return {
        "max_requests": request_cap,
        "max_estimated_cost_usd": cost_cap,
        "violations": violations,
    }


def check_budget(config: dict[str, Any]) -> dict[str, Any]:
    models = resolve_models(config)
    budget = estimate_budget(config, models)
    violations = budget_limits(config, budget, models)["violations"]
    if violations:
        raise ValueError(violations[0])
    return budget


def native_request_error(
    config: dict[str, Any], models: list[dict[str, Any]], model: dict[str, Any]
) -> str | None:
    """The first native request check that refuses a planned request, if any."""
    try:
        for _, options in _budget_work(config, models):
            validate_native_request_options(model, options)
    except ValueError as exc:
        return str(exc)
    return None


def doctor_report(
    config: dict[str, Any],
    environment: dict[str, Any] | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    checks = []
    try:
        models = resolve_models(config)
    except ValueError as exc:
        return {
            "ok": False,
            "models": 0,
            "checks": [{"ok": False, "message": str(exc)}],
        }
    pricing_coverage = pricing_coverage_report(
        models, require_current_pricing=bool(config.get("require_current_pricing"))
    )
    for model in models:
        provider = model.get("provider", "openai_compatible")
        resolved = {**PROVIDER_DEFAULTS.get(provider, {}), **model}
        if message := native_request_error(config, models, model):
            checks.append({"ok": False, "model": model["model"], "message": message})
            continue
        key_env = resolved.get("api_key_env")
        credential_source = None
        if key_env:
            if not os.environ.get(key_env):
                credential_source = "missing"
            elif environment and key_env in environment.get("before", set()):
                credential_source = "shell"
            elif environment and key_env in environment.get("loaded", set()):
                credential_source = "env_file"
            else:
                credential_source = "shell"
        if key_env and credential_source == "missing":
            checks.append(
                {
                    "ok": False,
                    "model": model["model"],
                    "message": f"environment variable {key_env} is not set",
                    "credential_source": credential_source,
                }
            )
        elif "base_url" not in resolved:
            checks.append(
                {
                    "ok": False,
                    "model": model["model"],
                    "message": "base_url is required",
                }
            )
        elif incompatible_text_smoke_reason(model):
            checks.append(
                {
                    "ok": False,
                    "model": model["model"],
                    "message": (
                        "typed-decision and other non-text catalogue types are "
                        "not eligible for the text smoke adapter"
                    ),
                }
            )
        else:
            checks.append(
                {
                    "ok": True,
                    "model": model["model"],
                    "message": "configuration looks runnable",
                    **(
                        {"credential_source": credential_source}
                        if credential_source is not None
                        else {}
                    ),
                }
            )
    for warning in pricing_coverage["warnings"]:
        checks.append(
            {
                "ok": True,
                "severity": warning["severity"],
                "model": warning["model"],
                "message": warning["message"],
            }
        )
    for warning in owner_price_warnings(config.get("models", []), models):
        checks.append(
            {
                "ok": True,
                "severity": warning["severity"],
                "model": warning["model"],
                "message": warning["message"],
            }
        )
    retirement = retirement_report(models, today or today_utc())
    # One verdict per model, in order.
    for model, entry in zip(models, retirement["models"]):
        entry.update(
            output_fields(
                entry["provider"],
                entry["model"],
                entry,
                today or today_utc(),
                bedrock_region(model.get("base_url")),
            )
        )
        name = f"{entry['provider']}:{entry['model']}"
        if message := cleared_retirement(name, entry):
            checks.append(
                {
                    "ok": True,
                    "severity": "warning",
                    "model": entry["model"],
                    "message": message,
                }
            )
    for entry in retirement["models"]:
        if entry["status"] == "retired":
            checks.append(
                {
                    "ok": False,
                    "model": entry["model"],
                    "message": f"{entry['reason']}; {entry['next_step']}",
                }
            )
        elif entry["status"] in {"retiring", "stale", "alias_unmapped"}:
            checks.append(
                {
                    "ok": True,
                    "severity": "warning",
                    "model": entry["model"],
                    "message": f"{entry['reason']}; {entry['next_step']}",
                }
            )
    report = {
        "ok": all(check["ok"] for check in checks),
        "models": len(models),
        "checks": checks,
        "pricing_coverage": pricing_coverage,
        "retirement": retirement,
        "models_data": active_label(),
    }
    if environment is not None:
        report["environment"] = {
            "source": environment["source"],
            "path": environment["path"],
            "status": environment.get("status", "not_checked"),
        }
    return report


def _metric(summary: dict[str, Any], path: tuple[str, ...]) -> float | None:
    value: Any = summary
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def compare_results(
    baseline: dict[str, Any],
    current: dict[str, Any],
    thresholds: dict[str, float] | None = None,
) -> dict[str, Any]:
    defaults = {
        "latency_p95": 0.25,
        "success_rate": -0.05,
        "valid_output_rate": -0.05,
        "cost": 0.25,
    }
    thresholds = {**defaults, **(thresholds or {})}
    comparability, warnings, incompatibility = _comparison_evidence(baseline, current)
    decision = current.get("decision")
    current_failed = isinstance(decision, dict) and decision.get("state") == "fail"
    if current_failed:
        warnings.append("the current result's own decision is fail")
    cost_evidence_unknown = any(
        legacy_cost_evidence(result)
        or (
            result.get("schema_version") == 1
            and result.get("cost_confidence") != "complete"
        )
        for result in (baseline, current)
    )
    if cost_evidence_unknown:
        warnings.append(
            "one or both results have unverified cost completeness; cost deltas are unavailable"
        )
    previous = {
        model.get("name", model.get("model")): model for model in baseline["models"]
    }
    rows = []
    current_names = {
        model.get("name", model.get("model")) for model in current["models"]
    }
    if comparability == "incompatible":
        names = sorted(previous.keys() | current_names)
        return {
            "ok": False,
            "comparability": comparability,
            "cost_comparability": "incompatible",
            "warnings": warnings,
            "models": [
                {
                    "name": name,
                    "status": "incompatible",
                    "regressions": [incompatibility],
                }
                for name in names
            ],
        }
    for name in previous.keys() - current_names:
        rows.append({"name": name, "status": "removed", "regressions": ["removed"]})
    for model in current["models"]:
        name = model.get("name", model.get("model"))
        if name not in previous:
            rows.append({"name": name, "status": "added", "regressions": []})
            continue
        old_summary = previous[name]["summary"]
        new_summary = model["summary"]
        old_latency = _metric(old_summary, ("latency_seconds", "p95"))
        new_latency = _metric(new_summary, ("latency_seconds", "p95"))
        old_cost = old_summary.get("estimated_cost_usd")
        new_cost = new_summary.get("estimated_cost_usd")
        if cost_evidence_unknown:
            old_cost = new_cost = None
        success_delta = new_summary.get("success_rate", 0) - old_summary.get(
            "success_rate", 0
        )
        old_valid_output = old_summary.get("valid_output_rate")
        new_valid_output = new_summary.get("valid_output_rate")
        valid_output_delta = (
            None
            if old_valid_output is None or new_valid_output is None
            else new_valid_output - old_valid_output
        )
        latency_delta = (
            None
            if old_latency is None or new_latency is None
            else new_latency - old_latency
        )
        cost_delta = (
            None if old_cost is None or new_cost is None else new_cost - old_cost
        )
        regressions = []
        if latency_delta is not None and (
            (old_latency == 0 and latency_delta > thresholds.get("latency_p95", 0))
            or (
                old_latency is not None
                and old_latency > 0
                and latency_delta / old_latency > thresholds.get("latency_p95", 1)
            )
        ):
            regressions.append("latency_p95")
        if success_delta < thresholds.get("success_rate", -1):
            regressions.append("success_rate")
        if (
            valid_output_delta is None
            or valid_output_delta < thresholds["valid_output_rate"]
        ):
            regressions.append("valid_output_rate")
        if cost_delta is not None and (
            (old_cost == 0 and cost_delta > thresholds.get("cost", 0))
            or (
                old_cost not in {None, 0}
                and cost_delta / old_cost > thresholds.get("cost", float("inf"))
            )
        ):
            regressions.append("cost")
        rows.append(
            {
                "name": name,
                "status": "compared",
                "latency_p95_delta_seconds": latency_delta,
                "cost_delta_usd": cost_delta,
                "success_rate_delta": success_delta,
                "valid_output_rate_delta": valid_output_delta,
                "regressions": regressions,
            }
        )
    return {
        "ok": not current_failed and not any(row["regressions"] for row in rows),
        "cost_comparability": "unknown" if cost_evidence_unknown else comparability,
        "comparability": comparability,
        "warnings": warnings,
        "models": rows,
    }


def _comparison_evidence(
    baseline: dict[str, Any], current: dict[str, Any]
) -> tuple[str, list[str], str | None]:
    """Classify whether metric deltas use the same output-contract evidence."""
    for result in (baseline, current):
        labels = [
            str(model.get("name", model.get("model")))
            for model in result.get("models", [])
            if isinstance(model, dict)
        ]
        if len(labels) != len(set(labels)):
            return (
                "incompatible",
                [
                    (
                        "one or both results contain duplicate model names; "
                        "metric deltas are ambiguous"
                    )
                ],
                "duplicate_model_name",
            )
    baseline_provenance = baseline.get("provenance")
    current_provenance = current.get("provenance")
    if not isinstance(baseline_provenance, dict) or not isinstance(
        current_provenance, dict
    ):
        return (
            "unknown",
            ["one or both results lack provenance; compare metric deltas with care"],
            None,
        )
    if (
        baseline_provenance.get("schema_version") != 1
        or current_provenance.get("schema_version") != 1
        or not isinstance(baseline_provenance.get("contract_sha256"), str)
        or not isinstance(current_provenance.get("contract_sha256"), str)
    ):
        return (
            "unknown",
            [
                (
                    "one or both results have unsupported provenance; "
                    "compare metric deltas with care"
                )
            ],
            None,
        )
    old_validator = baseline_provenance.get("validator_version")
    new_validator = current_provenance.get("validator_version")
    valid_versions = all(
        isinstance(value, str) and value for value in (old_validator, new_validator)
    )
    if valid_versions and old_validator != new_validator:
        return (
            "incompatible",
            [
                "results use different output validator semantics; metric deltas are not comparable"
            ],
            "validator_changed",
        )
    if baseline_provenance["contract_sha256"] != current_provenance["contract_sha256"]:
        return (
            "incompatible",
            [
                (
                    "results use different output-contract evidence; "
                    "metric deltas are not comparable"
                )
            ],
            "contract_changed",
        )
    if not valid_versions:
        return (
            "unknown",
            [
                "one or both results lack an output validator semantics version; compare metric deltas with care"
            ],
            None,
        )
    return "compatible", [], None


def _base_urls(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "base_url" and isinstance(item, str):
                yield item
            else:
                yield from _base_urls(item)
    elif isinstance(value, list):
        for item in value:
            yield from _base_urls(item)


def load_source_config(path: Any) -> dict[str, Any] | None:
    """The raw config a result recorded, or None when it cannot be read."""
    try:
        loaded = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def is_network_path(path: str) -> bool:
    r"""A Windows UNC or `\\?\` path: reading it can reach another host."""
    return path.replace("/", "\\").startswith("\\\\")


def load_replay_source(path: str | None) -> dict[str, Any] | None:
    """The recorded source config, only from the form a run records it in.

    A run records a resolved absolute path. A relative path, or one that leads
    elsewhere when followed (`/proc/self/cwd/...`), could name a file shipped
    beside a crafted result, which must not vouch for its routes. A network
    path could name a file on the sender's host and is not even resolved.
    """
    if (
        not path
        or is_network_path(path)
        or not os.path.isabs(path)
        or os.path.realpath(path) != path
    ):
        return None
    return load_source_config(path)


def _check_replay_routes(config: dict[str, Any], source: dict[str, Any] | None) -> None:
    """Refuse a route that neither a public provider nor the source config names.

    A masked route passes: it is refused before any request.
    """
    known = {
        route.rstrip("/")
        for route in [*_base_urls(PROVIDER_DEFAULTS), *_base_urls(source)]
    }
    unlisted = sorted(
        {
            str(mask_base_url(route))
            for route in _base_urls(config)
            if "[REDACTED]" not in route and route.rstrip("/") not in known
        }
    )
    if unlisted:
        raise ValueError(
            f"result names a base_url that is neither a public provider route nor "
            f"in its source config: {', '.join(unlisted)}; your provider key would "
            f"be sent there. Pass --trust-result-routes only if you trust the file."
        )


def _use_recorded_env_files(
    config: dict[str, Any], source: dict[str, Any] | None
) -> None:
    """Take `env_file`, also of each environment, from the source config only.

    The result's own value could name a file shipped beside it.
    """
    environments = config.get("environments")
    recorded = (source or {}).get("environments")
    scopes = [(config, source)]
    if isinstance(environments, dict):
        recorded = recorded if isinstance(recorded, dict) else {}
        scopes += [(env, recorded.get(name)) for name, env in environments.items()]
    for scope, origin in scopes:
        if not isinstance(scope, dict):
            continue
        scope.pop("env_file", None)
        if isinstance(origin, dict) and "env_file" in origin:
            scope["env_file"] = origin["env_file"]


def _masks_to(route: str, recorded: str, provider: str) -> bool:
    """Whether a result of this provider can hold `route` as `recorded`."""
    if mask_base_url(route) == recorded:
        return True
    # Before `meta` was native its route was not public, so results of other
    # providers saved then hold it masked.
    return (
        provider != "meta"
        and route.rstrip("/") == PROVIDER_DEFAULTS["meta"]["base_url"]
        and mask_unlisted_base_url(route) == recorded
    )


def restored_base_url(
    model: dict[str, Any], source: dict[str, Any] | None, action: str
) -> str:
    """The route a result masked, from the config that ran it, or a refusal.

    Only one distinct route may mask to the recorded value; no network, no
    discovery and no env file is involved.
    """
    recorded = model["base_url"]
    if not isinstance(recorded, str) or "[REDACTED]" not in recorded:
        return cast(str, recorded)
    provider = model.get("provider", "openai_compatible")
    candidates = {*_base_urls(source)}
    if "base_url" in PROVIDER_DEFAULTS.get(provider, {}):
        candidates.add(PROVIDER_DEFAULTS[provider]["base_url"])
    matches = {item for item in candidates if _masks_to(item, recorded, provider)}
    if len(matches) > 1:
        raise ValueError(
            f"result masks base_url for {provider}:{model.get('model')}; several "
            f"routes in the source config mask to the same value"
        )
    if not matches:
        raise ValueError(
            f"result masks base_url for {provider}:{model.get('model')}; "
            f"{action} needs the source config that ran it"
        )
    return matches.pop()


_SOURCE_MODEL_KEYS = ("adapter", "response", "latency_seconds", "ttft_seconds")


def _entry_name(entry: dict[str, Any]) -> Any:
    """The name a run gives a model: its `name`, else its model ID."""
    return result_model_name(entry)


def _matching_source_model(
    model: dict[str, Any], config: dict[str, Any] | None
) -> dict[str, Any]:
    """The one config model a result model came from, or {} when none or several."""
    entries = config.get("models") if isinstance(config, dict) else None
    entries = [entry for entry in entries or [] if isinstance(entry, dict)]
    provider = model.get("provider", "openai_compatible")
    name = model.get("name")
    same_model = [
        entry
        for entry in entries
        if (entry.get("provider") or "openai_compatible", entry.get("model"))
        == (provider, model.get("model"))
    ]
    if len(same_model) > 1 and name is not None:
        same_model = [entry for entry in same_model if _entry_name(entry) == name]
    if same_model:
        return same_model[0] if len(same_model) == 1 else {}
    named = [
        entry for entry in entries if name is not None and entry.get("name") == name
    ]
    return named[0] if len(named) == 1 else {}


def _alias_map(config: Any) -> dict[str, Any]:
    aliases = config.get("aliases") if isinstance(config, dict) else None
    return aliases if isinstance(aliases, dict) else {}


def _file_model_entries(source: dict[str, Any] | None) -> Iterator[Any]:
    """Every model a raw config can run: its models, environments and aliases."""
    if not isinstance(source, dict):
        return
    top = _alias_map(source)
    environments = source.get("environments")
    overlays = (
        [env for env in (environments or {}).values() if isinstance(env, dict)]
        if isinstance(environments, dict)
        else []
    )
    for scope in [source, *overlays]:
        aliases = {**top, **_alias_map(scope)} if scope is not source else top
        models = scope.get("models")
        for entry in models if isinstance(models, list) else []:
            yield aliases.get(entry) if isinstance(entry, str) else entry
        yield from aliases.values()


def _route(entry: dict[str, Any], provider: str) -> str | None:
    route = entry.get("base_url") or PROVIDER_DEFAULTS.get(provider, {}).get("base_url")
    return str(route).rstrip("/") if route else None


def _header_names(headers: Any) -> set[str]:
    return (
        {str(key).casefold() for key in headers} if isinstance(headers, dict) else set()
    )


def _file_headers(
    model: dict[str, Any],
    source: dict[str, Any] | None,
    recorded: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Headers of the one file entry for this provider, model and route, or none.

    An entry without headers counts as an empty set, so a config whose entries
    disagree sends nothing. With a recorded model, its header names must match.
    """
    provider = model.get("provider", "openai_compatible")
    found = {
        json.dumps(entry.get("headers") or {}, sort_keys=True): entry.get("headers")
        for entry in _file_model_entries(source)
        if isinstance(entry, dict)
        and (entry.get("provider") or "openai_compatible") == provider
        and entry.get("model") == model.get("model")
        and _route(entry, provider) == _route(model, provider)
    }
    if len(found) != 1:
        return {}
    headers = next(iter(found.values()))
    if not isinstance(headers, dict) or not headers:
        return {}
    if recorded is not None and _header_names(headers) != _header_names(
        recorded.get("headers")
    ):
        return {}
    return {"headers": headers}


def _replay_overlays(config: dict[str, Any], source: dict[str, Any] | None) -> None:
    """Drop the recorded `[REDACTED]` headers from the copied overlays.

    An `--env` or alias overlay replaces the replayed models, so its entries
    take their headers from the config file the same way the models do.
    """
    entries = [*_alias_map(config).values()]
    environments = config.get("environments")
    for overlay in environments.values() if isinstance(environments, dict) else []:
        if not isinstance(overlay, dict):
            continue
        entries += [
            item for item in overlay.get("models") or [] if isinstance(item, dict)
        ]
        entries += _alias_map(overlay).values()
        for item in overlay.get("discovery") or []:
            if isinstance(item, dict):
                item.pop("headers", None)
    for entry in entries:
        if isinstance(entry, dict):
            recorded = {"headers": entry.pop("headers", None)}
            entry.update(_file_headers(entry, source, recorded))


def _source_model_extras(
    model: dict[str, Any], recorded: dict[str, Any] | None
) -> dict[str, Any]:
    """Keys the result's model rows drop, from the recorded source config."""
    return {
        key: value
        for key, value in _matching_source_model(model, recorded).items()
        if key in _SOURCE_MODEL_KEYS
    }


def _priced_by_overlay(row: dict[str, Any]) -> bool:
    metadata = row.get("pricing_metadata")
    return isinstance(metadata, dict) and metadata.get("source") == OVERLAY_SOURCE


def replay_config(
    result: dict[str, Any],
    source: dict[str, Any] | None = None,
    *,
    trust_routes: bool = False,
) -> dict[str, Any]:
    if "source_config" not in result:
        raise ValueError("result does not include source_config; cannot replay exactly")
    config = copy.deepcopy(result["source_config"])
    replay_model_keys = (
        "provider",
        "model",
        "name",
        "base_url",
        "api_key_env",
        "api_version",
        "deployment",
        "deployment_type",
        "max_tokens_parameter",
        "capabilities",
        "supports_temperature",
    )
    pricing_model_keys = (
        "input_cost_per_million",
        "output_cost_per_million",
        "cached_input_cost_per_million",
        "cache_write_input_cost_per_million",
        "pricing_tiers",
        "pricing_metadata",
    )
    pricing_ledger: dict[tuple[str, Any], list[dict[str, Any]]] = {}
    for entry in result.get("pricing_ledger", []):
        if isinstance(entry, dict) and entry.get("model"):
            key = (entry.get("provider", "openai_compatible"), entry["model"])
            pricing_ledger.setdefault(key, []).append(entry)
    # The ledger keeps model order, so the n-th result model sharing a provider
    # and model takes the n-th ledger row.
    used: dict[tuple[str, Any], int] = {}

    def ledger_row(model: dict[str, Any]) -> dict[str, Any]:
        key = (model.get("provider", "openai_compatible"), model["model"])
        position = used.get(key, 0)
        used[key] = position + 1
        rows = pricing_ledger.get(key, [])
        row = rows[position] if position < len(rows) else {}
        if not _priced_by_overlay(row):
            return row
        # The overlay file may have changed since, so take only the owner's own
        # prices and let this command's layers price the rest.
        owner = _matching_source_model(model, result["source_config"])
        return {} if _priced_by_overlay(owner) else owner

    config["models"] = [
        {
            **{key: model[key] for key in replay_model_keys if key in model},
            **(
                {"base_url": restored_base_url(model, source, "--replay")}
                if "base_url" in model
                else {}
            ),
            **{key: pricing[key] for key in pricing_model_keys if key in pricing},
            **_source_model_extras(model, result["source_config"]),
        }
        for model in result["models"]
        for pricing in [ledger_row(model)]
    ]
    for model in config["models"]:
        model.update(
            _file_headers(
                model, source, _matching_source_model(model, result["source_config"])
            )
        )
    _replay_overlays(config, source)
    config["discovery"] = []
    settings = result.get("settings", {})
    for setting in ("repetitions", "warmups", "concurrency", "suite_repetitions"):
        if setting in settings:
            config[setting] = settings[setting]
    if settings.get("request"):
        config["request"] = settings["request"]
    if not trust_routes:
        _check_replay_routes(config, source)
        _use_recorded_env_files(config, source)
    return config


def _prompt_matrix(result: dict[str, Any]) -> str:
    """One column from the model summary, for a run without test profiles."""
    lines = ["| Model | prompt |", "|---|---:|"]
    for model in result["models"]:
        summary = model.get("summary", {})
        rate = summary.get("valid_output_rate", summary.get("success_rate"))
        lines.append(
            f"| {model['name']} | {'n/a' if rate is None else f'{rate:.0%}'} |"
        )
    return "\n".join(lines) + "\n"


def matrix_report(result: dict[str, Any]) -> str:
    profile_names = []
    for model in result["models"]:
        for profile in model.get("profiles", []):
            if profile["name"] not in profile_names:
                profile_names.append(profile["name"])
    if not profile_names:
        return _prompt_matrix(result)
    lines = [
        "| Model | " + " | ".join(profile_names) + " |",
        "|---|" + "|".join("---:" for _ in profile_names) + "|",
    ]
    for model in result["models"]:
        by_name = {profile["name"]: profile for profile in model.get("profiles", [])}
        values = []
        for name in profile_names:
            profile = by_name.get(name)
            if not profile:
                values.append("n/a")
            else:
                rate = profile["summary"].get(
                    "valid_output_rate", profile["summary"].get("success_rate", 0)
                )
                values.append(f"{rate:.0%}")
        lines.append(f"| {model['name']} | " + " | ".join(values) + " |")
    return "\n".join(lines) + "\n"


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_saved_result(
    path: Path, label: str, *, replay: bool = False
) -> dict[str, Any]:
    """Read a saved result and check the fields a comparison or replay reads."""
    shown = f"{label} {os.fsencode(path).decode('utf-8', 'backslashreplace')}"
    try:
        text = path.read_text(encoding="utf-8")
        result = json.loads(text)
    except OSError as exc:
        raise ValueError(
            f"{shown}: cannot read the file ({exc.strerror or exc})"
        ) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        position = (
            f" (line {exc.lineno} column {exc.colno})"
            if isinstance(exc, json.JSONDecodeError)
            else ""
        )
        raise ValueError(f"{shown}: not valid JSON{position}") from exc
    refusal = f"{shown} is not a saved result"
    if not isinstance(result, dict):
        raise ValueError(  # noqa: TRY004 - public saved-result error
            f"{refusal}: expected a JSON object"
        )
    models = result.get("models")
    if not isinstance(models, list) or not all(isinstance(m, dict) for m in models):
        raise ValueError(f"{refusal}: 'models' must be a list of objects")
    for index, model in enumerate(models):
        problem = (
            _replay_model_problem(model) if replay else _comparison_field_problem(model)
        )
        if problem:
            raise ValueError(f"{refusal}: models[{index}] {problem}")
    problem = _replay_result_problem(result) if replay else None
    if problem:
        raise ValueError(f"{refusal}: {problem}")
    return result


def _replay_model_problem(model: dict[str, Any]) -> str | None:
    if not isinstance(model.get("model"), str) or not model["model"]:
        return "has no 'model' ID"
    if "provider" in model and not isinstance(model["provider"], str):
        return "has a 'provider' that is not a string"
    return None


def _replay_result_problem(result: dict[str, Any]) -> str | None:
    """Name the first top-level field `replay_config` reads with the wrong type."""
    expected = (
        ("settings", dict, "an object"),
        ("pricing_ledger", list, "a list"),
        ("source_config_path", str, "a string"),
    )
    for key, kind, article in expected:
        if key in result and not isinstance(result[key], kind):
            return f"'{key}' must be {article}"
    return None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _comparison_field_problem(model: dict[str, Any]) -> str | None:
    """Name the first field `compare_results` reads that has the wrong type."""
    for key in ("name", "model"):
        if key in model and not isinstance(model[key], str):
            return f"has a '{key}' that is not a string"
    if "name" not in model and "model" not in model:
        return "has no string 'name' or 'model'"
    summary = model.get("summary")
    if not isinstance(summary, dict):
        return "has no 'summary' object"
    optional = {
        "valid_output_rate": summary.get("valid_output_rate"),
        "estimated_cost_usd": summary.get("estimated_cost_usd"),
        "latency_seconds.p95": _metric(summary, ("latency_seconds", "p95")),
    }
    required = {"success_rate": summary.get("success_rate", 0)}
    for field, value in required.items():
        if not _is_number(value):
            return f"has a summary '{field}' that is not a number"
    for field, value in optional.items():
        if value is not None and not _is_number(value):
            return f"has a summary '{field}' that is not a number"
    return None
