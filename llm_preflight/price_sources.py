"""Snapshot lookup, provenance and shared pricing fields."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any, NamedTuple

from .model_data import (
    BUNDLED_PRICES,
    OVERLAY_SOURCE,
    RATE_KEYS,
    active,
    is_rate,
)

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
FOUNDRY_HOSTS = (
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
SNAPSHOT_SOURCES = ("official snapshot", OVERLAY_SOURCE)
OWNER_PRICE_FIELDS = (*RATE_KEYS, "pricing_tiers")
PRICE_FIELDS = (*OWNER_PRICE_FIELDS, "pricing_metadata")


class _Price(NamedTuple):
    """One public price row in effect, from the overlay or the bundle."""

    input: float
    output: float
    as_of: str
    details: dict[str, Any]
    change: tuple[date, dict[str, Any]] | None
    source_url: str
    source: str


def lookup_public_price(key: tuple[str, str]) -> _Price | None:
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


def rates_in_effect(public: _Price, today: date) -> tuple[float, float, dict[str, Any]]:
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
    return lookup_public_price(key) is not None


def price_metadata(model: Mapping[str, Any]) -> Any:
    return model.get("pricing_metadata") or {}


def price_source(model: Mapping[str, Any], default: str | None = None) -> Any:
    """Where the model's price came from, as `pricing_metadata` records it."""
    return price_metadata(model).get("source", default)


def without_prices(model: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in model.items() if key not in PRICE_FIELDS}


def indexed_tier_rows(model: Mapping[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    """Each pricing tier that is a row, with its position in `pricing_tiers`."""
    tiers = model.get("pricing_tiers")
    return [
        (index, tier)
        for index, tier in enumerate(tiers if isinstance(tiers, list) else [])
        if isinstance(tier, dict)
    ]


def tier_rows(model: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [tier for _index, tier in indexed_tier_rows(model)]


BASE_RATE_KEYS = ("input_cost_per_million", "output_cost_per_million")


def has_both_rates(row: Mapping[str, Any]) -> bool:
    return all(is_rate(row.get(key)) for key in BASE_RATE_KEYS)


def unpriced_above_last_tier(model: Mapping[str, Any]) -> bool:
    """Whether the last tier has a limit and no own rates price larger calls."""
    tiers = tier_rows(model)
    return (
        bool(tiers)
        and tiers[-1].get("up_to_input_tokens") is not None
        and not has_both_rates(model)
    )


def has_usable_pricing(model: Mapping[str, Any]) -> bool:
    """Return whether every input size a call can have has a price."""
    rows: list[Mapping[str, Any]] = [{**model, **tier} for tier in tier_rows(model)]
    return not unpriced_above_last_tier(model) and all(
        has_both_rates(row) for row in rows or [model]
    )


def public_price_key(provider: str, model: str) -> tuple[str, str]:
    """The key a public price row is looked up by."""
    # Foundry catalog IDs are written in mixed case; bundled rows are lower case.
    return provider, model.lower() if provider == "foundry" else model


def has_explicit_rates(model: Mapping[str, Any]) -> bool:
    return (
        model.get("input_cost_per_million") is not None
        and model.get("output_cost_per_million") is not None
    )


# Price sources a catalog wrote, so a later catalog may take the price back.
CATALOG_SOURCES = ("live catalog", "openrouter routed")
