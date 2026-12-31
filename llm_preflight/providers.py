"""Native public routes shared by transports and pricing provenance checks."""

import re
import urllib.parse
from typing import Any

# Foundry bills a deployment per type; a bundled price names the types it covers.
FOUNDRY_DEPLOYMENT_TYPES = ("global", "data_zone", "regional")

# Bedrock inference-profile prefixes; the model ID after the prefix is the base ID.
BEDROCK_PROFILE_PREFIXES = ("us-gov", "global", "apac", "us", "eu", "jp", "au", "ca")
_BEDROCK_HOST = re.compile(
    r"bedrock-runtime\.([a-z]{2}(?:-[a-z]+)+-[0-9]+)\.amazonaws\.com", re.ASCII
)

PROVIDER_DEFAULTS = {
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "api_key_env": "OPENAI_API_KEY",
        "max_tokens_parameter": "max_completion_tokens",
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_env": "OPENROUTER_API_KEY",
    },
    "xai": {
        "base_url": "https://api.x.ai/v1",
        "api_key_env": "XAI_API_KEY",
    },
    "anthropic": {
        "base_url": "https://api.anthropic.com/v1",
        "api_key_env": "ANTHROPIC_API_KEY",
    },
    "gemini": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "api_key_env": "GEMINI_API_KEY",
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com/v1",
        "api_key_env": "DEEPSEEK_API_KEY",
    },
    "qwen": {
        "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "api_key_env": "DASHSCOPE_API_KEY",
    },
    "zai": {
        "base_url": "https://api.z.ai/api/paas/v4",
        "api_key_env": "ZAI_API_KEY",
    },
    "moonshot": {
        "base_url": "https://api.moonshot.ai/v1",
        "api_key_env": "MOONSHOT_API_KEY",
    },
    "minimax": {
        "base_url": "https://api.minimax.io/v1",
        "api_key_env": "MINIMAX_API_KEY",
        "max_tokens_parameter": "max_completion_tokens",
    },
    "mistral": {
        "base_url": "https://api.mistral.ai/v1",
        "api_key_env": "MISTRAL_API_KEY",
    },
    "meta": {
        "base_url": "https://api.meta.ai/v1",
        # Names an env var, not a key: detect-secrets keyword false positive.
        "api_key_env": "MODEL_API_KEY",  # pragma: allowlist secret
        "max_tokens_parameter": "max_completion_tokens",
    },
    "cohere": {
        "base_url": "https://api.cohere.com/v2",
        "api_key_env": "COHERE_API_KEY",
    },
    "foundry": {
        # Names an env var, not a key: detect-secrets keyword false positive.
        "api_key_env": "FOUNDRY_API_KEY",  # pragma: allowlist secret
        "max_tokens_parameter": "max_completion_tokens",
    },
    "bedrock": {
        # Names an env var, not a key: detect-secrets keyword false positive.
        "api_key_env": "AWS_BEARER_TOKEN_BEDROCK",  # pragma: allowlist secret
        "max_tokens_parameter": "max_completion_tokens",
    },
    "typesafe": {
        "base_url": "https://api.typesafe.ai/v1",
        "api_key_env": "TYPESAFE_API_KEY",
    },
    "mock": {
        "base_url": "https://mock.local/v1",
    },
}


def with_provider_defaults(model: dict[str, Any]) -> dict[str, Any]:
    """The model's route: its provider's defaults, then what the model sets."""
    provider = model.get("provider", "openai_compatible")
    return {**PROVIDER_DEFAULTS.get(provider, {}), **model}


def unsupported_provider(model: dict[str, Any]) -> str | None:
    """Why no client can send to this model's provider, else None.

    The `openai_responses` adapter sends to any provider name with a `base_url`.
    """
    provider = model.get("provider", "openai_compatible")
    known = {*PROVIDER_DEFAULTS, "openai_compatible"}
    if provider in known or model.get("adapter") == "openai_responses":
        return None
    return f"unsupported provider {provider!r}; choose {', '.join(sorted(known))}"


# The adapter names that match what each provider's client sends. The chat names
# all send one request. A provider not listed here is not checked.
_PROVIDER_ADAPTERS: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(
        ("openai", "openrouter", "xai", "deepseek", "qwen", "zai", "openai_compatible"),
        ("openai_responses", "openai_compatible_chat", "openrouter_chat", "xai_chat"),
    ),
    "anthropic": ("anthropic_messages",),
    "gemini": ("gemini_generate_content",),
    "cohere": ("cohere_chat",),
    **dict.fromkeys(
        ("moonshot", "minimax", "mistral", "meta", "foundry", "bedrock"),
        ("openai_compatible_chat",),
    ),
}


def _on_another_host(model: dict[str, Any], provider: str) -> bool:
    """Whether `base_url` leads away from the provider's own host."""
    url = str(model.get("base_url") or "")
    if not url:
        return False
    try:
        host = url_host(url, sends=False)
    except ValueError:
        return True  # `base_url_fault` refuses it.
    return host != url_host(PROVIDER_DEFAULTS[provider]["base_url"])


def adapter_fault(model: dict[str, Any]) -> str | None:
    """Why this model's `adapter` is wrong for its provider, else None."""
    provider = model.get("provider", "openai_compatible")
    adapter = model.get("adapter")
    allowed = _PROVIDER_ADAPTERS.get(provider)
    if adapter is None or allowed is None:
        return None
    # Their own hosts have no Responses endpoint; a gateway in front of them can.
    if provider in ("anthropic", "gemini") and _on_another_host(model, provider):
        allowed = (*allowed, "openai_responses")
    if adapter in allowed:
        return None
    return f"{provider} requires adapter={' or '.join(allowed)}, or none"


def missing_base_url(model: dict[str, Any]) -> str | None:
    """Why this model has nowhere to send, else None.

    A provider in `PROVIDER_DEFAULTS` has a route of its own, or a route check
    that names the one it needs (`foundry`, `bedrock`).
    """
    provider = model.get("provider", "openai_compatible")
    if provider in PROVIDER_DEFAULTS or model.get("base_url"):
        return None
    name = model.get("name", model.get("model"))
    return f"model {name!r} requires base_url for provider {provider!r}"


def url_host(url: str, *, sends: bool = True) -> str:
    """The host in `url`; the error never quotes the URL, unlike Python's own.

    With `sends`, also refuse what a request cannot carry: a bad port, and
    whitespace or a control character anywhere but at the start.
    """
    if not (sends and any(char <= " " or char == "\x7f" for char in url.lstrip())):
        try:
            parsed = urllib.parse.urlsplit(url)
            if sends:
                _ = parsed.port
            return (parsed.hostname or "").rstrip(".")
        except ValueError:
            pass
    raise ValueError("it is not a valid URL")


def on_openrouter(model: dict[str, Any]) -> bool:
    """Whether OpenRouter gets the request, by provider name or by host."""
    if model.get("provider") == "openrouter":
        return True
    try:
        host = url_host(str(model.get("base_url") or ""), sends=False)
    except ValueError:
        return False  # A saved route can hold a masked URL; no request uses it.
    # The leading dot takes in regional hosts such as eu.openrouter.ai.
    return f".{host}".endswith(".openrouter.ai")


def has_openrouter_suffix(model: dict[str, Any], suffix: str) -> bool:
    """Whether the model ID carries a lower-case `suffix`, in any letter case."""
    return suffix in str(model.get("model")).lower().split(":")[1:] and on_openrouter(
        model
    )


def has_openrouter_preset(model: dict[str, Any]) -> bool:
    """Whether the model ID names an OpenRouter preset, in any letter case."""
    return "@preset/" in str(model.get("model")).lower() and on_openrouter(model)


_ASCII_DELETE = 0x7F


def _require_sendable(url: str) -> None:
    """Refuse a path, query or host name that a request cannot carry."""
    import http.client
    import urllib.request

    # A client appends a path, so whitespace that ends `url` is sent inside it;
    # `Request` would strip it from `url` alone.
    request = urllib.request.Request(url.rstrip("/") + "/models")
    if not request.selector.isascii():
        raise ValueError(
            "its path or query has a non-ASCII character; percent-encode it"
        )
    try:
        request.host.encode("latin-1")  # the `Host` header
        hostname = urllib.parse.urlsplit(request.full_url).hostname or ""
        looked_up = hostname.encode("idna")
        # Reads the port from the decoded host, where `%3A` is a colon.
        http.client.HTTPConnection(request.host)
    except (UnicodeError, http.client.InvalidURL):
        sendable = False
    else:
        # IDNA turns a no-break space into a space; `request.host` is
        # percent-decoded, so `%20` is one there.
        sendable = not any(
            byte <= ord(" ") or byte == _ASCII_DELETE
            for byte in looked_up + request.host.encode("latin-1")
        )
    if not sendable:
        raise ValueError("a request cannot carry its host name")


def base_url_fault(model: dict[str, Any]) -> str | None:
    """What makes every request to this route's `base_url` fail, else None.

    No host is looked up, so a name that leads to a private address still fails
    at its request. No message quotes the URL: it can hold a credential.
    """
    # Loaded here: listing the MCP tools must not load network code.
    from .security import require_http_url, require_https_for_credentials

    provider = model.get("provider", "openai_compatible")
    defaults = PROVIDER_DEFAULTS.get(provider, {})
    route = with_provider_defaults(model)
    url = str(route.get("base_url") or "")
    own_check = provider in PROVIDER_DEFAULTS and "base_url" not in defaults
    # `foundry` and `bedrock` name the route to use when it is missing or not https.
    own_route = own_check and not url.lstrip().lower().startswith("https://")
    sends = provider != "mock"  # `mock` sends nothing, so any host and port will do
    try:
        if not own_route and "[REDACTED]" in url:
            raise ValueError("it is masked; copy the route from your config")
        host = url_host(url, sends=sends)
        if own_route:
            return None
        require_http_url(url, resolve_host=False)
        if sends:
            if f".{host}".endswith(".localhost"):
                raise ValueError("URL must use a public host")
            _require_sendable(url)
        require_https_for_credentials(route, url)
    except ValueError as exc:
        return str(exc)
    return None


def unusable_base_url(model: dict[str, Any]) -> str | None:
    """Why every request to this model's `base_url` would be refused, else None."""
    fault = base_url_fault(model)
    if fault is None:
        return None
    name = model.get("name", model.get("model"))
    return f"model {name!r} has a base_url that cannot be used: {fault}"


def model_route_error(model: dict[str, Any]) -> str | None:
    """Why no client can send to this model, else None."""
    return (
        unsupported_provider(model)
        or missing_base_url(model)
        or unusable_base_url(model)
    )


def require_supported_providers(config: dict[str, Any]) -> None:
    """Refuse a config with a model no client can send to, before any request."""
    for model in config.get("models", []):
        if message := model_route_error(model):
            raise ValueError(message)


def bedrock_region(base_url: object) -> str | None:
    """The AWS Region of a keyed bedrock-runtime Chat Completions route, else None."""
    if not isinstance(base_url, str):
        return None
    try:
        parsed = urllib.parse.urlsplit(base_url)
        explicit_port = parsed.port
    except ValueError:
        return None
    match = _BEDROCK_HOST.fullmatch(parsed.hostname or "")
    if (
        parsed.scheme != "https"
        or "@" in parsed.netloc
        or explicit_port is not None
        or parsed.query
        or parsed.fragment
        or parsed.path.rstrip("/") != "/openai/v1"
        or match is None
    ):
        return None
    return match.group(1)


def bedrock_base_model(model: str) -> str:
    """The base model ID of a Bedrock inference-profile ID."""
    for prefix in BEDROCK_PROFILE_PREFIXES:
        if model.startswith(prefix + "."):
            return model[len(prefix) + 1 :]
    return model


# A ``provider_options`` object with one of these keys holds a section per route;
# without one, every key in it is sent as written.
PROVIDER_OPTION_SECTIONS = frozenset({*PROVIDER_DEFAULTS, "openai_compatible", "all"})
