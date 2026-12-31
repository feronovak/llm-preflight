"""Apply catalog quotes while preserving owner rates and reporting changes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple

from .model_data import is_rate
from .price_sources import (
    _CATALOG_SOURCES,
    _SNAPSHOT_SOURCES,
    _has_explicit_rates,
    _has_usable_pricing,
    _metadata,
    _price_source,
    _without_prices,
)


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
