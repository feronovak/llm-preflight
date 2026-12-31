"""The no-spend run plan and the budget it enforces."""

from __future__ import annotations

import json
import math
import re
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from . import catalog as model_catalog
from . import clock, model_data
from .catalog import resolve_models
from .client import (
    cannot_turn_writes_off,
    is_output_limit,
    longer_cache_settings,
    needs_mistral_top_p,
    reply_limit,
    requested_inference_geo,
    sent_provider_options,
    unpriced_cache_write_settings,
    unseen_cost_settings,
    validate_native_request_options,
)
from .config import (
    load_prepared_config,
    profile_selector_text,
    run_counts,
    select_test_profiles,
    selected_profiles,
)
from .contracts import (
    DEFAULT_REQUEST,
    profile_request_options,
    prompt_fingerprint,
    request_fingerprint,
    validation_evaluator,
    validation_fingerprint,
)
from .eligibility import text_smoke_warnings
from .presets import preset_warnings
from .pricing import (
    annotate_coverage,
    bills_gemini_writes,
    cache_writes_unread,
    estimate_sample_cost,
    hours_unread,
    inference_geo_unpriced,
    is_bedrock_ergo,
    owner_price_warnings,
    pricing_coverage_report,
    pricing_freshness_report,
    prompt_sizes_unread,
    resolve_pricing,
    sets_write_rate,
    tier_ends,
    valid_token_count,
)
from .providers import bedrock_region, require_supported_providers
from .redaction import mask_base_url, without_credentials, without_private_fields
from .retirements import output_fields, retirement_report, unique_next_commands
from .transport import retry_config
from .workload import (
    profile_request_breakdown,
    profile_requests,
    require_measured_requests,
)

if TYPE_CHECKING:
    from .shapes import Plan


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
        profiles = select_test_profiles(config, profile_selector)
        rows = profile_request_breakdown(profiles, run_counts(config)[2])
        return _with_prompt_fingerprints(config, profiles, rows)
    repetitions = run_counts(config)[1]
    return [
        {
            "name": config.get("prompt_name", "config prompt"),
            "requests_per_model": repetitions,
            "details": f"{repetitions} repetitions",
            **_content_fingerprints(
                config.get("prompt"),
                validation_evaluator(config.get("validation")),
            ),
        }
    ]


def _run_request(config: dict[str, Any]) -> dict[str, Any]:
    """The request a run starts from. Same default as the runner: presets
    expand onto an empty request."""
    return dict(config.get("request", {} if config.get("presets") else DEFAULT_REQUEST))


def _has_own_settings(profile: dict[str, Any]) -> bool:
    """Whether a custom prompt sets anything; a `request` of notes does not."""
    return bool(
        profile.get("presets")
        or profile.get("system_prompt")
        or any(not key.startswith("_") for key in profile.get("request") or {})
    )


def _content_fingerprints(prompt: Any, evaluator: dict[str, Any]) -> dict[str, str]:
    """Digests of the text a config prompt sends and the rule that judges it.

    The plan prints neither, and a receipt hashes the rows."""
    digests = {"validation_sha256": validation_fingerprint(evaluator)}
    # A `null` prompt is refused later, with a message.
    if isinstance(prompt, str):
        digests["prompt_sha256"] = prompt_fingerprint(prompt)
    return digests


def _with_prompt_fingerprints(
    config: dict[str, Any],
    profiles: list[dict[str, Any]],
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Add the digests to the row of each custom prompt: its text and rule, and
    `request_sha256` where it has its own request settings."""
    request = _run_request(config)
    digests = {}
    for profile in profiles:
        if not profile.get("_custom_prompt"):
            continue
        (case,) = profile["cases"]
        added = _content_fingerprints(case["prompt"], case["evaluator"])
        if _has_own_settings(profile):
            added["request_sha256"] = request_fingerprint(
                profile_request_options(request, profile, config.get("presets"))
            )
        digests[profile["name"]] = added
    return [{**row, **digests.get(row["name"], {})} for row in rows]


def dry_run_plan(
    config: dict[str, Any],
    profile_selector: str | None = None,
    today: date | None = None,
    *,
    pricing_evidence: bool = False,
    owner_models: list[dict[str, Any]] | None = None,
) -> Plan:
    """The no-spend plan shared by `--dry-run` and the MCP `dry_run_plan` tool.

    `pricing_evidence` adds the resolved pricing ledger and its fingerprint.
    The CLI leaves them out of the plan an approval receipt hashes. A receipt
    hashes the whole plan, so a change to the plan's shape makes receipts
    written for the old shape verify as `mismatch`. Never mask a value here;
    printed plans go through `dry_run_output`. `owner_models` is the owner's
    original model rows when `config["models"]` already holds resolved rows.
    """
    require_supported_providers(config)
    require_measured_requests(config, selected_profiles(config, profile_selector))
    today = today or clock.today_utc()
    budget_config = config_with_profiles(config, profile_selector)
    budget = estimate_budget(budget_config, today=today)
    configured_profiles = budget_config.get("profiles")
    profile_selector = profile_selector or (
        profile_selector_text(configured_profiles) if configured_profiles else None
    )
    discovery_notes: list[dict[str, str]] = []
    models = model_catalog.resolve_models(config, notes=discovery_notes, today=today)
    selected = {
        (model.get("provider", "openai_compatible"), model["model"]) for model in models
    }
    retirements = retirement_report(models, today)
    for entry in retirements["models"]:
        replacement = entry.get("replacement")
        if replacement and (entry["provider"], replacement) in selected:
            entry["next_step"] = (
                f"provider names {replacement} as the replacement; it is already "
                f"in this plan ({entry['source_url']})"
            )
            entry.pop("next_command", None)
    retirements["next_commands"] = unique_next_commands(retirements["models"])
    plan: Plan = {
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
        "budget_limits": budget_limits(budget_config, budget, models, today),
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
        "retirements": retirements,
        "configuration_warnings": [
            *preset_warnings(config, models),
            *text_smoke_warnings(models),
            *discovery_notes,
        ],
        "presets": config.get("presets", []),
        "request": without_credentials(
            config.get("request", {"temperature": 0, "max_output_tokens": 256})
        ),
        "save_responses": config.get("save_responses", False),
        "stop_on": config.get("stop_on", "none"),
    }
    if plan["maximum_estimated_cost_usd"] is None:
        reason = _unknown_maximum_reason(budget_config, models, today)
        if reason:
            plan["unknown_cost_reason"] = reason
    if pricing_evidence:
        plan["pricing_ledger"] = budget["pricing_ledger"]
        plan["pricing_fingerprint"] = budget["pricing_fingerprint"]
    return plan


def output_retirements(plan: Plan, today: date) -> list[dict[str, Any]]:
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
        for model, entry in zip(
            plan["models"], plan["retirements"]["models"], strict=False
        )
    ]


def plan_benchmark(plan: Plan) -> Any:
    """The plan's name as a result names it. The plan keeps a null `name`, so
    receipts written for it still verify."""
    return "llm-benchmark" if plan["benchmark"] is None else plan["benchmark"]


def dry_run_output(plan: Plan, today: date | None = None) -> Plan:
    """Copy of a plan for stdout: each row's `base_url` masked, and where each
    model fact came from. Receipts hash the plan, never this copy."""
    today = today or clock.today_utc()
    output: Plan = {**plan, "models_data": model_data.active_label()}
    if "benchmark" in plan:
        output["benchmark"] = plan_benchmark(plan)
    if "retirements" in plan:
        output["retirements"] = {
            **plan["retirements"],
            "models": output_retirements(plan, today),
        }
    if "pricing_coverage" in plan:
        output["pricing_coverage"] = annotate_coverage(plan["pricing_coverage"], today)
    images = plan.get("request", {}).get("input_images")
    if images:
        # Only this list: elsewhere in the request a `_` key is the user's note.
        output["request"] = {
            **plan["request"],
            "input_images": without_private_fields(images),
        }
    if "models" in output:
        output["models"] = [
            {**row, "base_url": mask_base_url(row["base_url"])}
            if "base_url" in row
            else row
            for row in output["models"]
        ]
    return output


def config_with_profiles(
    config: dict[str, Any], profile_selector: str | None
) -> dict[str, Any]:
    budget_config = dict(config)
    if profile_selector:
        budget_config["profiles"] = profile_selector
    return budget_config


def candidate_plan(path: Path, today: date | None = None) -> Plan:
    """The plan `--dry-run` would print for the candidate file at `path`."""
    return dry_run_plan(load_prepared_config(path), None, today=today)


def budget_work(
    config: dict[str, Any], models: list[dict[str, Any]]
) -> list[tuple[str, dict[str, Any]]]:
    """Return every nominal request shape, including warmups, for cost safety."""
    request = _run_request(config)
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
        work.extend(
            (case["prompt"], options)
            for _level, cases in profile_requests(profile, suite_repetitions)
            for case in cases
        )
    return work


# Wide and fullwidth characters of Unicode 15.1, with the unassigned gaps between
# them. Python's own table changes between versions, and a receipt hashes the cost.
_WIDE = re.compile(
    r"[\u1100-\u115f\u231a\u231b\u2329\u232a\u23e9-\u23ec\u23f0\u23f3\u25fd\u25fe"
    r"\u2614\u2615\u2648-\u2653\u267f\u2693\u26a1\u26aa\u26ab\u26bd\u26be"
    r"\u26c4\u26c5\u26ce\u26d4\u26ea\u26f2\u26f3\u26f5\u26fa\u26fd\u2705\u270a\u270b"
    r"\u2728\u274c\u274e\u2753-\u2755\u2757\u2795-\u2797\u27b0\u27bf\u2b1b\u2b1c"
    r"\u2b50\u2b55\u2e80-\u303e\u3041-\u3247\u3250-\u4dbf\u4e00-\ua4c6\ua960-\ua97c"
    r"\uac00-\ud7a3\uf900-\ufad9\ufe10-\ufe19\ufe30-\ufe6b\uff01-\uff60\uffe0-\uffe6"
    r"\U00016fe0-\U0001b2fb\U0001f004\U0001f0cf\U0001f18e\U0001f191-\U0001f19a"
    r"\U0001f200-\U0001f320\U0001f32d-\U0001f335\U0001f337-\U0001f37c"
    r"\U0001f37e-\U0001f393\U0001f3a0-\U0001f3ca\U0001f3cf-\U0001f3d3"
    r"\U0001f3e0-\U0001f3f0\U0001f3f4\U0001f3f8-\U0001f43e\U0001f440"
    r"\U0001f442-\U0001f4fc\U0001f4ff-\U0001f53d\U0001f54b-\U0001f54e"
    r"\U0001f550-\U0001f567\U0001f57a\U0001f595\U0001f596\U0001f5a4"
    r"\U0001f5fb-\U0001f64f\U0001f680-\U0001f6c5\U0001f6cc\U0001f6d0-\U0001f6d2"
    r"\U0001f6d5-\U0001f6df\U0001f6eb\U0001f6ec\U0001f6f4-\U0001f6fc"
    r"\U0001f7e0-\U0001f7f0\U0001f90c-\U0001f93a\U0001f93c-\U0001f945"
    r"\U0001f947-\U0001f9ff\U0001fa70-\U0001faf8\U00020000-\U0003fffd]"
)


def estimate_prompt_tokens(text: str) -> int:
    """Expected input count: wide letters are one token; others are 4 chars."""
    if not text:  # a `null` prompt is refused later, with a message
        return 0
    other = len(_WIDE.sub("", text))
    return len(text) - other + other // 4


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


# Added once to a request that defines tools, for the instructions a provider
# adds by itself. Anthropic publishes 804 at most (platform.claude.com, pricing,
# "Tool use pricing", read 2026-12-26); this leaves half again over it. No other
# provider publishes a figure, so for them it is an assumption.
_TOOL_INSTRUCTION_TOKENS = 1250


# The author prefix of an OpenRouter model ID, for the providers listed above.
_OPENROUTER_AUTHORS = {
    "anthropic": "anthropic",
    "google": "gemini",
    "minimax": "minimax",
    "moonshotai": "moonshot",
    "qwen": "qwen",
    "x-ai": "xai",
}


def _added_tokens(model: dict[str, Any], options: dict[str, Any]) -> int:
    """The allowance for one request; a routed model gets its author's."""
    provider = str(model.get("provider", "openai_compatible"))
    if provider == "openrouter":
        # "~author/name-latest" is OpenRouter's alias form.
        author = str(model.get("model", "")).lstrip("~").partition("/")[0]
        provider = _OPENROUTER_AUTHORS.get(author.lower(), provider)
    allowance = _PROVIDER_ADDED_TOKENS.get(provider, _DEFAULT_ADDED_TOKENS)
    sent = sent_provider_options(model, options)
    # `functions` is the older spelling of `tools`.
    if sent.get("tools") or sent.get("functions"):
        allowance += _TOOL_INSTRUCTION_TOKENS
    return allowance


def _max_input_tokens(
    model: dict[str, Any], options: dict[str, Any], *texts: str
) -> int:
    """Upper bound on input: a text token covers at least one UTF-8 byte."""
    return _added_tokens(model, options) + sum(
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
    if cache_writes_unread(model):
        return None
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


def _unknown_cost_settings(
    model: dict[str, Any], options: dict[str, Any], today: date | None = None
) -> list[str]:
    """The settings of one request that leave its cost unknown."""
    settings = []
    # Providers meter image inputs differently; do not turn file dimensions into
    # a made-up token count for a spend gate.
    if options.get("input_images"):
        settings.append("request.input_images")
    limit = reply_limit(options)
    if not (is_output_limit(limit) and valid_token_count(limit)):
        legacy = "max_tokens" in options and "max_output_tokens" not in options
        settings.append(f"request.{'max_tokens' if legacy else 'max_output_tokens'}")
    geo = requested_inference_geo(model, options)
    if geo and inference_geo_unpriced(geo, model):
        settings.append("request.provider_options.inference_geo")
    return settings + unseen_cost_settings(model, options, today)


def unknown_cost_reason(
    config: dict[str, Any],
    models: list[dict[str, Any]] | None = None,
    today: date | None = None,
) -> str | None:
    """Which settings leave the cost unknown; None when only a price is missing."""
    if models is None:
        models = resolve_models(config, today=today)
    work = budget_work(config, models)
    settings = {
        setting
        for model in models
        for _, options in work
        for setting in _unknown_cost_settings(model, options, today)
    }
    if not settings:
        return None
    reason = f"the cost is unknown because of {', '.join(sorted(settings))}"
    longer = sorted(
        {
            repr(model["model"])
            for model in models
            for _, options in work
            if longer_cache_settings(model, options, today)
        }
    )
    if longer:
        reason += (
            f" (the cache-write rate of model {', '.join(longer)} is for the default "
            "lifetime: leave the longer one out, or check the price and set "
            'pricing_metadata.source to "user override" with '
            "cache_write_input_cost_per_million for the lifetime used)"
        )
    return reason + _unrated_write_advice(models, work, today)


def _unrated_write_advice(
    models: list[dict[str, Any]],
    work: list[tuple[str, dict[str, Any]]],
    today: date | None,
) -> str:
    """How to price the models whose price states no rate for a write they make."""
    unrated = [
        model
        for model in models
        if any(
            unpriced_cache_write_settings(model, options, today) for _, options in work
        )
    ]
    # Google reports no written count, so an added write rate would not help.
    gemini = [model for model in unrated if bills_gemini_writes(model, today)]
    # Ergo needs its own advice: an owner price is used as written.
    ergo = [model for model in unrated if is_bedrock_ergo(model)]
    # Where AWS documents no way to turn the caching off, only rates help.
    fixed = [
        model
        for model in unrated
        if cannot_turn_writes_off(model) and model not in ergo
    ]
    others = [model for model in unrated if model not in gemini + ergo + fixed]
    advice = ""
    for named, first in ((others, "keep the request from writing, or "), (fixed, "")):
        if named:
            advice += (
                f" (the price of model {_model_names(named)} states no cache-write "
                f"rate: {first}give the model its own input_cost_per_million, "
                "output_cost_per_million and cache_write_input_cost_per_million for "
                "the lifetime used, with pricing_tiers where the price has sizes)"
            )
    if ergo:
        advice += (
            f" (the price of model {_model_names(ergo)} states no cache-write rate: "
            "add cache_write_input_cost_per_million to its models data file row, or "
            "set your own input_cost_per_million and "
            "cache_write_input_cost_per_million both to the write rate, with "
            "output_cost_per_million, and pricing_tiers where the price has sizes)"
        )
    if gemini:
        advice += (
            f" (the price of model {_model_names(gemini)} states no cache-write rate "
            "and Google reports no written count: set your own "
            "input_cost_per_million at the write rate, with output_cost_per_million "
            "and no cache_write_input_cost_per_million, in pricing_tiers too where "
            "the price has sizes)"
        )
    return advice


def _model_names(models: list[dict[str, Any]]) -> str:
    return ", ".join(sorted({repr(model["model"]) for model in models}))


def _unread_prompt_size_reason(
    config: dict[str, Any], models: list[dict[str, Any]], today: date | None = None
) -> str | None:
    """Name a model whose saved price leaves a long prompt's cost unknown."""
    work = budget_work(config, models)
    for model in models:
        if prompt_sizes_unread(model) and any(
            _request_costs(model, prompt, options, today)[1] is None
            for prompt, options in work
        ):
            return (
                f"the cost of model {model['model']!r} is unknown because its saved "
                "price does not say what long prompts cost (run pricing-refresh "
                "CONFIG --write; if that changes nothing, check the price and set "
                'pricing_metadata.source to "user override", or add pricing_tiers)'
            )
    return None


def _unread_hours_reason(models: list[dict[str, Any]]) -> str | None:
    """Name a model whose saved price may be that of a cheaper hour of the day."""
    for model in models:
        if hours_unread(model):
            return (
                f"the cost of model {model['model']!r} is unknown because its saved "
                "price may be that of a cheaper hour of the day (run pricing-refresh "
                "CONFIG --write; if that changes nothing, check the dearest price and "
                'set pricing_metadata.source to "user override")'
            )
    return None


def _unread_cache_write_reason(models: list[dict[str, Any]]) -> str | None:
    """Name a model whose saved price does not say what cache writes cost."""
    for model in models:
        if cache_writes_unread(model):
            return (
                f"the cost of model {model['model']!r} is unknown because its saved "
                "price does not say what cache writes cost (run pricing-refresh "
                "CONFIG --write; if that changes nothing, check the price and set "
                'pricing_metadata.source to "user override" with '
                "cache_write_input_cost_per_million for the cache lifetime used)"
            )
    return None


def _request_costs(
    model: dict[str, Any],
    prompt: str,
    options: dict[str, Any],
    today: date | None = None,
) -> tuple[float | None, float | None]:
    """One request's expected cost and the most one attempt can cost."""
    validate_native_request_options(model, options)
    if _unknown_cost_settings(model, options, today):
        return None, None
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
            options,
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


def _total(costs: list[float]) -> float:
    """Add costs so that every Python version gets the same last digit."""
    # No request leaves only whole zeros, and a receipt hashes `0` and `0.0` apart.
    return math.fsum(costs) if float in map(type, costs) else 0


def estimate_budget(
    config: dict[str, Any],
    models: list[dict[str, Any]] | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Estimate against an already-resolved pricing ledger when supplied."""
    pricing_resolution = resolve_pricing(
        models if models is not None else resolve_models(config, today=today),
        {"today": today},
    )
    models = pricing_resolution["models"]
    work = budget_work(config, models)
    requests = len(work) * len(models)
    possible_requests = len(models) * sum(
        retry_config(options)["max_attempts"] for _, options in work
    )
    retry_max_attempts = max(
        (retry_config(options)["max_attempts"] for _, options in work), default=1
    )
    costs: list[float | None] = []
    maximum_costs: list[float | None] = []
    for model in models:
        request_costs = [
            _request_costs(model, prompt, options, today) for prompt, options in work
        ]
        expected = [cost for cost, _ in request_costs if cost is not None]
        costs.append(_total(expected) if len(expected) == len(work) else None)
        highest = [
            cost * retry_config(options)["max_attempts"]
            for (_, cost), (_, options) in zip(request_costs, work, strict=True)
            if cost is not None
        ]
        maximum_costs.append(_total(highest) if len(highest) == len(work) else None)
    cost = (
        None
        if any(item is None for item in costs)
        else _total(cast(list[float], costs))
    )
    maximum_cost = (
        None
        if any(item is None for item in maximum_costs)
        else _total(cast(list[float], maximum_costs))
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


def _unknown_maximum_reason(
    config: dict[str, Any], models: list[dict[str, Any]], today: date | None
) -> str | None:
    """Why the maximum cost is unknown; None when only a price is missing."""
    return (
        unknown_cost_reason(config, models, today)
        or _unread_hours_reason(models)
        or _unread_cache_write_reason(models)
        or _unread_prompt_size_reason(config, models, today)
    )


def budget_limits(
    config: dict[str, Any],
    budget: dict[str, Any],
    models: list[dict[str, Any]] | None = None,
    today: date | None = None,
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
            models if models is not None else resolve_models(config, today=today),
            today,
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
            priced = (
                models if models is not None else resolve_models(config, today=today)
            )
            reason = (
                _unknown_maximum_reason(config, priced, today) or "pricing is unknown"
            )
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


def check_budget(
    config: dict[str, Any],
    models: list[dict[str, Any]] | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    today = today or clock.today_utc()
    models = resolve_models(config, today=today) if models is None else models
    budget = estimate_budget(config, models, today)
    violations = budget_limits(config, budget, models, today)["violations"]
    if violations:
        raise ValueError(violations[0])
    return budget
