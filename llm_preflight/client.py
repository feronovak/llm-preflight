from __future__ import annotations

import http.client
import itertools
import json
import math
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Iterable, Sequence
from datetime import date
from typing import Any

from .constants import LONGEST_WAIT_SECONDS
from .eligibility import IncompatibleCatalogTypeError, incompatible_text_smoke_reason
from .images import input_image_parts
from .model_data import (
    BUNDLED_BEHAVIOURS,
    BUNDLED_CALL_RULES,
    BUNDLED_REQUEST_LISTS,
    OVERLAY_SOURCE,
    lookup_id,
)
from .pricing import (
    DEARER_WRITE_AUTHORS,
    bills_gemini_writes,
    default_lifetime_write_rate,
    has_public_price,
    is_bedrock_ergo,
    lists_write_storage_only,
    sets_write_rate,
    valid_token_count,
)
from .providers import (
    FOUNDRY_DEPLOYMENT_TYPES,
    PROVIDER_DEFAULTS,
    PROVIDER_OPTION_SECTIONS,
    adapter_fault,
    bedrock_region,
    has_openrouter_preset,
    has_openrouter_suffix,
    on_openrouter,
    with_provider_defaults,
)
from .redaction import REDACTED, credential_from_env, mask_base_url
from .retirements import bundled_alias
from .security import (
    DeadlineExceeded,
    open_public_url,
    require_http_url,
    require_https_for_credentials,
)

TokenUsage = dict[str, Any]
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MIN_GENERATION_WINDOW_SECONDS = 0.1
DEFAULT_MAX_OUTPUT_TOKENS = 256
MAX_OBSERVED_MODEL_CHARS = 256
# Model lists of the request checks. Claude's rules are its `behaviours` rows.
_LISTS = BUNDLED_REQUEST_LISTS
GEMINI_4_THINKING_LEVELS = _LISTS["gemini_thinking_levels"]
GEMINI_4_MODELS = frozenset(GEMINI_4_THINKING_LEVELS)
_GPT_6_PREFIXES = tuple(_LISTS["openai_gpt6_prefixes"])
# The first API version that rejects sampling parameters on every Claude model.
_NO_SAMPLING_API_VERSION = "2026-10-21"


def claude_behaviour(model_id: str) -> dict[str, Any] | None:
    """The bundled behaviour row of a Claude model; an alias reads its model's."""
    key = lookup_id("anthropic", model_id)
    key = bundled_alias("anthropic", key) or key
    return BUNDLED_BEHAVIOURS.get(("anthropic", key))


def _without_sampling(model: dict[str, Any]) -> bool:
    return str(model.get("api_version") or "") >= _NO_SAMPLING_API_VERSION


def supports_temperature(model: dict[str, Any]) -> bool:
    explicit = model.get("supports_temperature")
    if explicit is not None:
        return bool(explicit)
    capabilities = model.get("capabilities", {})
    if isinstance(capabilities, dict) and "temperature" in capabilities:
        return bool(capabilities["temperature"])
    provider = model.get("provider")
    model_id = model["model"]
    if provider == "openai":
        return not (
            model_id in _LISTS["openai_no_temperature"]
            or model_id.startswith(
                (*_LISTS["openai_no_temperature_prefixes"], *_GPT_6_PREFIXES)
            )
        )
    if provider in {"moonshot", "minimax"}:
        return False
    if provider == "anthropic":
        entry = (claude_behaviour(model_id) or {}).get("sampling_parameters")
        return not _without_sampling(model) and (
            entry is None or entry["accepts"] is True
        )
    return True


def _provider_options(options: dict[str, Any], provider: str) -> dict[str, Any]:
    configured = options.get("provider_options", {})
    if not isinstance(configured, dict):
        return {}
    if configured.keys() & PROVIDER_OPTION_SECTIONS:
        merged: dict[str, Any] = {}
        for section in ("all", provider):
            value = configured.get(section, {})
            if not isinstance(value, dict):
                raise ValueError(f"provider_options.{section} must be an object")  # noqa: TRY004 - callers catch ValueError
            merged.update(value)
        return merged
    return dict(configured)


def _is_number(value: Any, expected: int) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and value == expected
    )


MISTRAL_GREEDY_TOP_P_MODELS = frozenset(_LISTS["mistral_greedy_top_p"])


def needs_mistral_top_p(models: Sequence[dict[str, Any]]) -> bool:
    """Whether any route is a Mistral model that needs ``top_p`` 1 at temperature 0."""
    return any(
        model.get("provider") == "mistral"
        and model.get("model") in MISTRAL_GREEDY_TOP_P_MODELS
        for model in models
    )


def _reject_mistral_greedy_without_top_p_one(
    options: dict[str, Any], provider_options: dict[str, Any]
) -> None:
    temperature = provider_options.get("temperature", options.get("temperature"))
    if _is_number(temperature, 0) and not _is_number(provider_options.get("top_p"), 1):
        raise ValueError(
            "Mistral Large 4 rejects temperature 0 unless top_p is 1 (greedy "
            "sampling); set provider_options.mistral.top_p to 1 or omit temperature "
            "in the run request. The built-in tests that use the structured preset "
            "(such as agent-smoke) take top_p from provider_options.mistral.top_p "
            "in the run request"
        )


_FOUNDRY_DEPLOYMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)
_FOUNDRY_ROUTE_HINT = (
    "foundry base_url must be an https URL ending /openai/v1, "
    "for example https://<resource>.services.ai.azure.com/openai/v1"
)


def validate_foundry_route(model: dict[str, Any]) -> None:
    """Refuse a Foundry route that is not the keyed v1 OpenAI-compatible one."""
    base_url = model.get("base_url")
    if not isinstance(base_url, str) or not base_url:
        raise ValueError("foundry requires base_url; " + _FOUNDRY_ROUTE_HINT)
    parsed = urllib.parse.urlsplit(base_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.query
        or parsed.fragment
        or not parsed.path.rstrip("/").endswith("/openai/v1")
    ):
        raise ValueError(_FOUNDRY_ROUTE_HINT)
    if model.get("api_version") is not None:
        raise ValueError(
            "foundry does not accept api_version: the v1 route has no version query"
        )
    deployment = model.get("deployment")
    if "deployment" in model and not (
        isinstance(deployment, str) and _FOUNDRY_DEPLOYMENT.fullmatch(deployment)
    ):
        raise ValueError(
            "foundry deployment must be 1-64 ASCII letters, digits, '.', '_' or '-', "
            "starting with a letter or digit"
        )
    deployment_type = model.get("deployment_type")
    if "deployment_type" in model and deployment_type not in FOUNDRY_DEPLOYMENT_TYPES:
        raise ValueError(
            "foundry deployment_type must be one of "
            + ", ".join(FOUNDRY_DEPLOYMENT_TYPES)
        )


# Native routes held to one text adapter, token-limit parameter and request checks.
# Model Studio's max_tokens excludes reasoning on the combined-output models.
_QWEN_COMBINED_PARAMETER = "max_completion_tokens"
# Their APIs do not take `stream_options`.
_NO_STREAM_OPTIONS = frozenset({"mistral", "cohere", "zai"})
_NATIVE_TEXT_PROVIDERS = frozenset(
    {"moonshot", "minimax", "mistral", "meta", "cohere", "foundry", "bedrock"}
)

_META_REJECTED_OPTIONS = frozenset({"stop", "presence_penalty", "frequency_penalty"})


def _validate_meta_options(provider_options: dict[str, Any]) -> None:
    """Refuse what the Meta Model API answers with HTTP 400 or does not support."""
    rejected = sorted(_META_REJECTED_OPTIONS & provider_options.keys())
    if rejected:
        raise ValueError(
            "native meta does not support " + ", ".join(rejected) + "; remove them"
        )
    n = provider_options.get("n", 1)
    if isinstance(n, bool) or n != 1:
        raise ValueError("native meta supports n=1 only")
    if provider_options.get("logprobs"):
        raise ValueError("native meta does not support logprobs")
    if provider_options.get("reasoning_effort") == "none":
        raise ValueError("native meta rejects reasoning_effort none (HTTP 400)")


_BEDROCK_ROUTE_HINT = (
    "bedrock base_url must be https://bedrock-runtime.<region>.amazonaws.com/openai/v1 "
    "with no port, credentials or query"
)


def validate_bedrock_route(model: dict[str, Any]) -> None:
    """Refuse a Bedrock route that is not the keyed bedrock-runtime Chat route."""
    base_url = model.get("base_url")
    if not isinstance(base_url, str) or not base_url:
        raise ValueError("bedrock requires base_url; " + _BEDROCK_ROUTE_HINT)
    if bedrock_region(base_url) is None:
        raise ValueError(_BEDROCK_ROUTE_HINT)
    model_id = model.get("model")
    if not isinstance(model_id, str) or not model_id or model_id.startswith("arn:"):
        raise ValueError(
            "bedrock model must be an inference-profile ID such as "
            "global.amazon.ergo-1.0, not an ARN"
        )


def _validate_openai_service_tier(provider_options: dict[str, Any], label: str) -> None:
    """Refuse a service tier whose rates are not bundled."""
    # A tuple compares by equality, so a list or object is refused, not hashed.
    if provider_options.get("service_tier", "default") not in (
        "default",
        "standard",
        "auto",
    ):
        raise ValueError(
            f"{label} preflight supports standard service-tier pricing only"
        )


def _validate_openai_standard_pricing(
    provider_options: dict[str, Any], family: str
) -> None:
    """Refuse billing settings whose rates are not bundled."""
    _validate_openai_service_tier(provider_options, family)
    if provider_options.get("prompt_cache_retention", "30m") != "30m":
        raise ValueError(f"{family} preflight supports 30m cache-write pricing only")


def reply_limit(options: dict[str, Any]) -> Any:
    """The output limit a request sends and the cost estimate prices, as set."""
    return options.get(
        "max_output_tokens", options.get("max_tokens", DEFAULT_MAX_OUTPUT_TOKENS)
    )


def is_output_limit(limit: Any) -> bool:
    """Whether a reply limit is a positive whole number, so it bounds a reply."""
    return isinstance(limit, int) and not isinstance(limit, bool) and limit > 0


def sent_provider_options(
    model: dict[str, Any], options: dict[str, Any]
) -> dict[str, Any]:
    """The ``provider_options`` fields that go into this model's request body."""
    return _provider_options(options, _merged_section(model))


# Options that make the provider add input the prompt does not show: stored
# content or earlier turns. `cached_content` is Google's other spelling.
_UNCOUNTED_INPUT_KEYS = (
    "cachedContent",
    "cached_content",
    "previous_response_id",
    "conversation",
)
# Options that let the provider search or call a server, unless switched off.
_HOSTED_KEYS = (
    "search_parameters",
    "enable_search",
    "plugins",
    "mcp_servers",
    "data_sources",
)
_GEMINI_FUNCTION_KEYS = frozenset({"functionDeclarations", "function_declarations"})
# Anthropic's other client tools. A new version stays unexcused until listed.
_ANTHROPIC_CLIENT_TOOL_TYPES = frozenset(
    {
        "memory_20250818",
        "computer_20250124",
        "computer_20251124",
        "computer_toolset_20260801",
        "browser_toolset_20260801",
        "wait_20261101",
    }
)


def _is_client_tool(tool: Any) -> bool:
    """Whether the request holds the tool's whole definition and the caller runs it."""
    if not isinstance(tool, dict):
        return False
    if _GEMINI_FUNCTION_KEYS & tool.keys():
        return tool.keys() <= _GEMINI_FUNCTION_KEYS
    if "type" in tool:
        return tool["type"] in ("function", "custom")
    return "name" in tool


def _is_switched_off(key: str, value: Any) -> bool:
    """Whether a hosted setting's value leaves the search or server unused."""
    if key == "search_parameters":
        # Its mode is "on" when left out, so an empty object searches.
        return value is None or (isinstance(value, dict) and value.get("mode") == "off")
    return not value


def uncapped_reasoning_settings(
    model: dict[str, Any], options: dict[str, Any]
) -> list[str]:
    """The xAI reasoning that no output limit bounds, so its cost has no maximum."""
    model_id = str(model.get("model"))
    if model.get("provider") != "xai" or model_id in _LISTS["xai_no_reasoning"]:
        return []
    named = f"the reasoning of xAI model {model_id!r}, billed beyond any output limit"
    if model_id not in _LISTS["xai_reasoning_off"]:
        return [named]
    sent = sent_provider_options(model, options)
    # Each route spells the effort its own way.
    if model.get("adapter") == "openai_responses":
        reasoning = sent.get("reasoning")
        effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
        spelled = 'reasoning.effort "none"'
    else:
        effort = sent.get("reasoning_effort")
        spelled = 'reasoning_effort "none"'
    if effort == "none":
        return []
    return [f"{named} (set {spelled} in request.provider_options)"]


def unseen_cost_settings(
    model: dict[str, Any], options: dict[str, Any], today: date | None = None
) -> list[str]:
    """The settings that add input or fees whose size cannot be known."""
    sent = sent_provider_options(model, options)
    settings = [
        f"request.provider_options.{key}"
        for key in _UNCOUNTED_INPUT_KEYS
        if key in sent
    ]
    settings += hosted_tool_settings(model, options)
    settings += longer_cache_settings(model, options, today)
    settings += unpriced_cache_write_settings(model, options, today)
    settings += uncapped_reasoning_settings(model, options)
    return settings + unpriced_tier_settings(model, options)


def hosted_tool_settings(model: dict[str, Any], options: dict[str, Any]) -> list[str]:
    """The settings that let the provider search or run a tool, at its own fee."""
    sent = sent_provider_options(model, options)
    keys = [key for key in _HOSTED_KEYS if not _is_switched_off(key, sent.get(key))]
    # An empty object already switches this search on.
    if sent.get("web_search_options") is not None:
        keys.append("web_search_options")
    tools = sent.get("tools")
    if tools and not (isinstance(tools, list) and all(map(_is_client_tool, tools))):
        keys.append("tools")
    settings = [f"request.provider_options.{key}" for key in keys]
    if has_openrouter_suffix(model, "online"):
        settings.append("the :online model suffix")
    return settings


def _caller_runs_every_tool(tools: Any) -> bool:
    """Whether each tool is run by an Anthropic caller, at token cost only."""
    return isinstance(tools, list) and all(
        _is_client_tool(tool) or _is_anthropic_client_tool(tool) for tool in tools
    )


def _is_anthropic_client_tool(tool: Any) -> bool:
    """Whether the tool's type names one that Anthropic leaves to the caller."""
    if not isinstance(tool, dict):
        return False
    kind = str(tool.get("type"))
    return kind in _ANTHROPIC_CLIENT_TOOL_TYPES or kind.startswith(
        ("bash_", "text_editor_")
    )


def _every_plugin_disabled(plugins: Any) -> bool:
    """Whether each OpenRouter plugin entry is turned off for this request."""
    return isinstance(plugins, list) and all(
        isinstance(plugin, dict) and plugin.get("enabled") is False
        for plugin in plugins
    )


def may_bill_hosted_fee(model: dict[str, Any], options: dict[str, Any]) -> bool:
    """Whether a request's cost can hold a hosted fee that its usage leaves out.

    Narrower than `hosted_tool_settings`, which also bounds the maximum cost.
    """
    settings = set(hosted_tool_settings(model, options))
    sent = sent_provider_options(model, options)
    if model.get("provider") == "anthropic" and _caller_runs_every_tool(
        sent.get("tools")
    ):
        settings.discard("request.provider_options.tools")
    if on_openrouter(model) and _every_plugin_disabled(sent.get("plugins")):
        settings.discard("request.provider_options.plugins")
    return bool(settings)


# Request fields that carry a cache lifetime in `ttl`, and the lifetimes whose
# writes the listed, bundled or overlay write rate covers.
_CACHE_CONTROL_KEYS = frozenset(
    {"cache_control", "prompt_cache_options", "prompt_cache_breakpoint"}
)
_DEFAULT_CACHE_LIFETIMES = (None, "5m", "30m")
# A `cache_control` on a model whose writes add storage is kept for 5 minutes.
_STORAGE_CACHE_LIFETIMES = (None, "5m")


def _asks_longer_lifetime(value: Any, control: tuple[str | None, ...]) -> bool:
    """Whether a cache control anywhere inside `value` has a longer `ttl`.

    `control` holds the lifetimes that count as the default in `cache_control`.
    """
    if isinstance(value, list):
        return any(_asks_longer_lifetime(item, control) for item in value)
    if not isinstance(value, dict):
        return False
    return any(
        (
            key in _CACHE_CONTROL_KEYS
            and isinstance(item, dict)
            and item.get("ttl")
            not in (control if key == "cache_control" else _DEFAULT_CACHE_LIFETIMES)
        )
        or _asks_longer_lifetime(item, control)
        for key, item in value.items()
    )


def longer_cache_settings(
    model: dict[str, Any], options: dict[str, Any], today: date | None = None
) -> list[str]:
    """The settings asking for a cache lifetime the model's write rate is not for.

    An owner's own price is trusted.
    """
    if not default_lifetime_write_rate(model, today):
        return []
    sent = sent_provider_options(model, options)
    control = (
        _STORAGE_CACHE_LIFETIMES
        if lists_write_storage_only(str(model.get("model")))
        else _DEFAULT_CACHE_LIFETIMES
    )
    settings = [
        f"request.provider_options.{key}"
        for key, value in sent.items()
        if _asks_longer_lifetime({key: value}, control)
        or (key == "prompt_cache_retention" and value not in _DEFAULT_CACHE_LIFETIMES)
    ]
    if _asks_longer_lifetime(options.get("system_prompt"), control):
        settings.append("request.system_prompt")
    return [f"the cache lifetime in {setting}" for setting in settings]


_GPT_VERSION = re.compile(r"(?:ft:)?gpt-(?:daybreak-blue-)?(\d+)(?:\.(\d+))?")
# Aliases that name no version; their default snapshots were GPT-5.6 on 2026-12-28.
# Blue: `gpt-5.6-sol`; Red: `gpt-5.6-cyber`.
_GPT_DAYBREAK_ALIASES = frozenset(
    ("gpt-daybreak-blue-latest", "gpt-daybreak-red-latest")
)
# OpenRouter aliases that resolved to a model with a write price on 2026-12-28.
_GPT_WRITE_ALIASES = frozenset(
    (
        "~openai/gpt-latest",
        "~openai/gpt-astra-latest",
        "~openai/gpt-sol-latest",
        "~openai/gpt-terra-latest",
        "~openai/gpt-luna-latest",
    )
)


def _writes_unasked(name: str) -> bool:
    """Whether this OpenAI model is GPT-5.6 or later, which writes by itself."""
    if name in _GPT_DAYBREAK_ALIASES:
        return True
    version = _GPT_VERSION.match(name)
    return version is not None and (int(version[1]), int(version[2] or 0)) >= (5, 6)


def _dearer_write_family(model: dict[str, Any]) -> str | None:
    """Whose write surcharge applies to this model, also behind a router."""
    author = str(model.get("provider"))
    name = str(model.get("model")).lower()
    if author == "openrouter":
        if lists_write_storage_only(name):
            return "gemini"
        if name.partition(":")[0] in _GPT_WRITE_ALIASES:
            return "openai"
        author, _, name = name.lstrip("~").partition("/")
        # A routing suffix such as `:floor` keeps an alias an alias.
        if (alias := name.partition(":")[0]) in _GPT_DAYBREAK_ALIASES:
            name = alias
    elif author == "bedrock" and "anthropic" in re.split(r"[./:]", name):
        author = "anthropic"
    elif author == "bedrock" and "openai." in name:
        # Splitting on "." would break a version such as 5.6.
        author = "openai"
        name = name.rpartition("openai.")[2]
    # `openai` is in DEARER_WRITE_AUTHORS, but only its newer models count here.
    if author == "openai":
        return author if _writes_unasked(name) else None
    return author if author in DEARER_WRITE_AUTHORS else None


def _marks_cache_write(value: Any) -> bool:
    """Whether a `cache_control` anywhere inside `value` asks for a write."""
    if isinstance(value, list):
        return any(map(_marks_cache_write, value))
    if not isinstance(value, dict):
        return False
    return any(
        (
            key == "cache_control"
            and isinstance(item, dict)
            and (item.get("type") == "ephemeral" or item.get("ttl") is not None)
        )
        or _marks_cache_write(item)
        for key, item in value.items()
    )


def _asks_qwen_cache_write(model: dict[str, Any], cache_options: Any) -> bool:
    """Whether `prompt_cache_options` places a breakpoint, which bills a write.

    Without a `mode`, the Responses API takes `implicit`; Chat places none.
    """
    if not isinstance(cache_options, dict):
        return False
    mode = cache_options.get("mode")
    return mode == "implicit" or (
        mode is None and model.get("adapter") == "openai_responses"
    )


def _keeps_qwen_session_cache(model: dict[str, Any]) -> bool:
    headers = model.get("headers")
    return (
        model.get("adapter") == "openai_responses"
        and isinstance(headers, dict)
        and any(
            str(name).lower() == "x-dashscope-session-cache"
            and str(value).lower() == "enable"
            for name, value in headers.items()
        )
    )


def _marks_breakpoint(system_prompt: Any) -> bool:
    return isinstance(system_prompt, list) and any(
        isinstance(part, dict) and part.get("prompt_cache_breakpoint")
        for part in system_prompt
    )


# OpenAI models whose AWS model card lists explicit caching on Chat Completions,
# the only route used on `bedrock` (read 2026-12-28).
_BEDROCK_CHAT_SWITCH = frozenset(
    {
        "gpt-6-astra",
        "gpt-6-cyber",
        "gpt-6-luna",
        "gpt-6-sol",
        "gpt-6.1-sol",
        "gpt-6.2-astra",
        "gpt-6.2-cyber",
        "gpt-6.2-sol",
        "gpt-6.3-astra",
        "gpt-daybreak-blue-6-luna",
        "gpt-daybreak-blue-6-sol",
    }
)


def _lacks_bedrock_switch(model: dict[str, Any]) -> bool:
    """Whether this GPT writes on Bedrock with no documented way to stop it."""
    name = str(model.get("model")).lower().rpartition("openai.")[2]
    return (
        model.get("provider") == "bedrock"
        and _dearer_write_family(model) == "openai"
        and name not in _BEDROCK_CHAT_SWITCH
    )


def cannot_turn_writes_off(model: dict[str, Any]) -> bool:
    """Whether no request setting stops the writes this Bedrock model makes."""
    return is_bedrock_ergo(model) or _lacks_bedrock_switch(model)


def _unasked_write(model: dict[str, Any], sent: dict[str, Any]) -> str | None:
    """The write an OpenAI model makes unless the request turns writes off."""
    write = "a cache write the model makes"
    if _lacks_bedrock_switch(model):
        return f"{write} without being asked"
    cache_options = sent.get("prompt_cache_options")
    if isinstance(cache_options, dict) and cache_options.get("mode") == "explicit":
        return None
    # The direct Responses adapter refuses `prompt_cache_options`.
    if model.get("provider") == "openai" and model.get("adapter") == "openai_responses":
        return f"{write} without being asked"
    return f'{write} unless request.provider_options.prompt_cache_options.mode is "explicit"'


def _cache_write_settings(
    model: dict[str, Any], options: dict[str, Any], family: str
) -> list[str]:
    """What makes a request write to the cache, whatever the price states."""
    sent = sent_provider_options(model, options)
    system_prompt = options.get("system_prompt")
    qwen = family == "qwen"
    routed = model.get("provider") == "openrouter"
    # OpenRouter turns a mark into an OpenAI breakpoint and a breakpoint into a
    # mark; direct OpenAI reads no mark.
    reads_marks = routed or family != "openai"
    reads_breakpoints = routed or family in ("openai", "qwen")
    settings = [
        f"request.provider_options.{key}"
        for key, value in sent.items()
        # Alibaba ignores a mark on a tool definition.
        if (
            reads_marks
            and not (qwen and key == "tools")
            and _marks_cache_write({key: value})
        )
        or (
            qwen
            and key == "prompt_cache_options"
            and _asks_qwen_cache_write(model, value)
        )
    ]
    if (reads_marks and _marks_cache_write(system_prompt)) or (
        reads_breakpoints and _marks_breakpoint(system_prompt)
    ):
        settings.append("request.system_prompt")
    if qwen and _keeps_qwen_session_cache(model):
        settings.append("the x-dashscope-session-cache header")
    writes = [f"the cache write in {setting}" for setting in settings]
    if family == "openai" and (unasked := _unasked_write(model, sent)):
        writes.append(unasked)
    return writes


def unpriced_cache_write_settings(
    model: dict[str, Any], options: dict[str, Any], today: date | None = None
) -> list[str]:
    """What makes a request write to the cache at a rate the price does not state.

    Only for a bundled or overlay price: an owner's own price is trusted.
    """
    source = (model.get("pricing_metadata") or {}).get("source")
    if source not in ("official snapshot", OVERLAY_SOURCE) or sets_write_rate(model):
        return []
    if bills_gemini_writes(model, today) or is_bedrock_ergo(model):
        return ["a cache write the model makes without being asked"]
    family = _dearer_write_family(model)
    if family is None:
        return []
    return _cache_write_settings(model, options, family)


# Fields that pick a service tier, and the values that keep the standard price.
_TIER_KEYS = ("service_tier", "serviceTier", "speed")
_STANDARD_TIERS = (None, "auto", "default", "standard", "standard_only", "unspecified")


# The last part of an OpenRouter endpoint slug that names a tier, such as
# `vendor/us/fast`. All but `flex` and `ultrafast` bill as priority.
_PRIORITY_ENDINGS = ("priority", "fast", "turbo", "highspeed", "prime")
_TIER_ENDINGS = (*_PRIORITY_ENDINGS, "flex", "ultrafast")


def _routed_endpoints(
    model: dict[str, Any], sent: dict[str, Any]
) -> dict[str, list[str]]:
    """The endpoint names OpenRouter is asked to use, by `provider` field."""
    routing = sent.get("provider")
    if not (on_openrouter(model) and isinstance(routing, dict)):
        return {}
    routed = {}
    for key in ("order", "only"):
        value = routing.get(key)
        names = value if isinstance(value, list) else [value]
        routed[key] = [name for name in names if isinstance(name, str)]
    return routed


def _slug_tier(name: str) -> str | None:
    """The tier an endpoint slug ends in; a bare name is not a slug."""
    _, slash, ending = name.rpartition("/")
    ending = ending.lower()
    return ending if slash and ending in _TIER_ENDINGS else None


def _tier_slug_fields(routed: dict[str, list[str]]) -> list[str]:
    return [key for key, names in routed.items() if any(map(_slug_tier, names))]


def _covers_endpoints(
    priced: Any, routed: dict[str, list[str]], routing: dict[str, Any]
) -> bool:
    """Whether a price for one tier holds for every endpoint the request may use."""
    for names in routed.values():
        for tier in map(_slug_tier, names):
            if tier in _PRIORITY_ENDINGS:
                if priced not in _PRIORITY_ENDINGS:
                    return False
            elif tier is None or tier != priced:
                return False
    # Without `only`, a failed flex endpoint falls back to a dearer one.
    return (
        priced != "flex"
        or bool(routed["only"])
        or routing.get("allow_fallbacks") is False
    )


def _keeps_standard_price(model: dict[str, Any], key: str, value: Any) -> bool:
    """Whether a tier field's value leaves the request at the standard price."""
    # Of OpenRouter's `service_tier` values, only `default` is documented to
    # keep priority endpoints out.
    if key == "service_tier" and on_openrouter(model):
        return value in (None, "default")
    return value in _STANDARD_TIERS


def _adds_default_tier(model: dict[str, Any], options: dict[str, Any]) -> bool:
    """Whether to keep priority endpoints out of a request that asks for no tier."""
    if not on_openrouter(model) or has_openrouter_suffix(model, "nitro"):
        return False
    sent = sent_provider_options(model, options)
    return (
        sent.get("service_tier") is None
        and all(sent.get(key) in _STANDARD_TIERS for key in ("serviceTier", "speed"))
        and not _tier_slug_fields(_routed_endpoints(model, sent))
    )


def unpriced_tier_settings(model: dict[str, Any], options: dict[str, Any]) -> list[str]:
    """The settings that ask for a tier the model's price was not read for."""
    sent = sent_provider_options(model, options)
    # An owner names the tier their own price was read for.
    priced = (model.get("pricing_metadata") or {}).get("service_tier")
    # OpenRouter can serve a :nitro model from a priority endpoint.
    nitro = has_openrouter_suffix(model, "nitro")
    routed = _routed_endpoints(model, sent)
    slug_fields = _tier_slug_fields(routed)
    # A tuple compares by equality, so a list or object is unpriced, not hashed.
    if priced in _STANDARD_TIERS:
        settings = [
            f"request.provider_options.{key}"
            for key in _TIER_KEYS
            if not _keeps_standard_price(model, key, sent.get(key))
        ]
        settings += [f"request.provider_options.provider.{key}" for key in slug_fields]
        return settings + (["the :nitro model suffix"] if nitro else [])
    # A price for one tier holds only for a request that asks for exactly it.
    asked = [sent[key] for key in _TIER_KEYS if sent.get(key) is not None]
    asked += ["priority"] if nitro else []
    exact = all(tier == priced for tier in asked)
    if slug_fields:
        exact = exact and _covers_endpoints(priced, routed, sent["provider"])
    else:
        exact = exact and bool(asked)
    return [] if exact else ["pricing_metadata.service_tier"]


_OUTPUT_LIMIT_KEYS = frozenset(
    {"max_tokens", "max_completion_tokens", "max_output_tokens"}
)


def _reject_output_limit_override(provider_options: dict[str, Any]) -> None:
    """Refuse a limit the cost estimate would not see."""
    if _OUTPUT_LIMIT_KEYS & provider_options.keys():
        raise ValueError(
            "provider_options cannot override token limits (max_tokens, "
            "max_completion_tokens, max_output_tokens); "
            "set request.max_output_tokens"
        )


def _merged_section(model: dict[str, Any]) -> str:
    """The ``provider_options`` section the model's adapter puts in the body."""
    if model.get("adapter") == "openai_responses":
        return "openai"
    return str(model.get("provider", "openai_compatible"))


# Body fields that would replace the planned model or prompt, per request shape.
_IDENTITY_KEYS = frozenset(
    {"model", "messages", "prompt", "fallbacks", "stream", "stream_options"}
)
_ROUTE_PROMPT_KEYS = {
    "openai_responses": frozenset({"input", "instructions"}),
    "anthropic": frozenset({"system"}),
    "gemini": frozenset({"contents", "systemInstruction", "system_instruction"}),
}
# OpenRouter's fallback models, and presets that can set a model or system prompt.
_OPENROUTER_KEYS = frozenset({"models", "preset"})


def _reject_prompt_override(
    model: dict[str, Any], provider_options: dict[str, Any]
) -> None:
    """Refuse a model or prompt other than the one planned and priced."""
    # An OpenRouter preset is stored there, so no plan or fingerprint sees it.
    if has_openrouter_preset(model):
        raise ValueError(
            f"model ID {model.get('model')!r} names an OpenRouter preset, which can "
            "set another model or a system prompt; use the ID without @preset/ "
            "and put the settings in the config"
        )
    shape = (
        "openai_responses"
        if model.get("adapter") == "openai_responses"
        else _merged_section(model)
    )
    forbidden = _IDENTITY_KEYS | _ROUTE_PROMPT_KEYS.get(shape, frozenset())
    if on_openrouter(model):
        forbidden |= _OPENROUTER_KEYS
    rejected = sorted(forbidden & provider_options.keys())
    if rejected:
        raise ValueError(
            "provider_options cannot override the model, the prompt or streaming ("
            + ", ".join(rejected)
            + "); use models, the configured prompt and request.system_prompt"
        )


def _reject_completion_count(
    model: dict[str, Any], provider_options: dict[str, Any]
) -> None:
    """Refuse extra completions: only one is priced and checked."""
    # meta and moonshot refuse n themselves, with their own messages.
    own_n_check = model.get("provider") in {"meta", "moonshot"}
    for key in ("best_of",) if own_n_check else ("n", "best_of"):
        if not _is_number(provider_options.get(key, 1), 1):
            raise ValueError(
                f"provider_options {key} must be 1; llm-preflight prices and "
                "checks one completion per request"
            )


# Google's JSON mapping reads the proto field names too.
_GEMINI_SNAKE_CASE_FIELDS = {
    "candidate_count": "use candidateCount",
    "max_output_tokens": "set request.max_output_tokens",
}


def _validate_gemini_generation_config(options: dict[str, Any]) -> None:
    """Refuse generation settings the cost estimate would not see."""
    limit = reply_limit(options)
    provider_options = _provider_options(options, "gemini")
    if "generation_config" in provider_options:
        raise ValueError(
            "provider_options generation_config is not accepted; use generationConfig"
        )
    config = provider_options.get("generationConfig", {})
    # The body merge also takes a list of pairs, which no key check reads.
    if not isinstance(config, dict):
        raise ValueError("provider_options generationConfig must be an object")  # noqa: TRY004 - callers catch ValueError
    for field, advice in _GEMINI_SNAKE_CASE_FIELDS.items():
        if field in config:
            raise ValueError(
                f"provider_options generationConfig.{field} is not accepted; {advice}"
            )
    if config.get("maxOutputTokens", limit) != limit:
        raise ValueError(
            "set request.max_output_tokens instead of overriding "
            "generationConfig.maxOutputTokens; it must match the planned budget"
        )
    if not _is_number(config.get("candidateCount", 1), 1):
        raise ValueError(
            "provider_options generationConfig.candidateCount must be 1; "
            "llm-preflight prices and checks one completion per request"
        )


_ABSENT = object()


def _read(body: Any, path: str) -> Any:
    """The value at a dotted path; `_ABSENT` when its first name is not set."""
    for depth, part in enumerate(path.split(".")):
        if not isinstance(body, dict) or part not in body:
            # A setting given without this part is a value no rule accepts.
            return None if depth else _ABSENT
        body = body[part]
    return body


def _listed(value: Any, accepted: Sequence[Any]) -> bool:
    return not isinstance(value, bool) and value in accepted


def _refused_argument(
    entry: dict[str, Any], sent: dict[str, Any], body: dict[str, Any], limit: Any
) -> str | None:
    """What to change so that the request keeps one rule of the model's row."""
    accepts, other = entry["accepts"], entry.get("refused_with")
    limits = entry.get("limits")
    for path, value in sent.items():
        if accepts is not True and not _listed(value, accepts[path]):
            taken = " or ".join(map(str, accepts[path])) or "no value"
            return f"{path}: it takes {taken}"
        if (
            other
            and _listed(value, other["accepted"])
            and _listed(_read(body, other["argument"]), other["values"])
        ):
            return f"{path} or {other['argument']}: it does not take both"
        if limits and _listed(value, limits["accepted"]):
            number = _read(body, limits["argument"])
            # No beta header is sent, so no budget may reach the reply limit.
            top = limit if is_output_limit(limit) else math.inf
            if type(number) is not int or not limits["minimum"] <= number < top:
                return (
                    f"{limits['argument']}: it takes {limits['minimum']} or more, "
                    "below max_output_tokens"
                )
    return None


def _validate_claude_options(model: dict[str, Any], options: dict[str, Any]) -> None:
    """Refuse the settings the API rejects for this Claude model or API version."""
    body = dict(_provider_options(options, "anthropic"))
    if "temperature" in options and supports_temperature(model):
        body.setdefault("temperature", options["temperature"])
    row = claude_behaviour(model.get("model", "")) or {}
    if _without_sampling(model):
        accepts: dict[str, Any] = {"temperature": [], "top_p": [], "top_k": []}
        row = {**row, "sampling_parameters": {"accepts": accepts}}
    for (_, _, name), rule in BUNDLED_CALL_RULES.items():
        paths, entry = rule["arguments"], row.get(name)
        sent = {p: v for p in paths if (v := _read(body, p)) is not _ABSENT}
        refused = None
        if entry and rule["match"] == "argument_values":
            refused = _refused_argument(entry, sent, body, reply_limit(options))
        elif (
            entry
            and rule["match"] == "arguments_together"
            and not entry["accepts"]
            and len(sent) == len(paths)
        ):
            refused = f"{' or '.join(paths)}: it does not take both"
        if refused:
            raise ValueError(f"{model.get('model')} needs a change to {refused}")


def _validate_gemini_4_options(model_id: str, options: dict[str, Any]) -> None:
    """Refuse the limits and settings Gemini 4 does not take."""
    limit = reply_limit(options)
    if not is_output_limit(limit):
        raise ValueError(
            "Gemini 4 needs request.max_output_tokens to be a positive whole number"
        )
    if limit > 65_536:
        raise ValueError("Gemini 4 synchronous output is limited to 65536 tokens")
    provider_options = _provider_options(options, "gemini")
    if "cachedContent" in provider_options:
        raise ValueError("Gemini 4 supports implicit caching only")
    thinking = provider_options.get("generationConfig", {}).get("thinkingConfig", {})
    if not isinstance(thinking, dict):
        raise ValueError("Gemini 4 thinkingConfig must be an object")  # noqa: TRY004 - callers catch ValueError
    levels = GEMINI_4_THINKING_LEVELS[model_id]
    if thinking.get("thinkingLevel", "MEDIUM") not in levels:
        raise ValueError(f"Gemini 4 thinkingLevel must be {', '.join(levels)}")


def _check_meta(
    _model: dict[str, Any],
    _options: dict[str, Any],
    provider_options: dict[str, Any],
) -> None:
    _validate_meta_options(provider_options)


def _check_mistral(
    model: dict[str, Any],
    options: dict[str, Any],
    provider_options: dict[str, Any],
) -> None:
    if model.get("model", "") in MISTRAL_GREEDY_TOP_P_MODELS:
        _reject_mistral_greedy_without_top_p_one(options, provider_options)


def _check_moonshot(
    model: dict[str, Any],
    _options: dict[str, Any],
    provider_options: dict[str, Any],
) -> None:
    model_id = model.get("model", "")
    cache_options = provider_options.get("prompt_cache_options", {})
    if (
        not isinstance(cache_options, dict)
        or cache_options.get("mode", "implicit") != "implicit"
        or cache_options.get("ttl", "5m") != "5m"
    ):
        raise ValueError("Kimi snapshot supports implicit 5m cache-write pricing only")
    efforts = (
        ("low", "medium", "high", "xhigh", "max")
        if model_id in _LISTS["moonshot_five_efforts"]
        else ("low", "high", "max")
    )
    if (
        "thinking" in provider_options
        or provider_options.get("reasoning_effort", "max") not in efforts
    ):
        raise ValueError(
            f"{model_id} requires reasoning_effort {', '.join(efforts[:-1])}, "
            f"or {efforts[-1]}; remove thinking"
        )
    if {
        "temperature",
        "top_p",
        "n",
        "presence_penalty",
        "frequency_penalty",
    } & provider_options.keys():
        raise ValueError(
            "Kimi K3.1 sampling parameters are fixed; omit provider sampling options"
        )


def _check_minimax(
    model: dict[str, Any],
    _options: dict[str, Any],
    provider_options: dict[str, Any],
) -> None:
    if provider_options.get("reasoning_split", True) is not True:
        raise ValueError("MiniMax text preflight requires reasoning_split=true")
    thinking = provider_options.get("thinking", {"type": "adaptive"})
    allowed = (
        ("adaptive",)
        if model["model"] in _LISTS["minimax_adaptive_only"]
        else ("adaptive", "disabled")
    )
    if not isinstance(thinking, dict) or thinking.get("type") not in allowed:
        raise ValueError("MiniMax reasoning requires a supported thinking type")
    if provider_options.get("reasoning_effort", "max") not in (
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    ):
        raise ValueError("MiniMax reasoning effort is unsupported")


def _check_zai(
    model: dict[str, Any],
    _options: dict[str, Any],
    provider_options: dict[str, Any],
) -> None:
    if model.get("model") in _LISTS["zai_reasoning_required"]:
        thinking = provider_options.get("thinking", {"type": "enabled"})
        if not isinstance(thinking, dict) or thinking.get("type") != "enabled":
            raise ValueError("GLM-5.3 models require enabled reasoning")
    # The Responses adapter builds its own body, without this model's rule.
    if (
        model.get("adapter") != "openai_responses"
        and model.get("model", "") == "glm-5.3"
        and provider_options.get("reasoning_effort", "max")
        not in ("low", "high", "max")
    ):
        raise ValueError("GLM-5.3 reasoning effort must be low, high, or max")


def _check_qwen(
    model: dict[str, Any],
    _options: dict[str, Any],
    provider_options: dict[str, Any],
) -> None:
    if model.get("model") not in _LISTS["qwen_combined_output"]:
        return
    parameter = model.get("max_tokens_parameter", _QWEN_COMBINED_PARAMETER)
    thinking_disabled = provider_options.get(
        "enable_thinking"
    ) is False and provider_options.get("reasoning_effort") in (None, "none")
    if parameter != _QWEN_COMBINED_PARAMETER and not (
        parameter == "max_tokens" and thinking_disabled
    ):
        raise ValueError(
            "native Qwen reasoning requires max_tokens_parameter=max_completion_tokens; "
            "max_tokens is safe only with explicitly disabled thinking"
        )


_PROVIDER_RULES = {
    "meta": _check_meta,
    "mistral": _check_mistral,
    "moonshot": _check_moonshot,
    "minimax": _check_minimax,
    "zai": _check_zai,
    "qwen": _check_qwen,
}


def _reject_unsupported_responses_options(options: dict[str, Any]) -> None:
    supported = {
        "reasoning",
        "text",
        "service_tier",
        "prompt_cache_retention",
        "prompt_cache_key",
    }
    unsupported = _provider_options(options, "openai").keys() - supported
    if unsupported:
        raise ValueError(
            "Responses provider_options are unsupported: "
            + ", ".join(sorted(unsupported))
            + "; use the configured prompt and request.max_output_tokens"
        )


def _reject_unpriced_claude_settings(model_id: str, options: dict[str, Any]) -> None:
    provider_options = _provider_options(options, "anthropic")
    if provider_options.get("speed", "standard") != "standard":
        raise ValueError(
            "Anthropic preflight prices standard-speed requests only; "
            "fast mode is not priced"
        )
    if (
        model_id in _LISTS["anthropic_no_inference_geo"]
        and "inference_geo" in provider_options
    ):
        raise ValueError(f"{model_id} does not support inference_geo")


def _validate_native_text(
    model: dict[str, Any],
    options: dict[str, Any],
    provider_options: dict[str, Any],
) -> None:
    """The checks every reviewed native Chat Completions route shares."""
    provider = str(model.get("provider"))
    expected_parameter = PROVIDER_DEFAULTS[provider].get(
        "max_tokens_parameter", "max_tokens"
    )
    allowed_parameters = (
        {"max_completion_tokens", "max_tokens"}
        if provider in {"foundry", "bedrock"}
        else {expected_parameter}
    )
    if model.get("max_tokens_parameter", expected_parameter) not in allowed_parameters:
        raise ValueError(
            f"native {provider} requires max_tokens_parameter="
            + " or ".join(sorted(allowed_parameters))
        )
    if options.get("input_images"):
        raise ValueError(f"the native {provider} adapter currently supports text only")
    if provider_options.get("service_tier", "standard") not in ("standard", "auto"):
        raise ValueError("native provider service_tier requires standard pricing")
    hosted = {"tools", "functions", "documents", "connectors", "web_search"}
    hosted |= {"web_search_options", *_HOSTED_KEYS}
    if hosted & provider_options.keys():
        raise ValueError(
            "native text preflight does not execute tools or hosted retrieval"
        )


def _reject_unsupported_images(model: dict[str, Any], options: dict[str, Any]) -> None:
    """Refuse images for the two adapters whose request builders take text only."""
    if not options.get("input_images"):
        return
    if model.get("adapter") == "openai_responses":
        raise ValueError("the OpenAI Responses adapter does not support input_images")
    if model.get("provider") == "anthropic":
        raise ValueError("the Anthropic adapter does not support input_images")


def validate_native_request_options(
    model: dict[str, Any], options: dict[str, Any]
) -> None:
    """Keep native request identity and limits aligned with the shared plan."""
    provider = str(model.get("provider") or "")
    model_id = model.get("model", "")
    # The Responses adapter builds its own body, without these models' rules.
    own_route = model.get("adapter") != "openai_responses"
    # First, so that images get this message whatever else is wrong.
    if (
        own_route
        and provider == "zai"
        and model_id == "glm-5.3"
        and options.get("input_images")
    ):
        raise ValueError("GLM-5.3 is text-only; remove input_images")
    strict_openai = provider == "openai" and model_id.startswith(_GPT_6_PREFIXES)
    if provider == "openai" and model.get("adapter") == "openai_responses":
        _reject_unsupported_responses_options(options)
    sent_options = _provider_options(options, _merged_section(model))
    _reject_output_limit_override(sent_options)
    _reject_completion_count(model, sent_options)
    if _merged_section(model) == "gemini":
        _validate_gemini_generation_config(options)
    if provider == "anthropic":
        _reject_unpriced_claude_settings(model_id, options)
    # Exact IDs: only these GPT-5.6 models are held to the bundled standard rates.
    if provider == "openai" and model_id in _LISTS["openai_gpt56_standard_priced"]:
        _validate_openai_standard_pricing(
            _provider_options(options, provider), "GPT-5.6"
        )
    elif (
        provider == "openai"
        and not strict_openai
        and has_public_price((provider, model_id))
    ):
        _validate_openai_service_tier(_provider_options(options, provider), model_id)
    _reject_prompt_override(model, sent_options)
    if provider == "anthropic":
        _validate_claude_options(model, options)
    provider_options = _provider_options(options, provider)
    if strict_openai:
        _validate_openai_standard_pricing(provider_options, "GPT-6")
    if provider == "foundry":
        validate_foundry_route(model)
    if provider == "bedrock":
        validate_bedrock_route(model)
    if fault := adapter_fault(model):
        raise ValueError(fault)
    if provider in _NATIVE_TEXT_PROVIDERS:
        _validate_native_text(model, options, provider_options)
    if own_route and provider == "gemini" and model_id in GEMINI_4_MODELS:
        _validate_gemini_4_options(model_id, options)
    if rules := _PROVIDER_RULES.get(provider):
        rules(model, options, provider_options)
    # Last, so that a fault in the route or the settings keeps its own message.
    _reject_unsupported_images(model, options)


def reported_model(value: Any) -> str | None:
    """The model string a response names, or None when it names none usable.

    A non-string, empty, oversized or non-printable value is not evidence of
    which model answered, so it is dropped rather than repaired.
    """
    if (
        isinstance(value, str)
        and 0 < len(value) <= MAX_OBSERVED_MODEL_CHARS
        and value.isprintable()
    ):
        return value
    return None


def observed_model(values: Iterable[Any]) -> str | list[str] | None:
    """One reported model, the sorted distinct set when they disagree, or None.

    Values may themselves be lists, as a sample's `observed_model` is when its
    events disagreed. Absent or unusable values are skipped, never inferred.
    """
    distinct: set[str] = set()
    for value in values:
        for item in value if isinstance(value, list) else [value]:
            model = reported_model(item)
            if model is not None:
                distinct.add(model)
    if not distinct:
        return None
    return distinct.pop() if len(distinct) == 1 else sorted(distinct)


def retry_config(options: dict[str, Any]) -> dict[str, Any]:
    configured = options.get("retry", {})
    if not isinstance(configured, dict):
        configured = {}
    return {
        "max_attempts": max(1, int(configured.get("max_attempts", 2))),
        "initial_delay_seconds": max(
            0.0, float(configured.get("initial_delay_seconds", 0.25))
        ),
        "max_delay_seconds": max(0.0, float(configured.get("max_delay_seconds", 4))),
        "backoff_multiplier": max(1.0, float(configured.get("backoff_multiplier", 2))),
        "jitter_seconds": max(0.0, float(configured.get("jitter_seconds", 0.1))),
        "retry_on": set(
            configured.get(
                "retry_on",
                ["rate_limit", "timeout", "transient_provider", "network"],
            )
        ),
    }


def _classify_failure(error: str, status_code: int | None = None) -> str:
    folded = error.casefold()
    if status_code == 404:
        return "not_found"
    if "environment variable" in folded or status_code in {401, 403}:
        return "credentials"
    if "unsupported" in folded and "parameter" in folded:
        return "unsupported_parameter"
    if status_code == 429 or "rate limit" in folded or "rate limited" in folded:
        return "rate_limit"
    if status_code == 408 or "timed out" in folded or "timeout" in folded:
        return "timeout"
    if status_code is not None and 500 <= status_code <= 599:
        return "transient_provider"
    return "provider_error"


def _classify_exception(exc: Exception) -> str:
    """Classify local transport errors without relying on OS message text."""
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, OSError):
        return "network"
    return _classify_failure(str(exc))


def _retry_delay(config: dict[str, Any], retry_index: int) -> float:
    longest = min(config["max_delay_seconds"], LONGEST_WAIT_SECONDS)
    delay: float = config["initial_delay_seconds"]
    if delay:  # zero stays zero, also times infinity
        try:
            delay *= config["backoff_multiplier"] ** max(0, retry_index - 1)
        except OverflowError:
            delay = longest
    delay = min(delay, longest)
    jitter = min(config["jitter_seconds"], longest - delay)
    # Retry jitter is not a secret or a token. Bandit B311 flags random.uniform
    # as a cryptographic generator; without the suppression, `make audit` fails.
    return delay + random.uniform(0, jitter) if jitter else delay  # nosec B311


_PRINTABLE_REASON = re.compile(r"[A-Za-z0-9_]{1,40}")


# How much of a provider's error reply a saved error keeps.
_ERROR_BODY_BYTES = 2000
# Shorter strings are not masked: they would mangle ordinary text.
_MIN_SECRET_CHARS = 8
# What reading a reply of an unexpected shape or depth raises.
_MALFORMED_REPLY = (AttributeError, KeyError, IndexError, RecursionError)
# Characters with a one-letter backslash escape that is not the character.
_LETTER_ESCAPES = {"\b": "b", "\f": "f", "\n": "n", "\r": "r", "\t": "t"}
# An escape, or the bytes of one non-ASCII character, that a cut left unfinished.
_UNFINISHED_ESCAPE = re.compile(
    r"(?:"
    r"(?:(?:%|\\+x)[c-f][0-9a-f](?:(?:%|\\+x)[89ab][0-9a-f]){0,2})?"
    r"(?:\\+(?:u[0-9a-f]{0,3}|x[0-9a-f]?)?|%[0-9a-f]?)?"
    r"|\\+ud[89ab][0-9a-f]{2}"
    r")\Z",
    re.IGNORECASE,
)


def _request_secrets(model: dict[str, Any], api_key: str | None) -> list[str]:
    """What a saved error must not repeat: the key, header values and URL tokens.

    Longest first, so a whole value is masked before any part of it.
    """
    values = [api_key or ""]
    headers = model.get("headers")
    # Any other shape fails the request, and that error must still be saved.
    for header in headers.values() if isinstance(headers, dict) else ():
        # A server may echo only the token of a "Scheme token" value.
        values += [str(header), *str(header).split()]
    base_url = model["base_url"]
    if mask_base_url(base_url) != base_url:
        parts = urllib.parse.urlsplit(base_url)
        values += parts.path.split("/")
        # A query part without `=` is masked whole.
        for part in parts.query.split("&"):
            name, equals, value = part.partition("=")
            raw = value if equals else name
            values += [raw, urllib.parse.unquote_plus(raw)]
    secrets = {
        form
        for value in values
        for form in (value, value.strip(), urllib.parse.unquote(value))
        if len(form) >= _MIN_SECRET_CHARS
    }
    return sorted(secrets, key=len, reverse=True)


def _spellings(token: str) -> str:
    """A pattern for one character, as it is or as a server may escape it.

    A run of backslashes is one token: matched one by one, escaped runs would
    backtrack without bound.
    """
    char, count = token[0], len(token)
    utf8 = char.encode("utf-8", "surrogatepass")
    utf16 = char.encode("utf-16-be", "surrogatepass")
    # One to four backslashes: an escape may itself be escaped again.
    slashes = r"\\{1,4}"
    forms = [
        "".join(
            f"{slashes}u(?i:{utf16[at : at + 2].hex()})"
            for at in range(0, len(utf16), 2)
        ),
        "".join(f"%(?i:{byte:02x})" for byte in utf8),
        "".join(f"{slashes}x(?i:{byte:02x})" for byte in utf8),
    ]
    if ord(char) < 256:
        # `http.client` shows a header value as Latin-1 bytes.
        forms.append(f"{slashes}x(?i:{ord(char):02x})")
    if char in _LETTER_ESCAPES:
        forms.append(slashes + _LETTER_ESCAPES[char])
    if char == " ":
        forms.append(r"\+")
    if char == "\\":
        forms = [f"(?:{form}){{{count}}}" for form in forms]
        forms.append(rf"\\{{{count},{4 * count}}}")
    else:
        forms.append(r"\\{0,4}" + re.escape(char))
    return f"(?:{'|'.join(forms)})"


def _cut_start(text: str, units: list[re.Pattern[str]]) -> int:
    """Where `text` ends in the first part of a secret, else its length."""
    for start in range(len(text)):
        end = start
        for unit in units:
            match = unit.match(text, end)
            if not match:
                break
            end = match.end()
            if end == len(text):
                return start
    return len(text)


def _without_secrets(text: str, secrets: list[str], cut: bool = False) -> str:
    """`text` with each secret masked; `cut` says the text was truncated."""
    spelled = [
        [_spellings(token) for token in re.findall(r"\\+|.", secret, re.DOTALL)]
        for secret in secrets
    ]
    for units in spelled:
        text = re.sub("".join(units), REDACTED, text)
    if not cut:
        return text
    # The cut may have left the start of a secret at the end.
    text = _UNFINISHED_ESCAPE.sub("", text.rstrip("\ufffd"))
    return text[
        : min(
            (
                _cut_start(text, [re.compile(unit) for unit in units])
                for units in spelled
            ),
            default=len(text),
        )
    ]


class _StoppedEarly(ValueError):
    """The provider reported that the reply is not a complete text response."""

    # The reply was billed, so its token counts travel with the error.
    usage: dict[str, Any]

    def __init__(self, field: str, reason: str):
        shown = reason if _PRINTABLE_REASON.fullmatch(reason) else "unrecognized"
        super().__init__(
            f"provider stopped before a complete text response ({field} {shown})"
        )


class ProviderClient(ABC):
    """Provider adapter contract.

    New providers only need to define endpoint/auth, request translation, and
    streamed event translation. The runner and metrics remain provider-neutral.
    """

    def __init__(self, model: dict[str, Any], timeout: float):
        self.model = model
        self.timeout = timeout
        # Set by a paid run: no further attempt is sent once it is set.
        self.stop: threading.Event | None = None

    def _route(self, path: str) -> str:
        """`path` under the model's `base_url`."""
        base: str = self.model["base_url"]
        return base.rstrip("/") + path

    @abstractmethod
    def endpoint(self) -> str:
        pass

    @abstractmethod
    def headers(self, api_key: str | None) -> dict[str, str]:
        pass

    @abstractmethod
    def body(self, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        pass

    @abstractmethod
    def parse_event(self, event: dict[str, Any]) -> tuple[str | None, TokenUsage]:
        """Return a text delta and any input/output token usage."""

    requires_complete_stream = False
    completion_evidence: frozenset[str] = frozenset({"terminal"})

    def terminal_event(self, event: dict[str, Any]) -> bool:
        return False

    def event_evidence(self, event: dict[str, Any]) -> set[str]:
        """The parts of `completion_evidence` this event carries."""
        return {"terminal"} if self.terminal_event(event) else set()

    # The stream field naming why a reply ended, and the values that mean it is
    # complete. None leaves the reason unchecked.
    stop_reason_field = "stop_reason"
    complete_stop_reasons: frozenset[str] | None = None
    requires_stop_reason = False

    def stop_reasons(self, event: dict[str, Any]) -> set[str]:
        """The reasons this event gives for the reply ending."""
        return set()

    def _check_stop_reasons(self, reasons: set[str]) -> None:
        if self.complete_stop_reasons is None:
            return
        rejected = sorted(reasons - self.complete_stop_reasons)
        if rejected:
            raise _StoppedEarly(self.stop_reason_field, rejected[0])
        if self.requires_stop_reason and not reasons:
            raise _StoppedEarly(self.stop_reason_field, "missing")

    def event_model(self, event: dict[str, Any]) -> Any:
        """The model an event says answered; OpenAI-compatible chunks name it."""
        return event.get("model")

    def _geo_fields(
        self, usage: dict[str, Any], request_options: dict[str, Any]
    ) -> dict[str, str]:
        return {}

    def _usage_fields(
        self, usage: dict[str, Any], request_options: dict[str, Any]
    ) -> dict[str, Any]:
        """The billed token counts of one response, as a sample records them."""
        return {
            "input_tokens": usage.get("input_tokens"),
            "cached_input_tokens": usage.get("cached_input_tokens"),
            **(
                {"cache_write_input_tokens": usage["cache_write_input_tokens"]}
                if "cache_write_input_tokens" in usage
                else {}
            ),
            **({"cache_write_1h": True} if usage.get("cache_write_1h") else {}),
            **self._geo_fields(usage, request_options),
            **(
                {"unpriced_tier": True}
                if unpriced_tier_settings(self.model, request_options)
                else {}
            ),
            **(
                {"unpriced_hosted_tool": True}
                if may_bill_hosted_fee(self.model, request_options)
                else {}
            ),
            **(
                {"unpriced_cache_lifetime": True}
                if usage.get("cache_write_input_tokens") != 0
                and longer_cache_settings(self.model, request_options)
                else {}
            ),
            **(
                {"unreported_cache_write": True}
                if usage.get("cache_write_input_tokens") is None
                and _dearer_write_family(self.model) == "qwen"
                and _cache_write_settings(self.model, request_options, "qwen")
                else {}
            ),
            **(
                {"possible_cache_write": True}
                if usage.get("cache_write_input_tokens") is None
                and _dearer_write_family(self.model) == "openai"
                and _cache_write_settings(self.model, request_options, "openai")
                else {}
            ),
            "output_tokens": usage.get("output_tokens"),
        }

    def run(self, prompt: str, request_options: dict[str, Any]) -> dict[str, Any]:
        """Send one request with its retries. Every adapter uses this loop."""
        started = time.perf_counter()
        key_env = self.model.get("api_key_env")
        api_key = credential_from_env(key_env)
        if key_env and not api_key:
            return self._failure(
                started,
                f"environment variable {key_env!r} is not set",
                failure_category="credentials",
            )

        retry = retry_config(request_options)
        retry_reasons: list[str] = []
        for attempt in itertools.count(1):
            attempt_started = time.perf_counter()
            try:
                reply = self._send(prompt, request_options, api_key)
            except _StoppedEarly as exc:
                # The sample keeps the billed usage. The category is fixed:
                # the provider's value must not pick one.
                return {
                    **self._failure(
                        started,
                        _without_secrets(
                            str(exc), _request_secrets(self.model, api_key)
                        ),
                        attempts=attempt,
                        retry_reasons=retry_reasons,
                        failure_category="provider_error",
                    ),
                    **self._usage_fields(exc.usage, request_options),
                }
            except urllib.error.HTTPError as exc:
                status: int | None = exc.code
                try:
                    body = exc.read(_ERROR_BODY_BYTES)
                except (OSError, http.client.HTTPException) as cut:
                    body = b""  # the status alone still classifies the failure
                    if type(cut) is DeadlineExceeded:  # unless time ran out
                        body, status = str(cut).encode(), None
                detail = body.decode("utf-8", errors="replace")
                category = _classify_failure(f"HTTP {exc.code}: {detail}", status)
                detail = _without_secrets(
                    detail,
                    _request_secrets(self.model, api_key),
                    cut=len(body) == _ERROR_BODY_BYTES,
                )
                error = f"HTTP {exc.code}: {detail}"
            except (OSError, ValueError, TypeError, http.client.HTTPException) as exc:
                category = _classify_exception(exc)
                error = _without_secrets(
                    str(exc), _request_secrets(self.model, api_key)
                )
            else:
                return {
                    **self._reply_result(reply, attempt_started, request_options),
                    "attempts": attempt,
                    "retry_count": attempt - 1,
                    "retry_reasons": retry_reasons,
                }

            if category not in retry["retry_on"] or attempt >= retry["max_attempts"]:
                break
            delay = _retry_delay(retry, attempt)
            if self.stop is not None:
                if self.stop.wait(delay):
                    break
            elif delay:
                time.sleep(delay)
            retry_reasons.append(category)

        return self._failure(
            started,
            error,
            attempts=attempt,
            retry_reasons=retry_reasons,
            failure_category=category,
        )

    def _send(
        self, prompt: str, request_options: dict[str, Any], api_key: str | None
    ) -> dict[str, Any]:
        """One attempt: the reply as `_reply_result` takes it."""
        endpoint = self.endpoint()
        require_http_url(endpoint)
        body = self.body(prompt, request_options)
        if _adds_default_tier(self.model, request_options):
            body["service_tier"] = "default"
        request = urllib.request.Request(
            endpoint,
            data=json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json",
                **self.headers(api_key),
                **self.model.get("headers", {}),
            },
            method="POST",
        )
        with open_public_url(request, timeout=self.timeout) as response:
            try:
                return self._read_reply(response)
            except _MALFORMED_REPLY as exc:
                raise ValueError("provider sent a malformed reply") from exc

    def _read_reply(self, response: Any) -> dict[str, Any]:
        """Read a server-sent event stream to its end."""
        first_token_at: float | None = None
        content: list[str] = []
        usage: dict[str, Any] = {}
        models: list[Any] = []
        evidence: set[str] = set()
        stop_reasons: set[str] = set()
        response_bytes = 0
        while raw_line := response.readline(MAX_RESPONSE_BYTES - response_bytes + 1):
            response_bytes += len(raw_line)
            if response_bytes > MAX_RESPONSE_BYTES:
                raise ValueError("provider response exceeded the 8 MiB safety limit")
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            event = json.loads(payload)
            if not isinstance(event, dict):
                raise TypeError("provider stream event must be an object")
            text, event_usage = self.parse_event(event)
            evidence |= self.event_evidence(event)
            stop_reasons |= self.stop_reasons(event)
            models.append(self.event_model(event))
            usage.update(
                {key: value for key, value in event_usage.items() if value is not None}
            )
            if text is not None and not isinstance(text, str):
                raise ValueError("provider text delta must be a string")
            if text:
                if first_token_at is None:
                    first_token_at = time.perf_counter()
                content.append(text)
        if usage.pop("output_unknown", False):
            usage["output_tokens"] = None
        if self.requires_complete_stream and not self.completion_evidence <= evidence:
            raise ValueError("provider stream ended before a complete response")
        try:
            self._check_stop_reasons(stop_reasons)
        except _StoppedEarly as exc:
            exc.usage = usage
            raise
        return {
            "first_token_at": first_token_at,
            "content": content,
            "usage": usage,
            "models": models,
        }

    def _reply_result(
        self,
        reply: dict[str, Any],
        attempt_started: float,
        request_options: dict[str, Any],
    ) -> dict[str, Any]:
        """The sample of a complete reply, without its attempt counts."""
        finished = time.perf_counter()
        first_token_at, content = reply["first_token_at"], reply["content"]
        output_tokens = reply["usage"].get("output_tokens")
        generation_seconds = finished - first_token_at if first_token_at else None
        # Some providers buffer the whole body server-side and burst it in one
        # or a few chunks at the end. The post-TTFT window is then transport
        # time, not generation speed, and would inflate throughput by orders
        # of magnitude. Report a rate only when the stream was observably
        # incremental.
        throughput = (
            output_tokens / generation_seconds
            if valid_token_count(output_tokens)
            and generation_seconds is not None
            and generation_seconds >= MIN_GENERATION_WINDOW_SECONDS
            and len(content) >= 2
            else None
        )
        return {
            "ok": True,
            "latency_seconds": finished - attempt_started,
            "ttft_seconds": first_token_at - attempt_started
            if first_token_at
            else None,
            "output_tokens_per_second": throughput,
            **self._usage_fields(reply["usage"], request_options),
            "response_chars": sum(map(len, content)),
            "response": "".join(content),
            "observed_model": observed_model(reply["models"]),
            "error": None,
            "failure_category": None,
        }

    @staticmethod
    def _failure(
        started: float,
        error: str,
        attempts: int = 1,
        retry_reasons: list[str] | None = None,
        failure_category: str | None = None,
    ) -> dict[str, Any]:
        return {
            "ok": False,
            "latency_seconds": time.perf_counter() - started,
            "ttft_seconds": None,
            "output_tokens_per_second": None,
            "input_tokens": None,
            "cached_input_tokens": None,
            "output_tokens": None,
            "response_chars": 0,
            "response": "",
            "observed_model": None,
            "error": error,
            "attempts": attempts,
            "retry_count": max(0, attempts - 1),
            "retry_reasons": retry_reasons or [],
            "failure_category": failure_category or _classify_failure(error),
        }


def _reported_writes(details: Any) -> Any:
    """The written tokens one usage detail object states, or None."""
    if not isinstance(details, dict):
        return None
    for field in ("cache_write_tokens", "cache_creation_input_tokens"):
        if details.get(field) is not None:
            return details[field]
    return None


def _billing_detail_writes(x_details: Any) -> Any:
    """The written tokens in Alibaba's `x_details`, or None.

    An invalid count is passed on, so the cost stays unknown.
    """
    counts = [
        _reported_writes(item.get("prompt_tokens_details"))
        for item in (x_details if isinstance(x_details, list) else [])
        if isinstance(item, dict)
    ]
    counts = [count for count in counts if count is not None]
    invalid = [count for count in counts if not valid_token_count(count)]
    return invalid[0] if invalid else sum(counts) if counts else None


def _responses_writes(input_details: dict[str, Any], x_details: Any) -> dict[str, Any]:
    """The write count of a Responses reply, from one of its two places."""
    written = input_details.get("cache_write_tokens")
    if written is None:
        written = _billing_detail_writes(x_details)
    if written is None and "cache_write_tokens" not in input_details:
        return {}
    return {"cache_write_input_tokens": written}


def _xai_output_tokens(
    input_tokens: Any, output_tokens: Any, total: Any, reasoning: Any
) -> Any:
    """xAI's billed output, decided by its total; None when the counts disagree.

    xAI documents no rule for whether the output count holds the reasoning.
    """
    if total is None and reasoning in (None, 0):
        return output_tokens
    if not all(map(valid_token_count, (input_tokens, output_tokens, total))):
        return None
    if total == input_tokens + output_tokens:
        return output_tokens
    if (
        valid_token_count(reasoning)
        and total == input_tokens + output_tokens + reasoning
    ):
        return int(output_tokens + reasoning)
    return None


class OpenAICompatibleClient(ProviderClient):
    stop_reason_field = "finish_reason"
    complete_stop_reasons = frozenset({"stop"})
    requires_complete_stream = True

    def terminal_event(self, event: dict[str, Any]) -> bool:
        return bool(self.stop_reasons(event))

    def stop_reasons(self, event: dict[str, Any]) -> set[str]:
        return {
            str(choice["finish_reason"])
            for choice in event.get("choices") or []
            if isinstance(choice, dict)
            and choice.get("finish_reason") not in (None, "")
        }

    def endpoint(self) -> str:
        return self._route("/chat/completions")

    def headers(self, api_key: str | None) -> dict[str, str]:
        return {"Authorization": f"Bearer {api_key}"} if api_key else {}

    def body(self, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        validate_native_request_options(self.model, options)
        messages = []
        if options.get("system_prompt"):
            messages.append({"role": "system", "content": options["system_prompt"]})
        content: str | list[dict[str, Any]] = prompt
        image_parts = input_image_parts(options)
        if image_parts:
            content = [
                {"type": "text", "text": prompt},
                *[
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{image['mime_type']};base64,{image['data']}"
                        },
                    }
                    for image in image_parts
                ],
            ]
        messages.append({"role": "user", "content": content})
        body: dict[str, Any] = {
            "model": self.model["model"],
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if "temperature" in options and supports_temperature(self.model):
            body["temperature"] = options["temperature"]
        limit = reply_limit(options)
        parameter = self.model.get("max_tokens_parameter", "max_tokens")
        body[parameter] = limit
        body.update(
            _provider_options(options, self.model.get("provider", "openai_compatible"))
        )
        return body

    def parse_event(self, event: dict[str, Any]) -> tuple[str | None, TokenUsage]:
        usage = event.get("usage") or {}
        normalized = {
            "input_tokens": usage.get("prompt_tokens"),
            "cached_input_tokens": (usage.get("prompt_tokens_details") or {}).get(
                "cached_tokens"
            ),
            "output_tokens": usage.get("completion_tokens"),
        }
        if (
            self.model.get("provider") == "deepseek"
            and normalized["cached_input_tokens"] is None
        ):
            normalized["cached_input_tokens"] = usage.get("prompt_cache_hit_tokens")
        details = usage.get("prompt_tokens_details") or {}
        # Alibaba names the field differently; Qwen4 sends both, same value.
        written = _reported_writes(details)
        if written is not None:
            normalized["cache_write_input_tokens"] = written
        if self.model.get("provider") == "xai" and usage:
            billed = _xai_output_tokens(
                normalized["input_tokens"],
                normalized["output_tokens"],
                usage.get("total_tokens"),
                (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
            )
            # A later chunk's None is dropped when usage is merged.
            normalized["output_unknown"] = (
                billed is None and normalized["output_tokens"] is not None
            )
            normalized["output_tokens"] = billed
        choices = event.get("choices") or []
        if _chat_has_tool_call(choices):
            raise ValueError(TOOL_CALL_ERROR)
        text = (choices[0].get("delta") or {}).get("content") if choices else None
        return text, normalized


TOOL_CALL_ERROR = (
    "provider returned a tool call; preflight checks text responses "
    "and does not execute tools"
)
_CHAT_TOOL_FINISH = {"tool_calls", "function_call"}
_GEMINI_TOOL_FINISH = {
    "MALFORMED_FUNCTION_CALL",
    "UNEXPECTED_TOOL_CALL",
    "TOO_MANY_TOOL_CALLS",
}


def _chat_has_tool_call(choices: Any) -> bool:
    for choice in choices if isinstance(choices, list) else []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if isinstance(delta, dict) and (
            delta.get("tool_calls") or delta.get("function_call")
        ):
            return True
        if choice.get("finish_reason") in _CHAT_TOOL_FINISH:
            return True
    return False


def _stream_object(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TypeError("provider stream contained a malformed object")
    return value


class NativeTextClient(OpenAICompatibleClient):
    """Reviewed native Chat Completions routes with explicit completion evidence."""

    requires_complete_stream = True

    def body(self, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        body = super().body(prompt, options)
        if self.model.get("provider") == "minimax":
            body.setdefault("reasoning_split", True)
        if self.model.get("provider") in _NO_STREAM_OPTIONS:
            body.pop("stream_options", None)
        return body

    def parse_event(self, event: dict[str, Any]) -> tuple[str | None, TokenUsage]:
        if (
            not isinstance(event, dict)
            or event.get("error")
            or event.get("type") == "error"
        ):
            raise ValueError("native provider returned an error event")
        choices = event.get("choices", [])
        if not isinstance(choices, list) or any(
            not isinstance(c, dict) for c in choices
        ):
            raise ValueError("native provider returned malformed choices")
        if any(c.get("finish_reason") not in {None, "stop"} for c in choices):
            raise ValueError("native provider did not finish a complete text response")
        if any(not isinstance(c.get("delta", {}), dict) for c in choices):
            raise ValueError("native provider returned a malformed text delta")
        if event.get("usage") is not None and not isinstance(event["usage"], dict):
            raise ValueError("native provider returned malformed usage")
        text, usage = super().parse_event(event)
        if self.model.get("provider") == "mistral" and isinstance(text, list):
            final_text = []
            for chunk in text:
                if not isinstance(chunk, dict):
                    raise TypeError("Mistral content chunk must be an object")
                kind = chunk.get("type", "text")
                if kind == "thinking":
                    continue
                if kind != "text" or not isinstance(chunk.get("text"), str):
                    raise ValueError(
                        "Mistral returned an unsupported text content chunk"
                    )
                final_text.append(chunk["text"])
            text = "".join(final_text)
        if (
            self.model.get("provider") == "mistral"
            and usage.get("cached_input_tokens") is None
        ):
            raw = event.get("usage") or {}
            usage["cached_input_tokens"] = (raw.get("prompt_token_details") or {}).get(
                "cached_tokens", raw.get("num_cached_tokens")
            )
        return text, usage

    def terminal_event(self, event: dict[str, Any]) -> bool:
        return any(c.get("finish_reason") == "stop" for c in event.get("choices", []))


class FoundryClient(NativeTextClient):
    """Microsoft Foundry's keyed v1 route: the request names the deployment."""

    def body(self, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        body = super().body(prompt, options)
        body["model"] = self.model.get("deployment") or self.model["model"]
        return body

    def parse_event(self, event: dict[str, Any]) -> tuple[str | None, TokenUsage]:
        choices = event.get("choices") if isinstance(event, dict) else None
        if isinstance(choices, list) and any(
            isinstance(c, dict) and c.get("finish_reason") == "content_filter"
            for c in choices
        ):
            raise ValueError(
                "Foundry content filter stopped the response (finish_reason "
                "content_filter)"
            )
        return super().parse_event(event)


class CohereClient(NativeTextClient):
    """Cohere v2 Chat SSE, normalized using billed rather than injected tokens."""

    def endpoint(self) -> str:
        return self._route("/chat")

    def parse_event(self, event: dict[str, Any]) -> tuple[str | None, TokenUsage]:
        if (
            not isinstance(event, dict)
            or event.get("error")
            or event.get("type") == "error"
        ):
            raise ValueError("Cohere returned an error event")
        delta = event.get("delta") or {}
        if not isinstance(delta, dict):
            raise TypeError("Cohere returned a malformed delta")
        if event.get("type") == "content-delta":
            message = _stream_object(delta.get("message"))
            content = _stream_object(message.get("content"))
            return content.get("text"), {}
        if event.get("type") == "message-end":
            if delta.get("finish_reason") != "COMPLETE":
                raise ValueError("Cohere did not finish a complete text response")
            raw = _stream_object(delta.get("usage"))
            billed = _stream_object(raw.get("billed_units"))
            return None, {
                "input_tokens": billed.get("input_tokens"),
                "output_tokens": billed.get("output_tokens"),
            }
        return None, {}

    def terminal_event(self, event: dict[str, Any]) -> bool:
        return event.get("type") == "message-end"


_RESPONSES_TOOL_ITEMS = {
    "function_call",
    "custom_tool_call",
    "computer_call",
    "local_shell_call",
    "apply_patch_call",
    "mcp_approval_request",
}


def _is_client_tool_item(item: Any) -> bool:
    """True for an output item the client, not the provider, must execute."""
    if not isinstance(item, dict):
        return False
    kind = item.get("type")
    if not isinstance(kind, str):
        return False
    if kind == "shell_call":
        environment = item.get("environment")
        hosted = isinstance(environment, dict) and str(
            environment.get("type")
        ).startswith("container")
        return not hosted
    if kind == "tool_search_call":
        return item.get("execution") == "client"
    return kind in _RESPONSES_TOOL_ITEMS


def _reject_responses_tool_call(payload: dict[str, Any]) -> None:
    output_items = payload.get("output", [])
    if isinstance(output_items, list) and any(
        _is_client_tool_item(item) for item in output_items
    ):
        raise ValueError(TOOL_CALL_ERROR)


class OpenAIResponsesClient(OpenAICompatibleClient):
    """OpenAI's Responses endpoint."""

    def endpoint(self) -> str:
        return self._route("/responses")

    def body(self, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        validate_native_request_options(self.model, options)
        body: dict[str, Any] = {
            "model": self.model["model"],
            "input": prompt,
            "store": False,
        }
        if options.get("system_prompt"):
            body["instructions"] = options["system_prompt"]
        limit = reply_limit(options)
        body["max_output_tokens"] = limit
        body.update(_provider_options(options, "openai"))
        return body

    def _read_reply(self, response: Any) -> dict[str, Any]:
        """Read the one JSON object the Responses API answers with."""
        body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise ValueError("provider response exceeded the 8 MiB safety limit")
        payload = _stream_object(json.loads(body))
        status = payload.get("status")
        requires_status = self.model.get("provider") == "openai" and self.model[
            "model"
        ].startswith(_GPT_6_PREFIXES)
        if payload.get("error") or (
            status != "completed" and (status is not None or requires_status)
        ):
            raise ValueError("Responses API did not finish a complete text response")
        usage = _stream_object(payload.get("usage"))
        input_details = _stream_object(usage.get("input_tokens_details"))
        _reject_responses_tool_call(payload)
        text = payload.get("output_text")
        if text is not None and not isinstance(text, str):
            raise TypeError("Responses API returned malformed output text")
        text = text or ""
        if not text:
            output_items = payload.get("output", [])
            if not isinstance(output_items, list):
                raise TypeError("Responses API returned malformed output items")
            for output in output_items:
                output = _stream_object(output)
                content_items = output.get("content", [])
                if not isinstance(content_items, list):
                    raise TypeError("Responses API returned malformed content")
                for content in content_items:
                    content = _stream_object(content)
                    if content.get("type") in {"output_text", "text"}:
                        chunk = content.get("text")
                        if not isinstance(chunk, str):
                            raise TypeError("Responses API returned malformed text")
                        text += chunk
        counts = {
            "input_tokens": usage.get("input_tokens"),
            "cached_input_tokens": input_details.get("cached_tokens"),
            "output_tokens": usage.get("output_tokens"),
        }
        if self.model.get("provider") == "xai":
            details = _stream_object(usage.get("output_tokens_details"))
            counts["output_tokens"] = _xai_output_tokens(
                counts["input_tokens"],
                counts["output_tokens"],
                usage.get("total_tokens"),
                details.get("reasoning_tokens"),
            )
        counts.update(_responses_writes(input_details, usage.get("x_details")))
        return {"text": text, "usage": counts, "model": payload.get("model")}

    def _reply_result(
        self,
        reply: dict[str, Any],
        attempt_started: float,
        request_options: dict[str, Any],
    ) -> dict[str, Any]:
        finished = time.perf_counter()
        text = reply["text"]
        return {
            "ok": bool(text),
            "latency_seconds": finished - attempt_started,
            "ttft_seconds": None,
            "output_tokens_per_second": None,
            **self._usage_fields(reply["usage"], request_options),
            "response_chars": len(text),
            "response": text,
            "observed_model": observed_model([reply["model"]]),
            "error": None if text else "Responses API returned no text output",
            "failure_category": None if text else "provider_error",
        }


def requested_inference_geo(
    model: dict[str, Any], options: dict[str, Any]
) -> str | None:
    """The non-global `inference_geo` an Anthropic request asks for."""
    if model.get("provider") != "anthropic":
        return None
    geo = _provider_options(options, "anthropic").get("inference_geo")
    return geo if geo is not None and geo != "global" else None


def _one_hour_cache_writes(usage: dict[str, Any]) -> bool:
    detail = usage.get("cache_creation")
    if not isinstance(detail, dict):
        return False
    hourly = detail.get("ephemeral_1h_input_tokens")
    return isinstance(hourly, (int, float)) and hourly > 0


class AnthropicClient(ProviderClient):
    requires_complete_stream = True
    # `message_delta` carries the final output count, `message_stop` ends the stream.
    completion_evidence = frozenset({"message_delta", "message_stop"})
    complete_stop_reasons = frozenset({"end_turn", "stop_sequence"})
    requires_stop_reason = True

    def stop_reasons(self, event: dict[str, Any]) -> set[str]:
        if event.get("type") != "message_delta":
            return set()
        reason = (event.get("delta") or {}).get("stop_reason")
        return set() if reason is None else {str(reason)}

    def event_evidence(self, event: dict[str, Any]) -> set[str]:
        return {str(event.get("type"))} & self.completion_evidence

    def _geo_fields(
        self, usage: dict[str, Any], request_options: dict[str, Any]
    ) -> dict[str, str]:
        geo = usage.get("inference_geo") or requested_inference_geo(
            self.model, request_options
        )
        if geo is None or geo in {"global", "not_available"}:
            return {}
        return {"inference_geo": geo}

    def endpoint(self) -> str:
        return self._route("/messages")

    def headers(self, api_key: str | None) -> dict[str, str]:
        return {
            "x-api-key": api_key or "",
            "anthropic-version": self.model.get("api_version", "2023-06-01"),
        }

    def body(self, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        validate_native_request_options(self.model, options)
        body: dict[str, Any] = {
            "model": self.model["model"],
            "messages": [{"role": "user", "content": prompt}],
            "stream": True,
            "max_tokens": reply_limit(options),
        }
        if "temperature" in options and supports_temperature(self.model):
            body["temperature"] = options["temperature"]
        if options.get("system_prompt"):
            body["system"] = options["system_prompt"]
        body.update(_provider_options(options, "anthropic"))
        return body

    def parse_event(self, event: dict[str, Any]) -> tuple[str | None, TokenUsage]:
        if event.get("type") == "error":
            raise ValueError("Anthropic returned a provider error event")
        block = event.get("content_block")
        if (
            event.get("type") == "content_block_start"
            and isinstance(block, dict)
            and block.get("type") == "tool_use"
        ) or (
            event.get("type") == "message_delta"
            and (event.get("delta") or {}).get("stop_reason") == "tool_use"
        ):
            raise ValueError(TOOL_CALL_ERROR)
        usage = event.get("usage") or (event.get("message") or {}).get("usage") or {}
        # Anthropic's input count excludes both cache reads and writes; our
        # normalized count includes them for partition costing and price bands.
        uncached = usage.get("input_tokens")
        cached = usage.get("cache_read_input_tokens", 0)
        written = usage.get("cache_creation_input_tokens", 0)
        parts = (uncached, cached, written)
        total_input = None
        if (
            valid_token_count(uncached)
            and valid_token_count(cached)
            and valid_token_count(written)
        ):
            total_input = int(uncached) + int(cached) + int(written)
        elif uncached is not None:
            # Pass an invalid count on: `None` would leave an earlier event's
            # count standing, and the request would be priced on it.
            total_input = next(
                (p for p in parts if p is not None and not valid_token_count(p)), None
            )
        normalized = {
            "input_tokens": total_input,
            "cached_input_tokens": usage.get("cache_read_input_tokens"),
            "output_tokens": usage.get("output_tokens"),
        }
        if "cache_creation_input_tokens" in usage:
            normalized["cache_write_input_tokens"] = usage[
                "cache_creation_input_tokens"
            ]
        geo = reported_model(usage.get("inference_geo"))
        if geo:
            # Kept with this event's counts; a later event may omit it. Models
            # without the option report `not_available`, the standard route,
            # which must win over a requested option.
            normalized["inference_geo"] = geo
        if _one_hour_cache_writes(usage):
            # A later event repeats cumulative counts without this detail, so
            # keep the signal in its own key for the cost estimate.
            normalized["cache_write_1h"] = True
        delta = event.get("delta") or {}
        return delta.get("text"), normalized

    def event_model(self, event: dict[str, Any]) -> Any:
        """Only `message_start` names the model, inside its message."""
        message = event.get("message")
        return message.get("model") if isinstance(message, dict) else None


def _gemini_has_tool_call(candidates: Any) -> bool:
    for candidate in candidates if isinstance(candidates, list) else []:
        if not isinstance(candidate, dict):
            continue
        if candidate.get("finishReason") in _GEMINI_TOOL_FINISH:
            return True
        content = candidate.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        if any(isinstance(p, dict) and p.get("functionCall") for p in parts or []):
            return True
    return False


class GeminiClient(ProviderClient):
    requires_complete_stream = True
    stop_reason_field = "finishReason"
    complete_stop_reasons = frozenset({"STOP"})

    def stop_reasons(self, event: dict[str, Any]) -> set[str]:
        return {
            str(candidate["finishReason"])
            for candidate in event.get("candidates") or []
            if isinstance(candidate, dict) and candidate.get("finishReason") is not None
        }

    def terminal_event(self, event: dict[str, Any]) -> bool:
        candidates = event.get("candidates") or []
        return bool(candidates and candidates[0].get("finishReason"))

    def endpoint(self) -> str:
        model = self.model["model"]
        return self._route(f"/models/{model}:streamGenerateContent?alt=sse")

    def headers(self, api_key: str | None) -> dict[str, str]:
        return {"x-goog-api-key": api_key or ""}

    def body(self, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        parts: list[dict[str, Any]] = [{"text": prompt}]
        parts.extend(
            {
                "inlineData": {
                    "mimeType": image["mime_type"],
                    "data": image["data"],
                }
            }
            for image in input_image_parts(options)
        )
        body: dict[str, Any] = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {},
        }
        generation = body["generationConfig"]
        if "temperature" in options and supports_temperature(self.model):
            generation["temperature"] = options["temperature"]
        limit = reply_limit(options)
        generation["maxOutputTokens"] = limit
        validate_native_request_options(self.model, options)
        if options.get("system_prompt"):
            body["systemInstruction"] = {"parts": [{"text": options["system_prompt"]}]}
        provider_options = _provider_options(options, "gemini")
        provider_generation = provider_options.pop("generationConfig", {})
        generation.update(provider_generation)
        if self.model["model"] in GEMINI_4_MODELS:
            for parameter in ("temperature", "topP", "topK"):
                generation.pop(parameter, None)
        body.update(provider_options)
        return body

    def parse_event(self, event: dict[str, Any]) -> tuple[str | None, TokenUsage]:
        usage = event.get("usageMetadata") or {}
        output_tokens = usage.get("candidatesTokenCount")
        thoughts = usage.get("thoughtsTokenCount", 0)
        if valid_token_count(output_tokens):
            # An omitted optional reasoning count means no reported reasoning.
            # Explicit malformed components remain invalid evidence, without coercion.
            output_tokens = (
                int(output_tokens) + int(thoughts)
                if valid_token_count(thoughts)
                else thoughts
            )
        normalized = {
            "input_tokens": usage.get("promptTokenCount"),
            "output_tokens": output_tokens,
        }
        if usage.get("cachedContentTokenCount") is not None:
            normalized["cached_input_tokens"] = usage["cachedContentTokenCount"]
        candidates = event.get("candidates") or []
        if _gemini_has_tool_call(candidates):
            raise ValueError(TOOL_CALL_ERROR)
        parts = (
            ((candidates[0].get("content") or {}).get("parts") or [])
            if candidates
            else []
        )
        text = (
            "".join(part.get("text", "") for part in parts if not part.get("thought"))
            or None
        )
        return text, normalized

    def event_model(self, event: dict[str, Any]) -> Any:
        """Each chunk names the serving model version."""
        return event.get("modelVersion")


class MockClient(ProviderClient):
    def endpoint(self) -> str:
        url: str = self.model["base_url"]
        return url

    def headers(self, api_key: str | None) -> dict[str, str]:
        return {}

    def body(self, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        return {"prompt": prompt, **options}

    def parse_event(self, event: dict[str, Any]) -> tuple[str | None, TokenUsage]:
        return event.get("text"), event.get("usage", {})

    def run(self, prompt: str, request_options: dict[str, Any]) -> dict[str, Any]:
        input_image_parts(request_options)
        response = str(
            self.model.get("response", request_options.get("response", "ok"))
        )
        input_tokens = max(1, len(prompt.split()))
        output_tokens = max(1, len(response.split()))
        return {
            "ok": True,
            "latency_seconds": float(self.model.get("latency_seconds", 0.001)),
            "ttft_seconds": float(self.model.get("ttft_seconds", 0.001)),
            "output_tokens_per_second": output_tokens
            / float(self.model.get("latency_seconds", 0.001)),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "response_chars": len(response),
            "response": response,
            # The mock is not a provider; it reports no model.
            "observed_model": None,
            "error": None,
        }


def create_client(model: dict[str, Any], timeout: float) -> ProviderClient:
    provider = model.get("provider", "openai_compatible")
    resolved = with_provider_defaults(model)
    if provider == "qwen" and resolved.get("model") in _LISTS["qwen_combined_output"]:
        resolved.setdefault("max_tokens_parameter", _QWEN_COMBINED_PARAMETER)
    if "base_url" not in resolved:
        raise ValueError(
            f"model {model.get('name', model.get('model'))!r} requires base_url "
            f"for provider {provider!r}"
        )
    if "[REDACTED]" in str(resolved["base_url"]):
        raise ValueError("base_url is masked; copy the route from your config")
    require_http_url(resolved["base_url"], resolve_host=False)
    if provider in _NATIVE_TEXT_PROVIDERS:
        validate_native_request_options(resolved, {})
    adapters: dict[str, Any] = {
        "openai": OpenAICompatibleClient,
        "openrouter": OpenAICompatibleClient,
        "xai": OpenAICompatibleClient,
        "openai_compatible": OpenAICompatibleClient,
        "deepseek": OpenAICompatibleClient,
        "qwen": OpenAICompatibleClient,
        "zai": NativeTextClient,
        "moonshot": NativeTextClient,
        "minimax": NativeTextClient,
        "mistral": NativeTextClient,
        "meta": NativeTextClient,
        "cohere": CohereClient,
        "foundry": FoundryClient,
        "bedrock": NativeTextClient,
        "anthropic": AnthropicClient,
        "gemini": GeminiClient,
        "mock": MockClient,
    }
    if incompatible_text_smoke_reason(resolved):
        raise IncompatibleCatalogTypeError(
            "typed-decision and other non-text catalogue types are incompatible "
            "with the text smoke adapter"
        )
    try:
        adapter = (
            OpenAIResponsesClient
            if resolved.get("adapter") == "openai_responses"
            else adapters[provider]
        )
    except KeyError as exc:
        raise ValueError(
            f"unsupported provider {provider!r}; choose {', '.join(sorted(adapters))}"
        ) from exc
    client = adapter(resolved, timeout)
    require_https_for_credentials(resolved, resolved["base_url"])
    return client
