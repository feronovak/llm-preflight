"""Normalize OpenRouter listings, including hourly and prompt-size pricing."""

from __future__ import annotations

from typing import Any, cast

from . import clock
from .model_data import is_rate, is_token_limit
from .pricing import lists_write_storage_only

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


def _number(value: Any) -> float | None:
    # float(False) would turn a malformed quote into a free route.
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    # OpenRouter states -1 for a price that varies by route.
    return number if is_rate(number) else None


def normalize_openrouter_model(item: dict[str, Any]) -> dict[str, Any]:
    """Read capabilities and price coverage from a single OpenRouter listing."""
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
    return model
