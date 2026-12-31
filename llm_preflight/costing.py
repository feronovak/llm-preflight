"""Token, tier and cache accounting for an individual request."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any, TypeGuard, cast

from . import clock
from .model_data import (
    BUNDLED_REQUEST_LISTS,
    OVERLAY_SOURCE,
    is_finite_number,
    is_rate,
)
from .price_sources import (
    CATALOG_SOURCES,
    SNAPSHOT_SOURCES,
    lookup_public_price,
    price_metadata,
    price_source,
    public_price_key,
    rates_in_effect,
    tier_rows,
)


def _pricing_tier(model: dict[str, Any], input_tokens: int) -> dict[str, Any]:
    for tier in tier_rows(model):
        maximum = tier.get("up_to_input_tokens")
        if maximum is None or input_tokens <= int(maximum):
            return {**model, **tier}
    return model


def tier_ends(model: dict[str, Any], input_tokens: int) -> list[int]:
    """The limits `_pricing_tier` passes before the tier of `input_tokens`."""
    ends = []
    for tier in tier_rows(model):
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
    public = lookup_public_price((str(model.get("provider")), str(model.get("model"))))
    return (
        sample.get("cache_write_1h") is True
        and public is not None
        and "cache_write_input_cost_per_million" in public.details
        and price_source(model) in SNAPSHOT_SOURCES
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
        price_source(model) in SNAPSHOT_SOURCES
        and model.get("cache_write_input_cost_per_million") is None
    )
    return ("cache_write_input_cost_per_million" in model and not bundled_null) or any(
        "cache_write_input_cost_per_million" in tier for tier in tier_rows(model)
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
    source = price_source(model)
    if source in CATALOG_SOURCES:
        return sets_write_rate(model) or lists_write_storage_only(
            str(model.get("model"))
        )
    if source not in SNAPSHOT_SOURCES:
        return False
    provider = str(model.get("provider", "openai_compatible"))
    public = lookup_public_price(public_price_key(provider, str(model.get("model"))))
    if public is None:
        return False
    details = rates_in_effect(public, today or clock.today_utc())[2]
    # A `null` rate is published as unknown, so the row states none.
    return any(
        is_rate(row.get("cache_write_input_cost_per_million"))
        for row in (details, *tier_rows(details))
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
        and price_source(model) in SNAPSHOT_SOURCES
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
    source = price_source(model)
    if source in SNAPSHOT_SOURCES:
        return True
    return source in CATALOG_SOURCES and (
        price_metadata(model).get("prompt_sizes") != "all" or sets_write_rate(model)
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
        and (sets_write_rate(model) or price_source(model) == OVERLAY_SOURCE)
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
        price_source(model) in CATALOG_SOURCES
        and price_metadata(model).get("prompt_sizes") == "all"
    )


ANTHROPIC_US_INFERENCE_MULTIPLIER = 1.1

# The smallest prompt size above which a listing states a dearer price.
UNREAD_PROMPT_SIZES_ABOVE = 32_000


def prompt_sizes_unread(model: Mapping[str, Any]) -> bool:
    """Whether a saved catalog price does not say what long prompts cost."""
    return (
        price_source(model) in CATALOG_SOURCES
        and price_metadata(model).get("prompt_sizes") != "all"
        and not model.get("pricing_tiers")
    )


# Authors whose models can bill cache writes above input.
DEARER_WRITE_AUTHORS = ("openai", "anthropic", "qwen")


def _saved_storage_rate_only(model: Mapping[str, Any]) -> bool:
    """Whether a catalog price holds a write rate that can only be the storage price.

    Such a rate is below its input rate, as one copied from the listing is.
    """
    if price_source(model) not in CATALOG_SOURCES or not lists_write_storage_only(
        str(model.get("model"))
    ):
        return False
    key = "cache_write_input_cost_per_million"
    # Only rows that state a write rate: a tier without one takes the model's.
    rows = [model, *({**model, **tier} for tier in tier_rows(model) if key in tier)]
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
        price_source(model) in CATALOG_SOURCES
        and price_metadata(model).get("prompt_sizes") != "all"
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
        price_source(model) in CATALOG_SOURCES
        and price_metadata(model).get("prompt_sizes") != "all"
        and model.get("model") in _TIME_PRICED_2026_12_27
    )


def _above_listed_size(model: dict[str, Any], input_tokens: int) -> bool:
    """Whether a tier read from a listing, above its first size, prices the call."""
    return (
        price_source(model) in CATALOG_SOURCES
        and price_metadata(model).get("prompt_sizes") == "all"
        and bool(tier_ends(model, input_tokens))
    )


def _inference_geo_multiplier(
    sample: dict[str, Any], model: dict[str, Any]
) -> float | None:
    """Official-snapshot Anthropic multiplier for the route; None = unknown."""
    geo = sample.get("inference_geo")
    if (
        model.get("provider") != "anthropic"
        or price_source(model) not in SNAPSHOT_SOURCES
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
            and input_tokens > UNREAD_PROMPT_SIZES_ABOVE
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
