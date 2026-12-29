from __future__ import annotations

import hashlib
import json
import urllib.parse
from collections.abc import Mapping
from datetime import date
from typing import Any, NamedTuple, TypeGuard, cast

from . import clock
from .model_data import (
    BUNDLED_PRICES,
    BUNDLED_REQUEST_LISTS,
    OVERLAY_SOURCE,
    RATE_KEYS,
    active,
    active_label,
    is_finite_number,
    is_rate,
    require_tier_limits,
)
from .providers import PROVIDER_DEFAULTS, bedrock_region
from .retirements import DEFAULT_MAX_AGE_DAYS, GEMINI_MODEL_REDIRECTS

# Standard synchronous API rates in USD per million tokens, read from
# `data/models.json`. Provider catalogs do not consistently return prices, so
# these public rates fill that gap. OpenRouter prices remain dynamic and take
# precedence when its catalog returns them.
PUBLIC_PRICING: dict[tuple[str, str], tuple[float, float, str]] = {
    key: (
        row["input_cost_per_million"],
        row["output_cost_per_million"],
        row["as_of"],
    )
    for key, row in BUNDLED_PRICES.items()
}

# Deployment types a bundled Foundry price covers, per model. Microsoft prices
# each type separately; a type not listed here has no bundled price.
FOUNDRY_PRICED_DEPLOYMENT_TYPES: dict[str, frozenset[str]] = {}
_FOUNDRY_HOSTS = (
    (".services.ai.azure.com", None),
    (".openai.azure.com", "/openai/v1"),
)

_DETAIL_FIELDS = (*RATE_KEYS[2:], "pricing_tiers")
PUBLIC_PRICING_SOURCES: dict[tuple[str, str], str] = {
    key: row["source_url"] for key, row in BUNDLED_PRICES.items()
}


def _change(row: dict[str, Any]) -> tuple[date, dict[str, Any]]:
    fields = {key: value for key, value in row["change"].items() if key != "from"}
    return date.fromisoformat(row["change"]["from"]), fields


def _details(row: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if key in _DETAIL_FIELDS}


# Known future standard rates do not refresh the source's review date.  Each
# change applies from its date; keys are row fields.
PUBLIC_PRICING_CHANGES = {
    key: _change(row) for key, row in BUNDLED_PRICES.items() if "change" in row
}
PUBLIC_PRICING_DETAILS: dict[tuple[str, str], dict[str, Any]] = {
    key: details for key, row in BUNDLED_PRICES.items() if (details := _details(row))
}


# Sources of a price the package or an overlay file supplied, not the owner's config.
_SNAPSHOT_SOURCES = ("official snapshot", OVERLAY_SOURCE)
_OWNER_PRICE_FIELDS = (*RATE_KEYS, "pricing_tiers")
PRICE_FIELDS = (*_OWNER_PRICE_FIELDS, "pricing_metadata")


class _Price(NamedTuple):
    """One public price row in effect, from the overlay or the bundle."""

    input: float
    output: float
    as_of: str
    details: dict[str, Any]
    change: tuple[date, dict[str, Any]] | None
    source_url: str
    source: str


def _public_price(key: tuple[str, str]) -> _Price | None:
    overlay = active()
    row = overlay.prices.get(key) if overlay else None
    if row is not None:
        return _Price(
            row["input_cost_per_million"],
            row["output_cost_per_million"],
            row["as_of"],
            _details(row),
            _change(row) if "change" in row else None,
            row["source_url"],
            OVERLAY_SOURCE,
        )
    if key not in PUBLIC_PRICING:
        return None
    return _Price(
        *PUBLIC_PRICING[key],
        PUBLIC_PRICING_DETAILS.get(key, {}),
        PUBLIC_PRICING_CHANGES.get(key),
        PUBLIC_PRICING_SOURCES[key],
        "official snapshot",
    )


def _rates_in_effect(
    public: _Price, today: date
) -> tuple[float, float, dict[str, Any]]:
    """A public row's input rate, output rate and details as of `today`."""
    input_price, output_price, details = public.input, public.output, public.details
    if public.change and today >= public.change[0]:
        changed = dict(public.change[1])
        input_price = changed.pop("input_cost_per_million", input_price)
        output_price = changed.pop("output_cost_per_million", output_price)
        details = {**details, **changed}
    return input_price, output_price, details


def has_public_price(key: tuple[str, str]) -> bool:
    """Whether the bundle or the active overlay prices this provider and model."""
    return _public_price(key) is not None


def _metadata(model: Mapping[str, Any]) -> Any:
    return model.get("pricing_metadata") or {}


def _price_source(model: Mapping[str, Any], default: str | None = None) -> Any:
    """Where the model's price came from, as `pricing_metadata` records it."""
    return _metadata(model).get("source", default)


def _without_prices(model: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in model.items() if key not in PRICE_FIELDS}


def _indexed_tier_rows(model: Mapping[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    """Each pricing tier that is a row, with its position in `pricing_tiers`."""
    tiers = model.get("pricing_tiers")
    return [
        (index, tier)
        for index, tier in enumerate(tiers if isinstance(tiers, list) else [])
        if isinstance(tier, dict)
    ]


def _tier_rows(model: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [tier for _index, tier in _indexed_tier_rows(model)]


def _pricing_tier(model: dict[str, Any], input_tokens: int) -> dict[str, Any]:
    for tier in _tier_rows(model):
        maximum = tier.get("up_to_input_tokens")
        if maximum is None or input_tokens <= int(maximum):
            return {**model, **tier}
    return model


def tier_ends(model: dict[str, Any], input_tokens: int) -> list[int]:
    """The limits `_pricing_tier` passes before the tier of `input_tokens`."""
    ends = []
    for tier in _tier_rows(model):
        # Stop where `_pricing_tier` does: later limits are never read.
        maximum = tier.get("up_to_input_tokens")
        if maximum is None or input_tokens <= int(maximum):
            break
        ends.append(int(maximum))
    return [end for end in ends if end > 0]


# The last point up to which a float holds every whole number; counts are summed
# and priced as floats.
_MAX_TOKEN_COUNT = 2**53


def valid_token_count(value: Any) -> TypeGuard[int | float]:
    """Usage evidence must be an integral number from 0 to `_MAX_TOKEN_COUNT`."""
    return (
        is_finite_number(value)
        and 0 <= value <= _MAX_TOKEN_COUNT
        and int(value) == value
    )


def unpriced_one_hour_writes(sample: dict[str, Any], model: dict[str, Any]) -> bool:
    """True when 1h writes would be billed at the bundled 5-minute write rate."""
    public = _public_price((str(model.get("provider")), str(model.get("model"))))
    return (
        sample.get("cache_write_1h") is True
        and public is not None
        and "cache_write_input_cost_per_million" in public.details
        and _price_source(model) in _SNAPSHOT_SOURCES
    )


def _valid_or_zero(value: Any) -> int:
    return int(value) if valid_token_count(value) else 0


# Google bills Gemini 4 cache writes from a date; an owner write rate counts as a
# surcharge only then. Stated apart from the rows' `change`, which a later data
# refresh folds into the base rate.
_GEMINI_4_WRITES = BUNDLED_REQUEST_LISTS["gemini_4_cache_writes"]
GEMINI_4_WRITES_BILLED_FROM = date.fromisoformat(_GEMINI_4_WRITES["billed_from"])


def sets_write_rate(model: dict[str, Any]) -> bool:
    """True when the row or any of its pricing tiers states a cache-write rate.

    A bundled row's null rate means unknown, so it states none.
    """
    bundled_null = (
        _price_source(model) in _SNAPSHOT_SOURCES
        and model.get("cache_write_input_cost_per_million") is None
    )
    return ("cache_write_input_cost_per_million" in model and not bundled_null) or any(
        "cache_write_input_cost_per_million" in tier for tier in _tier_rows(model)
    )


def lists_write_storage_only(model_id: str) -> bool:
    """Whether a catalog's write rate for this model is the storage price alone.

    OpenRouter charges a Gemini cache write as input plus storage.
    """
    return model_id.lstrip("~").startswith("google/gemini-")


def default_lifetime_write_rate(
    model: dict[str, Any], today: date | None = None
) -> bool:
    """Whether the price has a write rate read for the default cache lifetime only.

    True for a catalog price's rate, for any catalog price of a model whose writes
    add storage, and for a bundled or overlay row's own rate. An owner's rate is
    trusted, also one added to a row that states none.
    """
    source = _price_source(model)
    if source in _CATALOG_SOURCES:
        return sets_write_rate(model) or lists_write_storage_only(
            str(model.get("model"))
        )
    if source not in _SNAPSHOT_SOURCES:
        return False
    provider = str(model.get("provider", "openai_compatible"))
    public = _public_price(_price_key(provider, str(model.get("model"))))
    if public is None:
        return False
    details = _rates_in_effect(public, today or clock.today_utc())[2]
    # A `null` rate is published as unknown, so the row states none.
    return any(
        is_rate(row.get("cache_write_input_cost_per_million"))
        for row in (details, *_tier_rows(details))
    )


def bills_gemini_writes(model: dict[str, Any], today: date | None = None) -> bool:
    """Whether Google bills this model's cache writes, asked for or not."""
    return (
        model.get("provider") == "gemini"
        and (
            str(model.get("model", "")).startswith(_GEMINI_4_WRITES["prefix"])
            or model.get("model") in _GEMINI_4_WRITES["models"]
        )
        and (today or clock.today_utc()) >= GEMINI_4_WRITES_BILLED_FROM
    )


def is_bedrock_ergo(model: dict[str, Any]) -> bool:
    """Whether this is Amazon Ergo on Bedrock, which caches without being asked."""
    return (
        model.get("provider") == "bedrock"
        and "amazon.ergo-" in str(model.get("model")).lower()
    )


def _may_hold_ergo_writes(sample: dict[str, Any], model: dict[str, Any]) -> bool:
    """True when a bundled or overlay Ergo reply leaves its uncached input unsplit.

    Ergo writes to the cache unasked, so any of that input may be a write.
    """
    return (
        is_bedrock_ergo(model)
        and _price_source(model) in _SNAPSHOT_SOURCES
        and sample.get("cache_write_input_tokens") is None
        and valid_token_count(sample.get("input_tokens"))
        and sample["input_tokens"] > _valid_or_zero(sample.get("cached_input_tokens"))
    )


# OpenAI, OpenRouter and AWS state that GPT-5.6 and later cache no shorter prompt.
_SMALLEST_GPT_WRITE = 1024


def _prices_gpt_writes(model: dict[str, Any]) -> bool:
    """Whether the GPT write rule applies to this price; an owner's is trusted.

    A catalog listing read in full with no write rate states no write price.
    """
    source = _price_source(model)
    if source in _SNAPSHOT_SOURCES:
        return True
    return source in _CATALOG_SOURCES and (
        _metadata(model).get("prompt_sizes") != "all" or sets_write_rate(model)
    )


def _may_hold_gpt_writes(sample: dict[str, Any], model: dict[str, Any]) -> bool:
    """True when a GPT reply leaves its uncached input unsplit.

    The client marks a reply without a write count whose request could write.
    """
    tokens = sample.get("input_tokens")
    return (
        sample.get("possible_cache_write") is True
        and sample.get("cache_write_input_tokens") is None
        and _prices_gpt_writes(model)
        and valid_token_count(tokens)
        and int(cast(float, tokens))
        >= max(
            _SMALLEST_GPT_WRITE, _valid_or_zero(sample.get("cached_input_tokens")) + 1
        )
    )


def lacks_rate_for_possible_write(
    sample: dict[str, Any], entry: dict[str, Any]
) -> bool:
    """True when a reply's input may be a cache write its ledger price has no rate for."""
    saved = entry.get("pricing_metadata")
    metadata = saved if isinstance(saved, dict) else {}
    model = {**entry, "pricing_metadata": {**metadata, "source": entry.get("source")}}
    if not (
        _may_hold_ergo_writes(sample, model) or _may_hold_gpt_writes(sample, model)
    ):
        return False
    tier = _pricing_tier(model, int(sample["input_tokens"]))
    return is_rate(tier.get("input_cost_per_million")) and not is_rate(
        tier.get("cache_write_input_cost_per_million")
    )


def unreported_cache_writes(sample: dict[str, Any], model: dict[str, Any]) -> bool:
    """True when Gemini writes are surcharged but the response never reports them.

    An overlay price that states no write rate is surcharged too; an owner's own
    price without one is trusted.
    """
    return (
        bills_gemini_writes(model)
        and (sets_write_rate(model) or _price_source(model) == OVERLAY_SOURCE)
        and "cache_write_input_tokens" not in sample
        and valid_token_count(sample.get("input_tokens"))
        and sample["input_tokens"] > _valid_or_zero(sample.get("cached_input_tokens"))
    )


# Alibaba writes no shorter prompt to the cache.
_SMALLEST_QWEN_WRITE = 1024


def unreported_requested_writes(sample: dict[str, Any], model: dict[str, Any]) -> bool:
    """True when a write was asked for, may cost extra and has no reported count."""
    tokens = sample.get("input_tokens")
    if (
        sample.get("unreported_cache_write") is not True
        or not valid_token_count(tokens)
        or int(cast(float, tokens))
        < max(
            _SMALLEST_QWEN_WRITE, _valid_or_zero(sample.get("cached_input_tokens")) + 1
        )
    ):
        return False
    tier = _pricing_tier(model, int(cast(float, tokens)))
    read = tier.get("input_cost_per_million")
    write = tier.get("cache_write_input_cost_per_million")
    # Without an input rate the price is missing for that reason alone.
    if not is_rate(read):
        return False
    if is_rate(write):
        return cast(float, write) > cast(float, read)
    # A listing read in full states no dearer write price.
    return not (
        _price_source(model) in _CATALOG_SOURCES
        and _metadata(model).get("prompt_sizes") == "all"
    )


ANTHROPIC_US_INFERENCE_MULTIPLIER = 1.1

# The smallest prompt size above which a listing states a dearer price.
_UNREAD_PROMPT_SIZES_ABOVE = 32_000


def prompt_sizes_unread(model: Mapping[str, Any]) -> bool:
    """Whether a saved catalog price does not say what long prompts cost."""
    return (
        _price_source(model) in _CATALOG_SOURCES
        and _metadata(model).get("prompt_sizes") != "all"
        and not model.get("pricing_tiers")
    )


# Authors whose models can bill cache writes above input.
DEARER_WRITE_AUTHORS = ("openai", "anthropic", "qwen")


def _saved_storage_rate_only(model: Mapping[str, Any]) -> bool:
    """Whether a catalog price holds a write rate that can only be the storage price.

    Such a rate is below its input rate, as one copied from the listing is.
    """
    if _price_source(model) not in _CATALOG_SOURCES or not lists_write_storage_only(
        str(model.get("model"))
    ):
        return False
    key = "cache_write_input_cost_per_million"
    # Only rows that state a write rate: a tier without one takes the model's.
    rows = [model, *({**model, **tier} for tier in _tier_rows(model) if key in tier)]
    return any(
        is_rate(row.get(key))
        and is_rate(row.get("input_cost_per_million"))
        and row[key] < row["input_cost_per_million"]
        for row in rows
    )


def cache_writes_unread(model: Mapping[str, Any]) -> bool:
    """Whether a saved catalog price does not say what cache writes cost."""
    model_id = str(model.get("model"))
    author = model_id.split("/")[0].lstrip("~")
    return _saved_storage_rate_only(model) or (
        _price_source(model) in _CATALOG_SOURCES
        and _metadata(model).get("prompt_sizes") != "all"
        and (author in DEARER_WRITE_AUTHORS or lists_write_storage_only(model_id))
        and not sets_write_rate(dict(model))
    )


# OpenRouter models priced by hour of day on 2026-12-27. A price saved for one
# before its hours were read may be the cheap one.
_TIME_PRICED_2026_12_27 = frozenset(
    (
        "minimax/minimax-m3.1-flash",
        "deepseek/deepseek-v4.1-flash-1214",
        "~deepseek/deepseek-flash-latest",
    )
)


def hours_unread(model: Mapping[str, Any]) -> bool:
    """Whether a saved catalog price may be that of a cheaper hour of the day."""
    return (
        _price_source(model) in _CATALOG_SOURCES
        and _metadata(model).get("prompt_sizes") != "all"
        and model.get("model") in _TIME_PRICED_2026_12_27
    )


def _above_listed_size(model: dict[str, Any], input_tokens: int) -> bool:
    """Whether a tier read from a listing, above its first size, prices the call."""
    return (
        _price_source(model) in _CATALOG_SOURCES
        and _metadata(model).get("prompt_sizes") == "all"
        and bool(tier_ends(model, input_tokens))
    )


def _inference_geo_multiplier(
    sample: dict[str, Any], model: dict[str, Any]
) -> float | None:
    """Official-snapshot Anthropic multiplier for the route; None = unknown."""
    geo = sample.get("inference_geo")
    if (
        model.get("provider") != "anthropic"
        or _price_source(model) not in _SNAPSHOT_SOURCES
        or geo in (None, "global")
    ):
        return 1.0
    return ANTHROPIC_US_INFERENCE_MULTIPLIER if geo == "us" else None


def inference_geo_unpriced(geo: str, model: dict[str, Any]) -> bool:
    """Whether the price has no multiplier for this `inference_geo`."""
    return _inference_geo_multiplier({"inference_geo": geo}, model) is None


def sample_cost_evidence(
    sample: dict[str, Any], model: dict[str, Any]
) -> tuple[float | None, bool, bool]:
    """Return cost, missing/invalid usage, and missing price flags."""
    input_tokens = sample.get("input_tokens")
    output_tokens = sample.get("output_tokens")
    cached_tokens = sample.get("cached_input_tokens")
    written_tokens = sample.get("cache_write_input_tokens")
    missing_usage = not all(valid_token_count(v) for v in (input_tokens, output_tokens))
    if cached_tokens is not None and not valid_token_count(cached_tokens):
        missing_usage = True
    if written_tokens is not None and not valid_token_count(written_tokens):
        missing_usage = True
    if (
        valid_token_count(input_tokens)
        and not missing_usage
        and int(cached_tokens or 0) + int(written_tokens or 0) > int(input_tokens)
    ):
        missing_usage = True
    tier = (
        _pricing_tier(model, int(input_tokens))
        if valid_token_count(input_tokens)
        else model
    )
    input_price = tier.get("input_cost_per_million")
    output_price = tier.get("output_cost_per_million")
    cached_price = tier.get("cached_input_cost_per_million", input_price)
    write_price = (
        None
        if _saved_storage_rate_only(model)
        else tier.get("cache_write_input_cost_per_million")
    )
    # A write rate saved on the model is for short prompts; above a listed size
    # a written token costs no less than an ordinary one.
    if (
        is_rate(write_price)
        and is_rate(input_price)
        and valid_token_count(input_tokens)
        and _above_listed_size(model, int(input_tokens))
    ):
        write_price = max(cast(float, write_price), cast(float, input_price))
    if _may_hold_ergo_writes(sample, model) or _may_hold_gpt_writes(sample, model):
        input_price = (
            max(cast(float, input_price), cast(float, write_price))
            if is_rate(input_price) and is_rate(write_price)
            else None
        )
    required_prices = [input_price, output_price]
    if cached_tokens and valid_token_count(cached_tokens):
        required_prices.append(cached_price)
    if written_tokens and valid_token_count(written_tokens):
        required_prices.append(write_price)
    # The bundled write rate is the 5-minute one; an owner rate is trusted.
    multiplier = _inference_geo_multiplier(sample, model)
    missing_price = (
        multiplier is None
        or sample.get("unpriced_tier") is True
        or sample.get("unpriced_hosted_tool") is True
        or sample.get("unpriced_cache_lifetime") is True
        or unpriced_one_hour_writes(sample, model)
        or hours_unread(model)
        or unreported_cache_writes(sample, model)
        or unreported_requested_writes(sample, model)
        or (
            valid_token_count(input_tokens)
            and input_tokens > _UNREAD_PROMPT_SIZES_ABOVE
            and prompt_sizes_unread(model)
        )
        or any(not is_rate(value) for value in required_prices)
    )
    if missing_usage or missing_price:
        return None, missing_usage, missing_price
    input_tokens = cast(int | float, input_tokens)
    output_tokens = cast(int | float, output_tokens)
    input_price = cast(int | float, input_price)
    output_price = cast(int | float, output_price)
    cached_price = cast(int | float, cached_price)
    write_price = cast(int | float, write_price)
    cached_input = int(cached_tokens or 0)
    written_input = int(written_tokens or 0)
    cost = (
        (int(input_tokens) - cached_input - written_input) * float(input_price)
        + (cached_input * float(cached_price) if cached_input else 0)
        + (written_input * float(write_price) if written_input else 0)
        + int(output_tokens) * float(output_price)
    ) / 1_000_000
    return cost * cast(float, multiplier), False, False


def estimate_sample_cost(sample: dict[str, Any], model: dict[str, Any]) -> float | None:
    """Estimate one request using its cache hits and applicable input tier."""
    return sample_cost_evidence(sample, model)[0]


def _foundry_price_applies(model: dict[str, Any]) -> bool:
    """A Foundry price holds only on an Azure host and a priced deployment type."""
    parsed = urllib.parse.urlsplit(str(model.get("base_url") or ""))
    try:
        explicit_port = parsed.port
    except ValueError:
        return False
    host = parsed.hostname or ""
    path = parsed.path.rstrip("/")
    on_azure = (
        parsed.scheme == "https"
        and "@" not in parsed.netloc
        and explicit_port is None
        and path.endswith("/openai/v1")
        and any(
            host.endswith(suffix)
            and host.count(".") == suffix.count(".")
            and (exact is None or path == exact)
            for suffix, exact in _FOUNDRY_HOSTS
        )
    )
    return on_azure and model.get("deployment_type") in (
        FOUNDRY_PRICED_DEPLOYMENT_TYPES.get(model["model"].lower(), frozenset())
    )


def _route_voids_public_price(provider: str, model: dict[str, Any]) -> bool:
    """Whether the route is not the one the bundled public price was read for."""
    if provider == "bedrock":
        # A bedrock row is keyed by profile ID, so only the host needs the gate.
        return bedrock_region(model.get("base_url")) is None
    if provider == "foundry":
        return not _foundry_price_applies(model)
    if provider not in PROVIDER_DEFAULTS:
        return False
    public_url = PROVIDER_DEFAULTS[provider]["base_url"]
    return str(model.get("base_url", public_url)).rstrip("/") != public_url


def _price_key(provider: str, model: str) -> tuple[str, str]:
    """The key a public price row is looked up by."""
    # Foundry catalog IDs are written in mixed case; bundled rows are lower case.
    return provider, model.lower() if provider == "foundry" else model


def _has_explicit_rates(model: Mapping[str, Any]) -> bool:
    return (
        model.get("input_cost_per_million") is not None
        and model.get("output_cost_per_million") is not None
    )


def apply_public_pricing(
    model: dict[str, Any], today: date | None = None
) -> dict[str, Any]:
    if _has_explicit_rates(model):
        if _metadata(model) and _price_source(model) not in _SNAPSHOT_SOURCES:
            return model
        # A prior pricing-refresh --write may have persisted an older bundled
        # snapshot.  Reapply the package snapshot so upgrading the package is
        # sufficient to refresh direct-provider prices.
        if _price_source(model) not in _SNAPSHOT_SOURCES:
            return {**model, "pricing_metadata": {"source": "user override"}}
    provider = model.get("provider", "openai_compatible")
    if provider == "foundry" and not isinstance(model["model"], str):
        raise ValueError(f"'model' must be a string, got {model['model']!r}")
    key = _price_key(provider, model["model"])
    public = _public_price(key)
    if public is not None and _route_voids_public_price(key[0], model):
        return {**_without_prices(model), "pricing_metadata": {"source": "unknown"}}
    if public is None:
        if key[0] == "gemini" and key[1] in GEMINI_MODEL_REDIRECTS:
            # Clear persisted package rates, while the override guard above
            # preserves an owner's explicitly reviewed effective-route price.
            return {**_without_prices(model), "pricing_metadata": {"source": "unknown"}}
        return model
    input_price, output_price, details = _rates_in_effect(
        public, today or clock.today_utc()
    )
    # An overlay row and a bundled row replace each other whole, so no rate
    # persisted from one may fill a gap in the other. A row priced again by the
    # same layer keeps its rates, so pricing twice equals pricing once.
    persisted = _price_source(model)
    crosses_layers = persisted in _SNAPSHOT_SOURCES and persisted != public.source
    base = (
        _without_prices(model)
        if crosses_layers
        else {key: value for key, value in model.items() if key != "pricing_tiers"}
    )
    return {
        **base,
        "input_cost_per_million": input_price,
        "output_cost_per_million": output_price,
        **details,
        "pricing_metadata": {
            "source": public.source,
            "confidence": "user" if public.source == OVERLAY_SOURCE else "official",
            "as_of": public.as_of,
            "source_url": public.source_url,
        },
    }


def _ignored_owner_field(field: str, owner: Any, applied: Any) -> str:
    """Name the field; show values only when they are plain finite numbers."""
    if field == "pricing_tiers" or not is_finite_number(owner):
        return f"owner {field} ignored"
    return f"owner {field} {owner} ignored (applied {applied})"


def _ignored_price_fields(
    model: Mapping[str, Any], applied: Mapping[str, Any]
) -> list[str]:
    """The price fields `model` sets that `applied` drops or changes."""
    return [
        field
        for field in _OWNER_PRICE_FIELDS
        if model.get(field) is not None and model[field] != applied.get(field)
    ]


def drops_owner_price(model: Mapping[str, Any], priced: Mapping[str, Any]) -> bool:
    """Whether saving `priced` over `model` would lose an owner price field.

    Under a package label every owner field is lost, also one `priced` keeps:
    a later snapshot takes it for its own. A catalog replacement does not
    count: it is listed as a price change.
    """
    source = _price_source(priced)
    if _price_source(model) in (*_CATALOG_SOURCES, *_SNAPSHOT_SOURCES):
        return False
    if source in _CATALOG_SOURCES:
        return False
    if source in _SNAPSHOT_SOURCES:
        return any(model.get(field) is not None for field in _OWNER_PRICE_FIELDS)
    return bool(_ignored_price_fields(model, priced))


def _entry_key(model: dict[str, Any]) -> tuple[str, str, str]:
    """The identity of one planned entry: provider, model and name."""
    return (
        model.get("provider", "openai_compatible"),
        model["model"],
        model.get("name", model["model"]),
    )


def owner_price_warnings(
    config_models: list[dict[str, Any]], resolved_models: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Warn when an owner price lost to the official snapshot.

    An owner price applies only with both input and output prices; any
    other owner price field the snapshot replaces is ignored, and this names
    it, including owner pricing_tiers on a row whose bundled price has none.
    An owner cache write rate is the exception: it applies where the
    bundled row has no write rate, so it is not warned about. A row that
    marks the write rate unknown (null) replaces it and is warned about.
    """
    resolved = {_entry_key(m): m for m in resolved_models}
    warnings: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for model in config_models:
        key = _entry_key(model)
        if key in seen:
            continue
        seen.add(key)
        if _has_explicit_rates(model):
            continue
        applied = resolved.get(key) or {}
        source = _price_source(applied)
        if source not in _SNAPSHOT_SOURCES:
            continue
        ignored = [
            _ignored_owner_field(field, model[field], applied.get(field))
            for field in _ignored_price_fields(model, applied)
        ]
        if ignored:
            warnings.append(
                {
                    "model": key[1],
                    "name": key[2],
                    "provider": key[0],
                    "severity": "warning",
                    "code": "owner_price_ignored",
                    "message": (
                        "; ".join(ignored)
                        + ": an owner price needs input_cost_per_million and "
                        "output_cost_per_million together"
                    ),
                    "source": source,
                    "as_of": _metadata(applied).get("as_of"),
                }
            )
    return warnings


def pricing_freshness_report(
    models: list[dict[str, Any]],
    today: date | None = None,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    enforce_override_freshness: bool = False,
) -> dict[str, Any]:
    current = today or clock.today_utc()
    warnings = []
    for model in models:
        classification = _classify_pricing(
            model, current, max_age_days, enforce_override_freshness
        )
        if classification["warning"] is not None:
            warnings.append(classification["warning"])
    return {"ok": not warnings, "warnings": warnings}


def annotate_coverage(report: dict[str, Any], today: date) -> dict[str, Any]:
    """A copy of a coverage report that says where each price came from.

    Printed output only: the age changes daily, so it never enters a plan.
    """
    layers = {"official snapshot": "bundled", OVERLAY_SOURCE: "overlay"}
    entries = []
    for entry in report["models"]:
        layer = layers.get(entry["source"])
        age = None
        if layer and entry["as_of"]:
            age = (today - date.fromisoformat(entry["as_of"])).days
        entries.append({**entry, "data_source": layer, "data_age_days": age})
    return {**report, "models": entries, "models_data": active_label()}


# The words `price_layer` answers with; an attestation record holds no other.
PRICE_LAYERS = ("bundled", "overlay", "catalog", "owner")


def price_layer(entry: Mapping[str, Any]) -> str | None:
    """Which of `PRICE_LAYERS` priced a ledger row, or None when none can be named.

    Never the row's own `source` text, which an owner's config may write.
    """
    if not _has_usable_pricing(entry):
        return None
    source = entry.get("source")
    if source == "official snapshot":
        # A config can write this label on a model the bundle does not price.
        key = _price_key(entry["provider"], entry["model"])
        return "bundled" if key in PUBLIC_PRICING else None
    if source == OVERLAY_SOURCE:
        return "overlay"
    # Tiers beside `prompt_sizes` came from the catalog. Others apply before its
    # rates, so the route reads "owner" even if calls above the last tier's limit
    # pay the catalog rate.
    metadata = entry.get("pricing_metadata")
    read = isinstance(metadata, dict) and metadata.get("prompt_sizes") == "all"
    if source in _CATALOG_SOURCES and (read or not entry.get("pricing_tiers")):
        return "catalog"
    return "owner"


def pricing_coverage_report(
    models: list[dict[str, Any]],
    today: date | None = None,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    require_current_pricing: bool = False,
) -> dict[str, Any]:
    """Describe price coverage for every selected billable model or route."""
    current = today or clock.today_utc()
    entries: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for model in models:
        classification = _classify_pricing(
            model, current, max_age_days, require_current_pricing
        )
        entries.append(classification["entry"])
        if classification["warning"] is not None:
            warnings.append(classification["warning"])
    entries.sort(key=lambda entry: (entry["provider"], entry["model"]))
    billable_entries = [entry for entry in entries if not entry.get("pricing_exempt")]
    blocking_statuses = {"stale", "unknown"}
    ok = not any(entry["status"] in blocking_statuses for entry in billable_entries)
    enforcement_ok = ok and (
        not require_current_pricing
        or not any(entry["status"] == "undated" for entry in billable_entries)
    )
    return {
        "ok": ok,
        "enforcement_ok": enforcement_ok,
        "summary": {
            "selected": len(entries),
            "billable": len(billable_entries),
            "exempt": len(entries) - len(billable_entries),
            "priced": sum(entry["status"] == "priced" for entry in billable_entries),
            "undated": sum(entry["status"] == "undated" for entry in billable_entries),
            "stale": sum(entry["status"] == "stale" for entry in billable_entries),
            "unknown": sum(entry["status"] == "unknown" for entry in billable_entries),
        },
        "models": entries,
        "warnings": warnings,
    }


def pricing_check_passes(report: dict[str, Any], strict: bool) -> bool:
    """The `--pricing-check` exit: a stale bundled or overlay price only warns.

    `strict` is `--require-fresh-data` or `require_current_pricing`.
    """
    if strict:
        return bool(report["enforcement_ok"])
    return not any(
        entry["status"] == "unknown"
        or (entry["status"] == "stale" and entry["source"] not in _SNAPSHOT_SOURCES)
        for entry in report["models"]
        if not entry.get("pricing_exempt")
    )


def _coverage_entry(model: dict[str, Any]) -> dict[str, Any]:
    name = model["model"]
    metadata = _metadata(model)
    return {
        "provider": model.get("provider", "openai_compatible"),
        "model": name,
        "name": model.get("name", name),
        "status": "priced",
        "source": _price_source(model, "unknown"),
        "source_url": metadata.get("source_url"),
        "as_of": metadata.get("as_of"),
        "remediation": None,
    }


def _review_date_problem(
    entry: dict[str, Any], current: date, enforce_override_freshness: bool
) -> dict[str, Any] | None:
    """The problem with a price's review date itself, whatever its age."""
    as_of = entry["as_of"]
    if not as_of:
        return _pricing_problem(
            entry,
            "undated",
            "missing_as_of",
            "pricing source has no as-of date",
            "add a reviewed ISO-8601 as-of date to the pricing metadata",
        )
    try:
        as_of_date = date.fromisoformat(as_of)
    except (TypeError, ValueError):
        return _pricing_problem(
            entry,
            "undated",
            "invalid_as_of",
            "pricing source has an invalid as-of date",
            "replace the pricing metadata as-of date with a valid ISO-8601 date",
        )
    if enforce_override_freshness and as_of_date > current:
        return _pricing_problem(
            entry,
            "undated",
            "future_as_of",
            "pricing review date is in the future",
            "review the price and record the actual review date",
        )
    return None


def _stale_remediation(source: Any, provider: str) -> str:
    overlay = active()
    if source == OVERLAY_SOURCE and overlay:
        return f"review the price in {overlay.label} and set a newer as_of"
    refreshable = source in _CATALOG_SOURCES or source in _SNAPSHOT_SOURCES
    if source == "user override" or (provider == "openrouter" and not refreshable):
        return "refresh the reviewed user override or set a newer as-of date"
    if provider == "openrouter":
        return "refresh the OpenRouter catalog price"
    return "upgrade llm-preflight for a refreshed official snapshot or add a reviewed price override"


def _stale_problem(
    entry: dict[str, Any],
    current: date,
    max_age_days: int,
    enforce_override_freshness: bool,
) -> dict[str, Any] | None:
    """The problem with a dated price that is too old to use."""
    source = entry["source"]
    should_expire = enforce_override_freshness or source in {
        *_SNAPSHOT_SOURCES,
        *_CATALOG_SOURCES,
    }
    age_days = (current - date.fromisoformat(entry["as_of"])).days
    if not should_expire or age_days <= max_age_days:
        return None
    label = (
        "official pricing snapshot"
        if source == "official snapshot"
        else f"{source} pricing"
    )
    return _pricing_problem(
        entry,
        "stale",
        "stale_pricing",
        f"{label} is stale by {age_days} days",
        _stale_remediation(source, entry["provider"]),
    )


# What a saved catalog price can leave unsaid; the first that applies is reported.
_UNREAD_PRICES = (
    (
        hours_unread,
        "hours_unread",
        (
            "the saved price may be that of a cheaper hour of the day, so the cost "
            "is unknown"
        ),
    ),
    (
        cache_writes_unread,
        "cache_writes_unread",
        (
            "the saved price does not say what cache writes cost, so the cost "
            "before a run is unknown"
        ),
    ),
    (
        prompt_sizes_unread,
        "prompt_sizes_unread",
        (
            "the saved price does not say what long prompts cost, so the cost "
            f"above {_UNREAD_PROMPT_SIZES_ABOVE:,} input tokens is unknown"
        ),
    ),
)


def _unread_problem(
    model: dict[str, Any], entry: dict[str, Any]
) -> dict[str, Any] | None:
    for is_unread, code, message in _UNREAD_PRICES:
        if is_unread(model):
            return _pricing_problem(
                entry, "priced", code, message, "refresh the OpenRouter catalog price"
            )
    return None


def _classify_pricing(
    model: dict[str, Any],
    current: date,
    max_age_days: int,
    enforce_override_freshness: bool,
) -> dict[str, Any]:
    """Classify one model without joining warnings by non-unique model IDs."""
    entry = _coverage_entry(model)
    if entry["provider"] == "mock":
        entry["source"] = "mock fixture"
        entry["pricing_exempt"] = True
        return {"entry": entry, "warning": None}
    if not _has_usable_pricing(model):
        return _pricing_problem(
            entry,
            "unknown",
            "unknown_pricing",
            "pricing is unknown",
            _unknown_price_remediation(model),
        )
    problem = (
        _review_date_problem(entry, current, enforce_override_freshness)
        or _stale_problem(entry, current, max_age_days, enforce_override_freshness)
        or _unread_problem(model, entry)
    )
    return problem or {"entry": entry, "warning": None}


_BASE_RATE_KEYS = ("input_cost_per_million", "output_cost_per_million")


def _has_both_rates(row: Mapping[str, Any]) -> bool:
    return all(is_rate(row.get(key)) for key in _BASE_RATE_KEYS)


def _unpriced_above_last_tier(model: Mapping[str, Any]) -> bool:
    """Whether the last tier has a limit and no own rates price larger calls."""
    tiers = _tier_rows(model)
    return (
        bool(tiers)
        and tiers[-1].get("up_to_input_tokens") is not None
        and not _has_both_rates(model)
    )


def _has_usable_pricing(model: Mapping[str, Any]) -> bool:
    """Return whether every input size a call can have has a price."""
    rows: list[Mapping[str, Any]] = [{**model, **tier} for tier in _tier_rows(model)]
    return not _unpriced_above_last_tier(model) and all(
        _has_both_rates(row) for row in rows or [model]
    )


def _null_tier_remediation(
    model: Mapping[str, Any], tiers: list[dict[str, Any]], nulls: list[set[str]]
) -> str:
    """Advice for tiers whose null rates override the model's own."""
    advice = (
        "replace each null input_cost_per_million and output_cost_per_million "
        "in pricing_tiers with a rate"
    )
    filled = {
        **model,
        "pricing_tiers": [
            {**tier, **dict.fromkeys(keys, 0)}
            for tier, keys in zip(tiers, nulls, strict=True)
        ],
    }
    if _has_usable_pricing(filled):
        return advice
    return f"{advice}; then {_unknown_price_remediation(filled)}"


def _unknown_price_remediation(model: Mapping[str, Any]) -> str:
    """Say what to change so that every input size has a price."""
    tiers = _tier_rows(model)
    # A null tier rate overrides the model's own rate, so it needs its own value.
    nulls = [
        {key for key in _BASE_RATE_KEYS if key in tier and tier[key] is None}
        for tier in tiers
    ]
    if any(nulls):
        return _null_tier_remediation(model, tiers, nulls)
    # An open range comes first: a catalog refresh never prices a `user override` row.
    if _unpriced_above_last_tier(model):
        advice = "set input_cost_per_million and output_cost_per_million"
        # Without its limit the model stays unknown if a tier still lacks a rate.
        if all(_has_both_rates({**model, **tier}) for tier in tiers):
            return f"{advice}, or remove the last limit"
        return advice
    if model.get("provider") == "openrouter":
        if _price_source(model) == "user override":
            return "set input_cost_per_million and output_cost_per_million"
        return "refresh the OpenRouter catalog price"
    return (
        "add a reviewed direct-provider price override or update the official snapshot"
    )


def require_valid_prices(models: list[dict[str, Any]]) -> None:
    """Refuse a price or tier limit in use that cannot bound the cost."""
    for model in models:
        rows = [("", model)] + [
            (f"pricing_tiers[{index}].", tier)
            for index, tier in _indexed_tier_rows(model)
        ]
        for where, row in rows:
            for key in RATE_KEYS:
                # The value is not shown: a key may have been pasted there.
                if row.get(key) is not None and not is_rate(row[key]):
                    raise ValueError(
                        f"model {model['model']!r}: {where}{key} must be a "
                        "finite number of zero or more"
                    )
        require_tier_limits(model.get("pricing_tiers"), f"model {model['model']!r}: ")


def _pricing_problem(
    entry: dict[str, Any], status: str, code: str, message: str, remediation: str
) -> dict[str, Any]:
    entry["status"] = status
    entry["remediation"] = remediation
    return {
        "entry": entry,
        "warning": {
            "model": entry["model"],
            "provider": entry["provider"],
            "severity": "warning",
            "code": code,
            "message": message,
            "source": entry["source"],
            "as_of": entry["as_of"],
        },
    }


# Price sources a catalog wrote, so a later catalog may take the price back.
_CATALOG_SOURCES = ("live catalog", "openrouter routed")


def apply_live_catalog_pricing(
    models: list[dict[str, Any]],
    catalog: list[dict[str, Any]],
    today: date | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply authoritative catalog prices without replacing owner prices."""
    resolution = resolve_pricing(models, {"catalog": catalog, "today": today})
    return resolution["models"], resolution["changes"]


class _Quote(NamedTuple):
    """The parts of a price a catalog refresh reports as changed."""

    rates: tuple[Any, Any]
    tiers: Any
    write: Any = None


def _quoted_rates(model: Mapping[str, Any]) -> tuple[Any, Any]:
    return model.get("input_cost_per_million"), model.get("output_cost_per_million")


def _price_change(key: tuple[Any, Any], old: _Quote, new: _Quote) -> dict[str, Any]:
    change = {
        "provider": key[0],
        "model": key[1],
        "before": old.rates,
        "after": new.rates,
    }
    if old.tiers != new.tiers:
        change["pricing_tiers"] = {"before": old.tiers, "after": new.tiers}
    if old.write != new.write:
        change["cache_write_input_cost_per_million"] = {
            "before": old.write,
            "after": new.write,
        }
    return change


def _apply_listed_price(
    model: dict[str, Any], live: dict[str, Any], stamp: dict[str, Any]
) -> tuple[dict[str, Any], _Quote, _Quote]:
    """`model` at the catalog's price `live`, with the old and new quotes.

    `stamp` is the metadata that dates this refresh.
    """
    item = dict(model)
    rates = (live["input_cost_per_million"], live["output_cost_per_million"])
    item.update(input_cost_per_million=rates[0], output_cost_per_million=rates[1])
    # Tiers apply before the rates above, so they change with them.
    old_tiers = item.pop("pricing_tiers", None) or None
    new_tiers = live.get("pricing_tiers") or None
    if new_tiers:
        item["pricing_tiers"] = new_tiers
    # A listing without a write rate keeps the saved one, never below the new
    # input rate.
    old_write = item.get("cache_write_input_cost_per_million")
    new_write = live.get("cache_write_input_cost_per_million", old_write)
    if is_rate(new_write):
        new_write = max(new_write, rates[0])
        item["cache_write_input_cost_per_million"] = new_write
    sizes = _metadata(live).get("prompt_sizes")
    item["pricing_metadata"] = {**stamp, **({"prompt_sizes": sizes} if sizes else {})}
    return (
        item,
        _Quote(_quoted_rates(model), old_tiers, old_write),
        _Quote(rates, new_tiers, new_write),
    )


def _is_owner_price(model: Mapping[str, Any]) -> bool:
    """Whether the price is the owner's, which a catalog refresh keeps."""
    source = _price_source(model)
    if source == "user override":
        return True
    priced = _has_explicit_rates(model) or _has_usable_pricing(model)
    return priced and source not in (*_CATALOG_SOURCES, *_SNAPSHOT_SOURCES)


def _refresh_from_catalog(
    model: dict[str, Any],
    live: dict[str, Any] | None,
    listed: bool,
    stamp: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """`model` as the catalog leaves it, and the change to report, if any."""
    key = (model.get("provider", "openai_compatible"), model.get("model"))
    source = _price_source(model)
    if live is not None and not _is_owner_price(model):
        item, old, new = _apply_listed_price(model, live, stamp)
        changed = (
            old.rates != new.rates
            or old.tiers != new.tiers
            or old.write != new.write
            or source != "live catalog"
        )
        return item, _price_change(key, old, new) if changed else None
    if live is None and listed and source in _CATALOG_SOURCES:
        item = {**_without_prices(model), "pricing_metadata": {"source": "unknown"}}
        old = _Quote(_quoted_rates(model), model.get("pricing_tiers") or None)
        return item, _price_change(key, old, _Quote((None, None), None))
    return dict(model), None


def _ledger_entry(model: dict[str, Any]) -> dict[str, Any]:
    metadata = _metadata(model)
    return {
        "provider": model.get("provider", "openai_compatible"),
        "model": model["model"],
        "input_cost_per_million": model.get("input_cost_per_million"),
        "output_cost_per_million": model.get("output_cost_per_million"),
        "source": _price_source(model, "unknown"),
        "as_of": metadata.get("as_of"),
        "refreshed_at": metadata.get("refreshed_at"),
        "source_url": metadata.get("source_url"),
        # The price fields the columns above do not already carry.
        **{key: model[key] for key in PRICE_FIELDS[2:] if key in model},
    }


def _fingerprint(ledger: list[dict[str, Any]]) -> str:
    return hashlib.sha256(
        json.dumps(ledger, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def resolve_pricing(
    models: list[dict[str, Any]], policy: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Resolve every model through one deterministic pricing ledger.

    Callers use the returned models for both planning and result costing, and
    persist the ledger fingerprint beside their result.  ``catalog`` is an
    optional authoritative refresh input; owner prices always win.
    """
    policy = policy or {}
    today = policy.get("today") or clock.today_utc()
    refreshed_at = policy.get("refreshed_at") or clock.now_utc().isoformat()
    source_url = policy.get("source_url")
    catalog = policy.get("catalog", [])
    stamp = {
        "source": "live catalog",
        "confidence": "live",
        "as_of": today.isoformat(),
        "refreshed_at": refreshed_at,
        **({"source_url": source_url} if source_url else {}),
    }
    listed = {(item.get("provider"), item.get("model")) for item in catalog}
    prices = {
        (item.get("provider"), item.get("model")): item
        for item in catalog
        if _has_explicit_rates(item)
    }
    updated: list[dict[str, Any]] = []
    changes: list[dict[str, Any]] = []
    for model in models:
        key = (model.get("provider", "openai_compatible"), model.get("model"))
        item, change = _refresh_from_catalog(
            model, prices.get(key), key in listed, stamp
        )
        if change is not None:
            changes.append(change)
        updated.append(apply_public_pricing(item, today))
    ledger = [_ledger_entry(model) for model in updated]
    ledger.sort(key=lambda entry: (str(entry["provider"]), str(entry["model"])))
    return {
        "models": updated,
        "ledger": ledger,
        "fingerprint": _fingerprint(ledger),
        "refreshed_at": refreshed_at if catalog else None,
        "changes": changes,
    }
