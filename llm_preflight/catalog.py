from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import date
from typing import Any, cast

from . import clock
from .client import GEMINI_4_MODELS
from .model_data import is_rate, is_token_limit
from .pricing import (
    lists_write_storage_only,
    require_valid_prices,
    resolve_pricing,
)
from .providers import PROVIDER_DEFAULTS, base_url_fault, with_provider_defaults
from .redaction import credential_from_env
from .security import open_public_url, require_http_url

_MAX_CATALOG_RESPONSE_BYTES = 8 * 1024 * 1024

_NON_CHAT_NAME_TYPES = {
    "realtime": "realtime",
    "transcribe": "audio",
    "tts": "audio",
    "audio": "audio",
    "image": "image",
    "video": "video",
    "embed": "embedding",
    "computer-use": "agent",
    "robotics": "agent",
    "multi-agent": "agent",
    "omni": "media",
    "jev-": "decision",
}


def classify_catalog_model(model: dict[str, Any]) -> dict[str, Any]:
    """Attach a conservative benchmark category without guessing chat support."""
    classified = dict(model)
    if classified.get("catalog_type"):
        classified.setdefault("catalog_confidence", "manual")
        return classified
    capabilities = classified.get("capabilities") or {}
    name = str(classified.get("model", "")).casefold()
    modalities = capabilities.get("output_modalities")
    if not isinstance(modalities, list):
        modalities = []
    output = {str(item).casefold() for item in modalities}
    if "jev-" in name:
        classified["catalog_type"] = "decision"
        classified["catalog_confidence"] = "heuristic"
        return classified
    if capabilities.get("text_generation") == "ready":
        classified["catalog_type"] = "text-ready"
        classified["catalog_confidence"] = "official"
        return classified
    named_type = next(
        (kind for term, kind in _NON_CHAT_NAME_TYPES.items() if term in name), None
    )
    if named_type and not output:
        classified["catalog_type"] = named_type
        classified["catalog_confidence"] = "heuristic"
        return classified
    if capabilities.get("text_generation") == "candidate":
        classified["catalog_type"] = "text-candidate"
        classified["catalog_confidence"] = "official"
        return classified
    if output:
        if "text" in output:
            catalog_type = "text-chat"
        elif "image" in output:
            catalog_type = "image"
        elif "audio" in output:
            catalog_type = "audio"
        elif "video" in output:
            catalog_type = "video"
        elif "embeddings" in output or "embedding" in output:
            catalog_type = "embedding"
        else:
            catalog_type = "unknown"
        confidence = "official"
    else:
        catalog_type = next(
            (kind for term, kind in _NON_CHAT_NAME_TYPES.items() if term in name),
            "unknown",
        )
        confidence = "heuristic" if catalog_type != "unknown" else "unknown"
    classified["catalog_type"] = catalog_type
    classified["catalog_confidence"] = confidence
    return classified


def _get_json(
    url: str, key_env: str | None, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    require_http_url(url)
    key = credential_from_env(key_env)
    request_headers = dict(headers or {})
    if key:
        request_headers.setdefault("Authorization", f"Bearer {key}")
    request = urllib.request.Request(url, headers=request_headers)
    try:
        with open_public_url(request, timeout=30) as response:
            body = response.read(_MAX_CATALOG_RESPONSE_BYTES + 1)
    except TypeError as exc:  # a configured header value; not the listing's fault
        raise ValueError(f"discovery request cannot be sent: {exc}") from None
    if len(body) > _MAX_CATALOG_RESPONSE_BYTES:
        raise ValueError("catalog response exceeded the 8 MiB safety limit")
    payload: dict[str, Any] = json.loads(body)
    return payload


def _listing_rows(payload: dict[str, Any], key: str) -> list[Any]:
    rows = payload.get(key, [])
    if not isinstance(rows, list):
        raise TypeError(f"{key} is not a list")
    return rows


def _openai_compatible_catalog(source: dict[str, Any]) -> list[dict[str, Any]]:
    config = with_provider_defaults(source)
    payload = _get_json(
        config["base_url"].rstrip("/") + "/models",
        config.get("api_key_env"),
        config.get("headers"),
    )
    return [
        {
            "name": item["id"],
            "provider": source["provider"],
            "model": item["id"],
            "created": item.get("created"),
            "owned_by": item.get("owned_by"),
            "capabilities": {
                "reasoning": None,
                **_text_capabilities(source["provider"], item["id"]),
            },
            "capability_evidence": [{"source": "official-id", "confidence": "low"}],
            "catalog_metadata": item,
        }
        for item in _listing_rows(payload, "data")
    ]


_REVIEWED_NATIVE_TEXT_IDS = {
    "kimi-k3.1-pro",
    "kimi-k3.1-pro-highspeed",
    "MiniMax-M3",
    "MiniMax-M3.1-Flash",
    "MiniMax-M4",
    "MiniMax-M4-Highspeed",
    "mistral-large-4",
    "mistral-large-4-0",
    "muse-wonder-1.0",
    "muse-spark-1.3",
    "muse-spark-1.2",
    "muse-spark-1.1",
    "muse-ember-1.0",
    "muse-ember-1.1",
}


_NOT_TEXT_TERMS = ("realtime", "audio", "image", "transcribe", "tts")


def _openai_text(model_id: str) -> bool:
    name = model_id.casefold()
    return name.startswith("gpt-") and not any(term in name for term in _NOT_TEXT_TERMS)


# Per discovery provider: which listed IDs are text candidates, and their adapter.
_TEXT_CANDIDATES: dict[str, tuple[Callable[[str], bool], str]] = {
    **dict.fromkeys(
        ("openai", "openai_compatible"), (_openai_text, "openai_responses")
    ),
    "deepseek": (
        lambda model_id: model_id.casefold().startswith("deepseek-"),
        "openai_compatible_chat",
    ),
    "qwen": (
        lambda model_id: "qwen" in model_id.casefold(),
        "openai_compatible_chat",
    ),
    **dict.fromkeys(
        ("moonshot", "minimax", "mistral", "meta"),
        (_REVIEWED_NATIVE_TEXT_IDS.__contains__, "openai_compatible_chat"),
    ),
}


def _text_capabilities(provider: str, model_id: str) -> dict[str, Any]:
    is_candidate, adapter = _TEXT_CANDIDATES[provider]
    if is_candidate(model_id):
        return {"text_generation": "candidate", "adapter": adapter}
    return {}


def _cohere(source: dict[str, Any]) -> list[dict[str, Any]]:
    config = with_provider_defaults(source)
    base_url = config["base_url"].rstrip("/").removesuffix("/v2") + "/v1/models"
    rows: list[dict[str, Any]] = []
    token = None
    seen: set[str] = set()
    for _ in range(20):
        params = {"page_size": "1000", "endpoint": "chat"}
        if token:
            params["page_token"] = token
        payload = _get_json(
            base_url + "?" + urllib.parse.urlencode(params),
            config.get("api_key_env"),
            config.get("headers"),
        )
        for item in _listing_rows(payload, "models"):
            if "chat" not in item.get("endpoints", []):
                continue
            rows.append(
                {
                    "provider": "cohere",
                    "model": item["name"],
                    "name": item["name"],
                    "capabilities": {
                        "text_generation": "candidate",
                        "adapter": "cohere_chat",
                    },
                    "capability_evidence": [
                        {"source": "official-metadata", "confidence": "low"}
                    ],
                    "catalog_metadata": item,
                }
            )
        token = payload.get("next_page_token")
        if not token or len(rows) >= int(source["limit"]):
            return rows
        if not isinstance(token, str) or token in seen:
            raise ValueError(
                "Cohere catalog pagination repeated or malformed its page token"
            )
        seen.add(token)
    raise ValueError("Cohere catalog pagination exceeded the 20-page safety limit")


def _typesafe(source: dict[str, Any]) -> list[dict[str, Any]]:
    config = with_provider_defaults(source)
    payload = _get_json(
        config["base_url"].rstrip("/") + "/models",
        config.get("api_key_env"),
        config.get("headers"),
    )
    result = []
    for item in payload.get("models") or payload.get("data") or []:
        model_id = item.get("name") or item.get("id")
        if not model_id:
            if any(not isinstance(item.get(k, ""), str) for k in ("name", "id")):
                raise TypeError("a row ID is null or not a string")
            continue
        result.append(
            {
                "name": item.get("description", model_id),
                "provider": "typesafe",
                "model": model_id,
                "created": item.get("release_date") or item.get("created"),
                "capabilities": {"text_generation": None},
                "capability_evidence": [{"source": "official", "confidence": "high"}],
                "catalog_type": "decision",
                "catalog_confidence": "official",
                "catalog_metadata": item,
            }
        )
    return result


def _anthropic(source: dict[str, Any]) -> list[dict[str, Any]]:
    config = with_provider_defaults(source)
    headers = {
        "x-api-key": credential_from_env(config.get("api_key_env")) or "",
        "anthropic-version": config.get("api_version", "2023-06-01"),
        **config.get("headers", {}),
    }
    payload = _get_json(
        config["base_url"].rstrip("/") + "/models?limit=1000",
        config.get("api_key_env"),
        headers,
    )
    return [
        {
            "name": item.get("display_name", item["id"]),
            "provider": "anthropic",
            "model": item["id"],
            "created": item.get("created_at"),
            "capabilities": {
                **(item.get("capabilities") or {}),
                "reasoning": (item.get("capabilities") or {}).get("thinking"),
                "text_generation": "ready",
                "adapter": "anthropic_messages",
            },
            "capability_evidence": [{"source": "official", "confidence": "high"}],
            "catalog_metadata": item,
        }
        for item in _listing_rows(payload, "data")
    ]


def _gemini(source: dict[str, Any]) -> list[dict[str, Any]]:
    config = with_provider_defaults(source)
    key = credential_from_env(config.get("api_key_env")) or ""
    url = config["base_url"].rstrip("/") + "/models?pageSize=1000"
    payload = _get_json(url, None, {"x-goog-api-key": key, **config.get("headers", {})})
    result = []
    for item in _listing_rows(payload, "models"):
        methods = item.get("supportedGenerationMethods", [])
        if "generateContent" not in methods:
            continue
        model_id = item["name"].removeprefix("models/")
        result.append(
            {
                "name": item.get("displayName", model_id),
                "provider": "gemini",
                "model": model_id,
                "context_length": item.get("inputTokenLimit"),
                "max_output_tokens": item.get("outputTokenLimit"),
                "capabilities": {
                    "reasoning": item.get("thinking"),
                    "methods": methods,
                    "temperature": model_id not in GEMINI_4_MODELS
                    and item.get("temperature") is not None,
                    "max_temperature": (
                        item.get("maxTemperature")
                        if model_id not in GEMINI_4_MODELS
                        else None
                    ),
                    "text_generation": "candidate",
                    "adapter": "gemini_generate_content",
                },
                "capability_evidence": [{"source": "official", "confidence": "high"}],
                "catalog_metadata": item,
            }
        )
    return result


# The keys of a `pricing.overrides` entry that only limit it to hours of the day.
_TIME_CONDITIONS = frozenset({"utc_start", "utc_end", "utc_days"})


_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_HOUR_MINUTES = 60
_DAY_MINUTES = 24 * _HOUR_MINUTES
_WEEK_MINUTES = 7 * _DAY_MINUTES
_LAST_CLOCK = 2400
# Token rates alone cannot bound these extra charges.
_EXTRA_FEES = ("request", "web_search", "internal_reasoning")
# The prices an hour-of-day entry may change that a cost is read from.
_HOURLY_PRICES = ("prompt", "completion", *_EXTRA_FEES, "input_cache_write")


def _minute_of_day(clock: Any) -> int | None:
    """A listing's whole-number HHMM clock value in minutes; None when unreadable."""
    if type(clock) is not int or not 0 <= clock <= _LAST_CLOCK:
        return None
    hour, minute = divmod(clock, 100)
    return hour * _HOUR_MINUTES + minute if minute < _HOUR_MINUTES else None


def _minutes_of_week(entry: dict[str, Any]) -> set[int] | None:
    """The minutes of the week an hour-of-day entry covers; None when unreadable.

    Minute 0 is Monday 00:00 UTC.
    """
    days = entry.get("utc_days", list(_DAYS))
    if (
        not isinstance(days, list)
        or not all(isinstance(day, str) and day in _DAYS for day in days)
        or ("utc_start" in entry) != ("utc_end" in entry)
    ):
        return None
    start = _minute_of_day(entry.get("utc_start", 0))
    end = _minute_of_day(entry.get("utc_end", 0))
    if start is None or end is None:
        return None
    # The days apply at the request instant, so a window that passes midnight
    # covers the end and the start of each listed day.
    length = (end - start) % _DAY_MINUTES or _DAY_MINUTES
    of_day = [minute % _DAY_MINUTES for minute in range(start, start + length)]
    return {
        _DAYS.index(day) * _DAY_MINUTES + minute for day in days for minute in of_day
    }


def _cover_the_week_once(entries: list[dict[str, Any]]) -> bool:
    """Whether readable entries cover every minute of the week exactly once."""
    covered: set[int] = set()
    for entry in entries:
        minutes = _minutes_of_week(entry)
        if minutes is None or not covered.isdisjoint(minutes):
            return False
        covered |= minutes
    return len(covered) == _WEEK_MINUTES


def _at_dearest_hour(pricing: dict[str, Any]) -> tuple[dict[str, Any], bool] | None:
    """`pricing` at the dearest listed rates, and whether it lists any hour.

    The base prices are those of the hour the listing is read. None when the
    hour entries cannot prove the dearest rate: they must cover every minute of
    the week exactly once and each state the same prices.
    """
    overrides = pricing.get("overrides")
    hours = [
        entry
        for entry in (overrides if isinstance(overrides, list) else [])
        if isinstance(entry, dict)
        and (conditions := entry.keys() - pricing.keys())
        and conditions <= _TIME_CONDITIONS
    ]
    if not hours:
        return pricing, False
    if not _cover_the_week_once(hours):
        return None
    dearest = dict(pricing)
    for key in _HOURLY_PRICES:
        stated = [entry[key] for entry in hours if key in entry]
        if not stated:
            continue
        rates = [_number(value) for value in (pricing.get(key), *stated)]
        if len(stated) != len(hours) or None in rates:
            return None
        dearest[key] = max(cast(list[float], rates))
    return dearest, True


def _prices_by_prompt_size(
    pricing: dict[str, Any],
) -> list[tuple[int, dict[str, Any]]] | None:
    """The `pricing.overrides` entries by prompt size, smallest first.

    An entry's conditions are its keys that the base `pricing` lacks. Entries
    for hours of the day only are skipped: `_at_dearest_hour` reads them. None
    when an entry cannot be read.
    """
    overrides = pricing.get("overrides")
    if overrides is None:
        return []
    if not isinstance(overrides, list) or not all(
        isinstance(entry, dict) for entry in overrides
    ):
        raise TypeError("pricing overrides is not a list of objects")
    sizes: dict[int, dict[str, Any]] = {}
    for entry in overrides:
        conditions = entry.keys() - pricing.keys()
        if conditions and conditions <= _TIME_CONDITIONS:
            continue
        size = entry.get("min_prompt_tokens")
        if (
            conditions != {"min_prompt_tokens"}
            or not is_token_limit(size)
            or int(size) in sizes
        ):
            return None
        sizes[int(size)] = entry
    return sorted(sizes.items())


_WRITE_KEY = "cache_write_input_cost_per_million"


def _write_price_unreadable(prices: dict[str, Any]) -> bool:
    """A listed cache-write price that cannot bound a cost; `null` lists none."""
    listed = prices.get("input_cache_write")
    return listed is not None and _number(listed) is None


def _has_extra_fee(prices: dict[str, Any]) -> bool:
    return any(_number(prices.get(key, 0)) != 0 for key in _EXTRA_FEES)


def _token_rates(
    prices: dict[str, Any], *, adds_input: bool
) -> dict[str, float] | None:
    """A listing's per-token prices per million, when all can bound a cost.

    The cache-write rate is the listed one, and never below the input rate. With
    `adds_input` the listed one is storage alone, so the input rate is added.
    """
    prompt, completion = (_number(prices.get(key)) for key in ("prompt", "completion"))
    if (
        prompt is None
        or completion is None
        or _has_extra_fee(prices)
        or _write_price_unreadable(prices)
    ):
        return None
    listed = _number(prices.get("input_cache_write")) or 0
    written = prompt + listed if adds_input else max(listed, prompt)
    return {
        "input_cost_per_million": prompt * 1_000_000,
        "output_cost_per_million": completion * 1_000_000,
        _WRITE_KEY: written * 1_000_000,
    }


def _with_dearer_write_rates(
    model: dict[str, Any], pricing: dict[str, Any], *, adds_input: bool
) -> None:
    """Keep write rates only where one is above its input rate.

    A model with none is then priced and hashed as before.
    """
    base = _token_rates(pricing, adds_input=adds_input)
    if base is None:
        return
    tiers = model.get("pricing_tiers", [])
    rows = [base, *tiers]
    if any(row[_WRITE_KEY] > row["input_cost_per_million"] for row in rows):
        model[_WRITE_KEY] = base[_WRITE_KEY]
        return
    for tier in tiers:
        del tier[_WRITE_KEY]


def _prompt_size_tiers(
    pricing: dict[str, Any], *, adds_input: bool, by_hour: bool
) -> list[dict[str, Any]] | None:
    """`pricing_tiers` for the listed prices by prompt size.

    Empty when the listing states none, None when they cannot be read. A
    model priced by hour always has tiers, so that a cached rate saved on it
    does not apply and a refresh replaces them.
    """
    sizes = _prices_by_prompt_size(pricing)
    if sizes is None:
        return None
    if not (sizes or by_hour):
        return []
    rows = [_token_rates(pricing, adds_input=adds_input)]
    # A price key an entry leaves out keeps the base price.
    rows += [
        _token_rates({**pricing, **entry}, adds_input=adds_input) for _, entry in sizes
    ]
    tiers: list[dict[str, Any]] = []
    for index, rates in enumerate(rows):
        if rates is None or rows[0] is None:
            return None
        if by_hour:
            # A long prompt's rate is never below the dearest hour's.
            rates = {key: max(rate, rows[0][key]) for key, rate in rates.items()}
        limit = {"up_to_input_tokens": sizes[index][0]} if index < len(sizes) else {}
        # No cached rate is read: a long cached prompt costs the tier's input
        # rate, not a cached rate saved on the model.
        cached = (
            {"cached_input_cost_per_million": rates["input_cost_per_million"]}
            if index or by_hour
            else {}
        )
        tiers.append({**limit, **rates, **cached})
    return tiers


def _openrouter(source: dict[str, Any]) -> list[dict[str, Any]]:
    config = with_provider_defaults(source)
    query = {"output_modalities": source.get("output_modalities", "text")}
    if source.get("sort"):
        query["sort"] = source["sort"]
    if source.get("require_parameters"):
        query["supported_parameters"] = ",".join(source["require_parameters"])
    url = (
        config["base_url"].rstrip("/")
        + "/models?"
        + urllib.parse.urlencode(query, doseq=True)
    )
    payload = _get_json(url, config.get("api_key_env"), config.get("headers"))
    result = []
    for item in _listing_rows(payload, "data"):
        parameters = item.get("supported_parameters") or []
        # No price at all when the hours of the day cannot be read.
        pricing, by_hour = _at_dearest_hour(item.get("pricing") or {}) or ({}, False)
        prompt_price = _number(pricing.get("prompt"))
        completion_price = _number(pricing.get("completion"))
        if _has_extra_fee(pricing):
            prompt_price = completion_price = None
        adds_input = lists_write_storage_only(item["id"])
        tiers = _prompt_size_tiers(pricing, adds_input=adds_input, by_hour=by_hour)
        if tiers is None or _write_price_unreadable(pricing):
            prompt_price = completion_price = None
        architecture = item.get("architecture") or {}
        model = {
            "name": item.get("name", item["id"]),
            "provider": "openrouter",
            "model": item["id"],
            "created": item.get("created"),
            "context_length": item.get("context_length"),
            "capabilities": {
                "reasoning": "reasoning" in parameters,
                "structured_outputs": "structured_outputs" in parameters,
                "tools": "tools" in parameters,
                "input_modalities": architecture.get("input_modalities"),
                "output_modalities": architecture.get("output_modalities"),
                "supported_parameters": parameters,
                "temperature": "temperature" in parameters,
                "text_generation": "ready"
                if "text" in (architecture.get("output_modalities") or [])
                else None,
                "adapter": "openrouter_chat",
            },
            "capability_evidence": [{"source": "aggregator", "confidence": "high"}],
            "catalog_metadata": item,
        }
        if prompt_price is not None:
            model["input_cost_per_million"] = prompt_price * 1_000_000
        if completion_price is not None:
            model["output_cost_per_million"] = completion_price * 1_000_000
        if prompt_price is not None and completion_price is not None:
            model["pricing_metadata"] = {
                "source": "openrouter routed",
                "confidence": "authoritative",
                "as_of": clock.today_utc().isoformat(),
                "prompt_sizes": "all",
            }
            if tiers:
                model["pricing_tiers"] = tiers
            _with_dearer_write_rates(model, pricing, adds_input=adds_input)
        result.append(model)
    return result


def _xai(source: dict[str, Any]) -> list[dict[str, Any]]:
    config = with_provider_defaults(source)
    result = []
    for endpoint, output_type in (
        ("language-models", None),
        ("image-generation-models", "image"),
        ("video-generation-models", "video"),
    ):
        payload = _get_json(
            config["base_url"].rstrip("/") + f"/{endpoint}",
            config.get("api_key_env"),
            config.get("headers"),
        )
        for item in _listing_rows(payload, "models"):
            result.append(
                {
                    "name": item["id"],
                    "provider": "xai",
                    "model": item["id"],
                    "created": item.get("created"),
                    "capabilities": {
                        "input_modalities": item.get("input_modalities"),
                        "output_modalities": item.get("output_modalities")
                        or ([output_type] if output_type else None),
                        "fingerprint": item.get("fingerprint"),
                        "aliases": item.get("aliases", []),
                        "text_generation": "ready"
                        if "text" in (item.get("output_modalities") or [])
                        and not output_type
                        else None,
                        "adapter": "xai_chat",
                    },
                    "capability_evidence": [
                        {"source": "official", "confidence": "high"}
                    ],
                    "catalog_metadata": item,
                }
            )
    return result


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    # OpenRouter states -1 for a price that varies by route.
    return number if is_rate(number) else None


DISCOVERERS = {
    "openai": _openai_compatible_catalog,
    "openai_compatible": _openai_compatible_catalog,
    "xai": _xai,
    "anthropic": _anthropic,
    "gemini": _gemini,
    "openrouter": _openrouter,
    "deepseek": _openai_compatible_catalog,
    "qwen": _openai_compatible_catalog,
    "typesafe": _typesafe,
    "moonshot": _openai_compatible_catalog,
    "minimax": _openai_compatible_catalog,
    "mistral": _openai_compatible_catalog,
    "meta": _openai_compatible_catalog,
    "cohere": _cohere,
}


def _require_usable_source(source: dict[str, Any]) -> None:
    """Refuse a discovery source that cannot be read, without sending anything."""
    provider = source.get("provider")
    if provider not in DISCOVERERS:
        raise ValueError(f"catalog discovery is unsupported for provider {provider!r}")
    if "limit" not in source or int(source["limit"]) < 1:
        raise ValueError("every discovery source requires a positive 'limit'")
    defaults = PROVIDER_DEFAULTS.get(provider, {})
    if "base_url" not in defaults and not source.get("base_url"):
        raise ValueError(
            f"discovery source for provider {provider!r} requires base_url"
        )
    if fault := base_url_fault(source):
        raise ValueError(
            f"{provider} discovery has a base_url that cannot be used: {fault}"
        )
    key_env = with_provider_defaults(source).get("api_key_env")
    # Gemini needs a key even where the source turns the key variable off.
    if (key_env or provider == "gemini") and not credential_from_env(key_env):
        raise ValueError(f"environment variable {key_env!r} is not set")
    for setting in ("include", "exclude"):
        try:
            re.compile(source.get(setting) or "", re.IGNORECASE)
        except (re.error, OverflowError, RecursionError) as exc:
            raise ValueError(
                f"{provider} discovery has an invalid {setting} regex: {exc}"
            ) from None


def require_usable_sources(sources: list[dict[str, Any]]) -> None:
    """Refuse before any request: a refusal must not follow one to an earlier source."""
    for source in sources:
        _require_usable_source(source)


def _malformed(provider: str) -> ValueError:
    return ValueError(
        f"{provider} catalog listing is malformed: the response, its model "
        "list, a row, a model ID or another field is missing or has the wrong type"
    )


def _read_listing(source: dict[str, Any]) -> list[dict[str, Any]]:
    provider = source["provider"]
    try:
        models = DISCOVERERS[provider](source)
        if not all(isinstance(model["model"], str) for model in models):
            raise TypeError("a row ID is null or not a string")
    except (
        AttributeError,
        KeyError,
        TypeError,
        OverflowError,
        RecursionError,
        json.JSONDecodeError,
        UnicodeDecodeError,
    ) as exc:
        raise _malformed(provider) from exc
    return models


def discover_models(
    source: dict[str, Any], today: date | None = None
) -> list[dict[str, Any]]:
    """The listed rows of one source, priced on `today`."""
    today = today or clock.today_utc()
    _require_usable_source(source)
    models = _read_listing(source)
    for model in models:
        metadata = model.get("pricing_metadata") or {}
        if metadata.get("source") == "openrouter routed":
            metadata["as_of"] = today.isoformat()
    include = source.get("include")
    exclude = source.get("exclude")
    if include:
        models = [
            model
            for model in models
            if re.search(include, model["model"], re.IGNORECASE)
        ]
    if exclude:
        models = [
            model
            for model in models
            if not re.search(exclude, model["model"], re.IGNORECASE)
        ]
    if not source.get("sort") and any(
        model.get("created") is not None for model in models
    ):
        models.sort(key=lambda model: str(model.get("created") or ""), reverse=True)
    inherited: dict[str, Any] = {
        key: source[key]
        for key in (
            "base_url",
            "api_key_env",
            "headers",
            "api_version",
        )
        if key in source
    }
    models = models[: int(source["limit"])]
    # Pricing keys each kept row on its name, so it must be hashable.
    if any(isinstance(model.get("name"), (list, dict)) for model in models):
        raise _malformed(source["provider"])
    priced: list[dict[str, Any]] = resolve_pricing(
        [classify_catalog_model({**model, **inherited}) for model in models],
        {"today": today},
    )["models"]
    return priced


def _provider_of(model: dict[str, Any]) -> str:
    return str(model.get("provider", "openai_compatible"))


def duplicate_model_entry_error(models: list[Any]) -> str | None:
    """Name the first two entries sharing provider, model and name, if any.

    An entry's name defaults to its model ID and is compared exactly. Entries
    that are not objects (an unresolved alias) are skipped.
    """
    first: dict[tuple[str, str, str], int] = {}
    for index, model in enumerate(models):
        if not isinstance(model, dict) or "model" not in model:
            continue
        key = (
            _provider_of(model),
            str(model["model"]),
            str(model.get("name", model["model"])),
        )
        if key in first:
            return (
                f"models[{first[key]}] and models[{index}] share provider "
                f"{key[0]!r}, model {key[1]!r} and name {key[2]!r}; "
                "give each a distinct name"
            )
        first[key] = index
    return None


def model_name_suffix(model: dict[str, Any], models: list[dict[str, Any]]) -> str:
    """` (name)` when another entry of `models` shares this provider and model."""
    identity = (_provider_of(model), model["model"])
    shared = sum(
        1 for other in models if (_provider_of(other), other["model"]) == identity
    )
    return f" ({model.get('name', model['model'])})" if shared > 1 else ""


def model_label(model: dict[str, Any], models: list[dict[str, Any]]) -> str:
    """`provider:model`, plus ` (name)` when another entry shares that model."""
    return f"{_provider_of(model)}:{model['model']}{model_name_suffix(model, models)}"


def resolve_models(
    config: dict[str, Any],
    *,
    notes: list[dict[str, str]] | None = None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Resolve the planned entries; a skipped discovery row is appended to `notes`."""
    today = today or clock.today_utc()
    models = list(config.get("models", []))
    duplicate = duplicate_model_entry_error(models)
    if duplicate:
        raise ValueError(duplicate)
    kept: dict[tuple[str, str], dict[str, Any]] = {}
    for model in models:
        kept.setdefault((_provider_of(model), model["model"]), model)
    sources = config.get("discovery", [])
    require_usable_sources(sources)
    for source in sources:
        for row in discover_models(source, today):
            identity = (_provider_of(row), row["model"])
            if identity in kept:
                if notes is not None:
                    notes.append(_discovery_duplicate_note(identity, kept[identity]))
                continue
            kept[identity] = row
            models.append(row)
    resolved: list[dict[str, Any]] = resolve_pricing(
        _enrich_from_openrouter([classify_catalog_model(model) for model in models]),
        {"today": today},
    )["models"]
    # Checked once resolved: an owner price the snapshot replaces only warns.
    require_valid_prices(resolved)
    return resolved


def _discovery_duplicate_note(
    identity: tuple[str, str], keeper: dict[str, Any]
) -> dict[str, str]:
    return {
        "provider": identity[0],
        "model": identity[1],
        "code": "discovery_duplicate",
        "message": (
            "discovery returned a model that is already planned; skipped it and "
            f"kept the entry named {keeper.get('name', keeper['model'])!r}"
        ),
    }


def _with_router_capabilities(
    model: dict[str, Any], router: dict[str, Any], skipped: set[str]
) -> dict[str, Any]:
    """The model's capabilities, filled from the router's but for `skipped`."""
    return {
        **(model.get("capabilities") or {}),
        **{
            key: value
            for key, value in router.items()
            if value is not None and key not in skipped
        },
    }


def _enrich_from_openrouter(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Use OpenRouter modality metadata as labelled enrichment for direct models."""
    aliases = {"xai": "x-ai", "gemini": "google"}
    router_models = {
        tuple(str(item["model"]).split("/", 1)): item
        for item in models
        if item.get("provider") == "openrouter" and "/" in str(item["model"])
    }
    normalized_router_models = {
        (author, normalized_model_id(model_id)): item
        for (author, model_id), item in router_models.items()
    }
    enriched = []
    for model in models:
        provider = model.get("provider", "openai_compatible")
        author = aliases.get(provider, provider)
        candidate = router_models.get((author, str(model["model"])))
        match_source = "openrouter-exact"
        if candidate is None:
            candidate = normalized_router_models.get(
                (author, normalized_model_id(str(model["model"])))
            )
            match_source = "openrouter-normalized"
        if provider == "openrouter" or candidate is None:
            enriched.append(model)
            continue
        catalog_type = model.get("catalog_type")
        if (
            model.get("catalog_confidence") == "official"
            and catalog_type
            and catalog_type not in {"text-ready", "text-candidate", "text-chat"}
        ):
            enriched.append(model)
            continue
        router_capabilities = candidate.get("capabilities") or {}
        if catalog_type == "text-candidate":
            merged = dict(model)
            merged["capabilities"] = {
                **_with_router_capabilities(
                    model, router_capabilities, {"text_generation", "adapter"}
                ),
                "text_generation": "candidate",
            }
            merged["catalog_type"] = "text-candidate"
            merged["capability_evidence"] = [
                *(model.get("capability_evidence") or []),
                {"source": match_source, "confidence": "medium"},
            ]
            enriched.append(merged)
            continue
        if not router_capabilities.get("output_modalities"):
            enriched.append(model)
            continue
        skipped = {"adapter"}
        if model.get("catalog_confidence") == "official":
            skipped.add("text_generation")
        merged = dict(model)
        merged["capabilities"] = _with_router_capabilities(
            model, router_capabilities, skipped
        )
        merged = classify_catalog_model(
            {key: value for key, value in merged.items() if key != "catalog_type"}
        )
        merged["catalog_confidence"] = (
            "official"
            if model.get("catalog_confidence") == "official"
            else "aggregator"
        )
        merged["capability_evidence"] = [
            *(model.get("capability_evidence") or []),
            {"source": match_source, "confidence": "medium"},
        ]
        enriched.append(merged)
    return enriched


def normalized_model_id(model_id: str) -> str:
    """Normalize provider spelling variants without fuzzy family matching."""
    return re.sub(r"(?<=\d)[.-](?=\d)", "", model_id.casefold())
