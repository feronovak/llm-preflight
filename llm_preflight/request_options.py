"""Validate provider options and identify settings that affect billing."""

from __future__ import annotations

import math
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from datetime import date
from typing import Any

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
)
from .retirements import bundled_alias

DEFAULT_MAX_OUTPUT_TOKENS = 256


# Model lists of the request checks. Claude's rules are its `behaviours` rows.
REQUEST_LISTS = BUNDLED_REQUEST_LISTS
GEMINI_4_THINKING_LEVELS = REQUEST_LISTS["gemini_thinking_levels"]
GEMINI_4_MODELS = frozenset(GEMINI_4_THINKING_LEVELS)
GPT_6_PREFIXES = tuple(REQUEST_LISTS["openai_gpt6_prefixes"])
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
            model_id in REQUEST_LISTS["openai_no_temperature"]
            or model_id.startswith(
                (*REQUEST_LISTS["openai_no_temperature_prefixes"], *GPT_6_PREFIXES)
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


def provider_options_for(options: dict[str, Any], provider: str) -> dict[str, Any]:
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


MISTRAL_GREEDY_TOP_P_MODELS = frozenset(REQUEST_LISTS["mistral_greedy_top_p"])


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
QWEN_COMBINED_PARAMETER = "max_completion_tokens"
# Their APIs do not take `stream_options`.
NO_STREAM_OPTIONS = frozenset({"mistral", "cohere", "zai"})
NATIVE_TEXT_PROVIDERS = frozenset(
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
    return provider_options_for(options, _merged_section(model))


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
    if model.get("provider") != "xai" or model_id in REQUEST_LISTS["xai_no_reasoning"]:
        return []
    named = f"the reasoning of xAI model {model_id!r}, billed beyond any output limit"
    if model_id not in REQUEST_LISTS["xai_reasoning_off"]:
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
    if sent.get("enable_code_interpreter"):
        keys.append("enable_code_interpreter")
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


def dearer_write_family(model: dict[str, Any]) -> str | None:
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
        and dearer_write_family(model) == "openai"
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


def cache_write_settings(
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
    family = dearer_write_family(model)
    if family is None:
        return []
    return cache_write_settings(model, options, family)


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


def adds_default_tier(model: dict[str, Any], options: dict[str, Any]) -> bool:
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
    provider_options = provider_options_for(options, "gemini")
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
    body = dict(provider_options_for(options, "anthropic"))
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


_GEMINI_4_SYNC_LIMIT = 65_536


def _validate_gemini_4_options(model_id: str, options: dict[str, Any]) -> None:
    """Refuse the limits and settings Gemini 4 does not take."""
    limit = reply_limit(options)
    if not is_output_limit(limit):
        raise ValueError(
            "Gemini 4 needs request.max_output_tokens to be a positive whole number"
        )
    if limit > _GEMINI_4_SYNC_LIMIT:
        raise ValueError(
            f"Gemini 4 synchronous output is limited to {_GEMINI_4_SYNC_LIMIT} tokens"
        )
    provider_options = provider_options_for(options, "gemini")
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
        if model_id in REQUEST_LISTS["moonshot_five_efforts"]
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
        if model["model"] in REQUEST_LISTS["minimax_adaptive_only"]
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
    if model.get("model") in REQUEST_LISTS["zai_reasoning_required"]:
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
    if model.get("model") not in REQUEST_LISTS["qwen_combined_output"]:
        return
    parameter = model.get("max_tokens_parameter", QWEN_COMBINED_PARAMETER)
    thinking_disabled = provider_options.get(
        "enable_thinking"
    ) is False and provider_options.get("reasoning_effort") in (None, "none")
    if parameter != QWEN_COMBINED_PARAMETER and not (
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
    unsupported = provider_options_for(options, "openai").keys() - supported
    if unsupported:
        raise ValueError(
            "Responses provider_options are unsupported: "
            + ", ".join(sorted(unsupported))
            + "; use the configured prompt and request.max_output_tokens"
        )


def _reject_unpriced_claude_settings(model_id: str, options: dict[str, Any]) -> None:
    provider_options = provider_options_for(options, "anthropic")
    if provider_options.get("speed", "standard") != "standard":
        raise ValueError(
            "Anthropic preflight prices standard-speed requests only; "
            "fast mode is not priced"
        )
    if (
        model_id in REQUEST_LISTS["anthropic_no_inference_geo"]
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


def _check_standard_prices(
    provider: str, model_id: str, options: dict[str, Any], strict_openai: bool
) -> None:
    # Exact IDs: only these GPT-5.6 models are held to the bundled standard rates.
    if (
        provider == "openai"
        and model_id in REQUEST_LISTS["openai_gpt56_standard_priced"]
    ):
        _validate_openai_standard_pricing(
            provider_options_for(options, provider), "GPT-5.6"
        )
    elif (
        provider == "openai"
        and not strict_openai
        and has_public_price((provider, model_id))
    ):
        _validate_openai_service_tier(provider_options_for(options, provider), model_id)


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
    strict_openai = provider == "openai" and model_id.startswith(GPT_6_PREFIXES)
    if provider == "openai" and model.get("adapter") == "openai_responses":
        _reject_unsupported_responses_options(options)
    sent_options = provider_options_for(options, _merged_section(model))
    _reject_output_limit_override(sent_options)
    _reject_completion_count(model, sent_options)
    if _merged_section(model) == "gemini":
        _validate_gemini_generation_config(options)
    if provider == "anthropic":
        _reject_unpriced_claude_settings(model_id, options)
    _check_standard_prices(provider, model_id, options, strict_openai)
    _reject_prompt_override(model, sent_options)
    if provider == "anthropic":
        _validate_claude_options(model, options)
    provider_options = provider_options_for(options, provider)
    if strict_openai:
        _validate_openai_standard_pricing(provider_options, "GPT-6")
    if provider == "foundry":
        validate_foundry_route(model)
    if provider == "bedrock":
        validate_bedrock_route(model)
    if fault := adapter_fault(model):
        raise ValueError(fault)
    if provider in NATIVE_TEXT_PROVIDERS:
        _validate_native_text(model, options, provider_options)
    if own_route and provider == "gemini" and model_id in GEMINI_4_MODELS:
        _validate_gemini_4_options(model_id, options)
    if rules := _PROVIDER_RULES.get(provider):
        rules(model, options, provider_options)
    # Last, so that a fault in the route or the settings keeps its own message.
    _reject_unsupported_images(model, options)
