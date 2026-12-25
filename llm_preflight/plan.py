"""The no-spend run plan and the budget it enforces."""

from __future__ import annotations

import json
import math
from datetime import date
from pathlib import Path
from typing import Any, cast
from unicodedata import east_asian_width

from . import catalog as model_catalog
from . import model_data
from . import retirements as retirement_data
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
from .eligibility import smoke_eligibility_report
from .features import apply_environment, apply_model_aliases, apply_provider_presets
from .presets import preset_warnings
from .pricing import (
    annotate_coverage,
    estimate_sample_cost,
    owner_price_warnings,
    pricing_coverage_report,
    pricing_freshness_report,
    resolve_pricing,
    sets_write_rate,
    tier_ends,
)
from .providers import bedrock_region
from .redaction import mask_base_url, without_credentials
from .retirements import output_fields, retirement_report, unique_next_commands
from .runner import (
    load_config,
    profile_request_breakdown,
    profile_selector_text,
    require_text_prompt,
    run_counts,
    select_test_profiles,
    validate_config_validations,
)
from .security import require_https_for_credentials


def _selected_test_names(
    config: dict[str, Any], profile_selector: str | None
) -> list[str]:
    if profile_selector:
        return [
            profile["name"]
            for profile in select_test_profiles(config, profile_selector)
        ]
    if config.get("prompt_name"):
        return [config["prompt_name"]]
    return ["config prompt"]


def _test_breakdown(
    config: dict[str, Any], profile_selector: str | None
) -> list[dict[str, Any]]:
    if profile_selector:
        return profile_request_breakdown(
            select_test_profiles(config, profile_selector),
            run_counts(config)[2],
        )
    repetitions = run_counts(config)[1]
    return [
        {
            "name": config.get("prompt_name", "config prompt"),
            "requests_per_model": repetitions,
            "details": f"{repetitions} repetitions",
        }
    ]


def require_text_model_ids(models: list[dict[str, Any]]) -> None:
    """Refuse a number as a model ID where it would be read as text."""
    for model in models:
        if isinstance(model.get("model"), (int, float)):
            raise ValueError(f"'model' must be a string, got {model['model']!r}")  # noqa: TRY004


def dry_run_plan(
    config: dict[str, Any],
    profile_selector: str | None = None,
    today: date | None = None,
    *,
    pricing_evidence: bool = False,
    owner_models: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The no-spend plan shared by `--dry-run` and the MCP `dry_run_plan` tool.

    `pricing_evidence` adds the resolved pricing ledger and its fingerprint.
    The CLI leaves them out of the plan an approval receipt hashes. A receipt
    hashes the whole plan, so a change to the plan's shape makes receipts
    written for the old shape verify as `mismatch`. Never mask a value here;
    printed plans go through `dry_run_output`. `owner_models` is the owner's
    original model rows when `config["models"]` already holds resolved rows.
    """
    require_text_model_ids(config.get("models", []))
    budget_config = config_with_profiles(config, profile_selector)
    budget = estimate_budget(budget_config)
    configured_profiles = budget_config.get("profiles")
    profile_selector = profile_selector or (
        profile_selector_text(configured_profiles) if configured_profiles else None
    )
    discovery_notes: list[dict[str, str]] = []
    models = model_catalog.resolve_models(config, notes=discovery_notes)
    for model in models:
        route = {
            **PROVIDER_DEFAULTS.get(model.get("provider", "openai_compatible"), {}),
            **model,
        }
        if "base_url" in route:
            require_https_for_credentials(route, route["base_url"])
    selected = {
        (model.get("provider", "openai_compatible"), model["model"]) for model in models
    }
    retirements = retirement_report(models, today or retirement_data.today_utc())
    for entry in retirements["models"]:
        replacement = entry.get("replacement")
        if replacement and (entry["provider"], replacement) in selected:
            entry["next_step"] = (
                f"provider names {replacement} as the replacement; it is already "
                f"in this plan ({entry['source_url']})"
            )
            entry.pop("next_command", None)
    retirements["next_commands"] = unique_next_commands(retirements["models"])
    plan = {
        "benchmark": config.get("name", "llm-benchmark"),
        # The receipt hashes this plan. Keep model id, base URL and mock
        # response with only credential strings masked. catalog_output is the
        # redacted form printed by --catalog; do not use it here.
        "models": [
            without_credentials(
                {key: value for key, value in model.items() if key != "headers"}
            )
            for model in models
        ],
        "tests": _selected_test_names(config, profile_selector),
        "test_breakdown": _test_breakdown(config, profile_selector),
        "requests": budget["requests"],
        "possible_requests": budget["possible_requests"],
        "retry_max_attempts": budget["retry_max_attempts"],
        "estimated_cost_usd": budget["estimated_cost_usd"],
        "maximum_estimated_cost_usd": budget["maximum_estimated_cost_usd"],
        "budget_limits": budget_limits(budget_config, budget, models),
        "pricing_warnings": [
            *pricing_freshness_report(
                models,
                today,
                enforce_override_freshness=bool(config.get("require_current_pricing")),
            )["warnings"],
            *owner_price_warnings(
                config.get("models", []) if owner_models is None else owner_models,
                models,
            ),
        ],
        "pricing_coverage": pricing_coverage_report(
            models,
            today,
            require_current_pricing=bool(config.get("require_current_pricing")),
        ),
        "smoke_eligibility": smoke_eligibility_report(models, config, today),
        "retirements": retirements,
        "configuration_warnings": [
            *preset_warnings(config, models),
            *discovery_notes,
        ],
        "presets": config.get("presets", []),
        "request": without_credentials(
            config.get("request", {"temperature": 0, "max_output_tokens": 256})
        ),
        "save_responses": config.get("save_responses", False),
        "stop_on": config.get("stop_on", "none"),
    }
    if pricing_evidence:
        plan["pricing_ledger"] = budget["pricing_ledger"]
        plan["pricing_fingerprint"] = budget["pricing_fingerprint"]
    return plan


def output_retirements(plan: dict[str, Any], today: date) -> list[dict[str, Any]]:
    """The plan's verdicts with the fields only printed output carries."""
    # One verdict per plan model, in order.
    return [
        {
            **entry,
            **output_fields(
                entry["provider"],
                entry["model"],
                entry,
                today,
                bedrock_region(model.get("base_url")),
            ),
        }
        for model, entry in zip(plan["models"], plan["retirements"]["models"])
    ]


def plan_benchmark(plan: dict[str, Any]) -> Any:
    """The plan's name as a result names it. The plan keeps a null `name`, so
    receipts written for it still verify."""
    return "llm-benchmark" if plan["benchmark"] is None else plan["benchmark"]


def dry_run_output(plan: dict[str, Any], today: date | None = None) -> dict[str, Any]:
    """Copy of a plan for stdout: each row's `base_url` masked, and where each
    model fact came from. Receipts hash the plan, never this copy."""
    today = today or retirement_data.today_utc()
    output = {**plan, "models_data": model_data.active_label()}
    if "benchmark" in plan:
        output["benchmark"] = plan_benchmark(plan)
    if "retirements" in plan:
        output["retirements"] = {
            **plan["retirements"],
            "models": output_retirements(plan, today),
        }
    if "pricing_coverage" in plan:
        output["pricing_coverage"] = annotate_coverage(plan["pricing_coverage"], today)
    for key in ("models", "catalog_candidates"):
        if key in output:
            output[key] = [
                {**row, "base_url": mask_base_url(row["base_url"])}
                if "base_url" in row
                else row
                for row in output[key]
            ]
    return output


def config_with_profiles(
    config: dict[str, Any], profile_selector: str | None
) -> dict[str, Any]:
    budget_config = dict(config)
    if profile_selector:
        budget_config["profiles"] = profile_selector
    return budget_config


def load_candidate_config(path: Path) -> dict[str, Any]:
    """The candidate file loaded the way `--dry-run` loads it."""
    try:
        config = load_config(path)
        config = apply_provider_presets(
            apply_model_aliases(apply_environment(config, None))
        )
        validate_config_validations(config)
    except (TypeError, AttributeError):
        raise ValueError("candidate config has a value of the wrong type") from None
    return config


def candidate_plan(path: Path) -> dict[str, Any]:
    """The plan `--dry-run` would print for the candidate file at `path`."""
    config = load_candidate_config(path)
    try:
        return dry_run_plan(config, None, today=retirement_data.today_utc())
    except (TypeError, AttributeError):
        raise ValueError("candidate config has a value of the wrong type") from None


def _retry_max_attempts(request: dict[str, Any]) -> int:
    retry = request.get("retry", {})
    if retry is True:
        retry = {}
    if not isinstance(retry, dict):
        return 2
    return max(1, int(retry.get("max_attempts", 2)))


def budget_work(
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
    """One request's cost, at the dearest of its input and cache rates."""
    sample: dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        # Absent means unreported, which prices Gemini 4 as unknown.
        "cache_write_input_tokens": 0,
    }
    geo = requested_inference_geo(model, options)
    if geo:
        sample["inference_geo"] = geo
    costs = [estimate_sample_cost(sample, model)]
    if sets_write_rate(model):
        written = {**sample, "cache_write_input_tokens": input_tokens}
        costs.append(estimate_sample_cost(written, model))
    if None in costs:
        return None
    # A cache-read rate can be the dearest; an unknown one is left out.
    read = {**sample, "cached_input_tokens": input_tokens}
    costs.append(estimate_sample_cost(read, model) or 0)
    return max(cast(list[float], costs))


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
    work = budget_work(config, models)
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
    maximum_tokens = max(
        expected_tokens,
        _max_input_tokens(
            model,
            prompt,
            _system_text(system_prompt, ensure_ascii=False),
            _options_text(model, options),
        ),
    )
    # A larger tier can be cheaper: price the end of every tier in reach.
    highest = [
        _priced_tokens(model, options, tokens, limit)
        for tokens in (*tier_ends(model, maximum_tokens), maximum_tokens)
    ]
    return (
        _priced_tokens(model, options, expected_tokens, limit),
        None if None in highest else max(cast(list[float], highest)),
    )


def estimate_budget(
    config: dict[str, Any], models: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Estimate against an already-resolved pricing ledger when supplied."""
    pricing_resolution = resolve_pricing(
        models if models is not None else resolve_models(config)
    )
    models = pricing_resolution["models"]
    work = budget_work(config, models)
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
