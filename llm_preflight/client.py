from __future__ import annotations

import time
from typing import Any

from .adapter_anthropic import (
    AnthropicClient,
    _one_hour_cache_writes,
    requested_inference_geo,
)
from .adapter_base import (
    MAX_OBSERVED_MODEL_CHARS,
    MAX_RESPONSE_BYTES,
    MIN_GENERATION_WINDOW_SECONDS,
    TOOL_CALL_ERROR,
    ProviderClient,
    TokenUsage,
    observed_model,
    reported_model,
)
from .adapter_chat import OpenAICompatibleClient
from .adapter_cohere import CohereClient
from .adapter_foundry import FoundryClient
from .adapter_gemini import GeminiClient
from .adapter_mock import MockClient
from .adapter_native import NativeTextClient
from .adapter_responses import OpenAIResponsesClient
from .eligibility import IncompatibleCatalogTypeError, incompatible_text_smoke_reason
from .providers import (
    PROVIDER_DEFAULTS,
    with_provider_defaults,
)
from .request_options import (
    _LISTS,
    _NATIVE_TEXT_PROVIDERS,
    _QWEN_COMBINED_PARAMETER,
    DEFAULT_MAX_OUTPUT_TOKENS,
    GEMINI_4_MODELS,
    GEMINI_4_THINKING_LEVELS,
    MISTRAL_GREEDY_TOP_P_MODELS,
    _dearer_write_family,
    cannot_turn_writes_off,
    claude_behaviour,
    hosted_tool_settings,
    is_output_limit,
    longer_cache_settings,
    may_bill_hosted_fee,
    needs_mistral_top_p,
    reply_limit,
    sent_provider_options,
    supports_temperature,
    uncapped_reasoning_settings,
    unpriced_cache_write_settings,
    unpriced_tier_settings,
    unseen_cost_settings,
    validate_bedrock_route,
    validate_foundry_route,
    validate_native_request_options,
)
from .security import (
    require_http_url,
    require_https_for_credentials,
)

__all__ = [
    "DEFAULT_MAX_OUTPUT_TOKENS",
    "GEMINI_4_MODELS",
    "GEMINI_4_THINKING_LEVELS",
    "MAX_OBSERVED_MODEL_CHARS",
    "MAX_RESPONSE_BYTES",
    "MIN_GENERATION_WINDOW_SECONDS",
    "MISTRAL_GREEDY_TOP_P_MODELS",
    "PROVIDER_DEFAULTS",
    "TOOL_CALL_ERROR",
    "AnthropicClient",
    "CohereClient",
    "FoundryClient",
    "GeminiClient",
    "MockClient",
    "NativeTextClient",
    "OpenAICompatibleClient",
    "OpenAIResponsesClient",
    "ProviderClient",
    "TokenUsage",
    "_dearer_write_family",
    "_one_hour_cache_writes",
    "cannot_turn_writes_off",
    "claude_behaviour",
    "create_client",
    "hosted_tool_settings",
    "is_output_limit",
    "longer_cache_settings",
    "may_bill_hosted_fee",
    "needs_mistral_top_p",
    "observed_model",
    "reply_limit",
    "reported_model",
    "requested_inference_geo",
    "sent_provider_options",
    "supports_temperature",
    "time",
    "uncapped_reasoning_settings",
    "unpriced_cache_write_settings",
    "unpriced_tier_settings",
    "unseen_cost_settings",
    "validate_bedrock_route",
    "validate_foundry_route",
    "validate_native_request_options",
]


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
