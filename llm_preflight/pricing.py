from __future__ import annotations

import hashlib
import json
import urllib.parse
from collections.abc import Mapping
from datetime import date
from typing import Any

from . import clock
from .catalog_refresh import _refresh_from_catalog
from .costing import (
    _UNREAD_PROMPT_SIZES_ABOVE,
    ANTHROPIC_US_INFERENCE_MULTIPLIER,
    DEARER_WRITE_AUTHORS,
    GEMINI_4_WRITES_BILLED_FROM,
    bills_gemini_writes,
    cache_writes_unread,
    default_lifetime_write_rate,
    estimate_sample_cost,
    hours_unread,
    inference_geo_unpriced,
    is_bedrock_ergo,
    lacks_rate_for_possible_write,
    lists_write_storage_only,
    prompt_sizes_unread,
    sample_cost_evidence,
    sets_write_rate,
    tier_ends,
    unpriced_one_hour_writes,
    unreported_cache_writes,
    unreported_requested_writes,
    valid_token_count,
)
from .model_data import (
    BUNDLED_PRICES,
    OVERLAY_SOURCE,
    RATE_KEYS,
    active,
    active_label,
    is_finite_number,
    is_rate,
    require_tier_limits,
)
from .price_sources import (
    _BASE_RATE_KEYS,
    _CATALOG_SOURCES,
    _FOUNDRY_HOSTS,
    _OWNER_PRICE_FIELDS,
    _SNAPSHOT_SOURCES,
    FOUNDRY_PRICED_DEPLOYMENT_TYPES,
    PRICE_FIELDS,
    PUBLIC_PRICING,
    PUBLIC_PRICING_CHANGES,
    PUBLIC_PRICING_DETAILS,
    PUBLIC_PRICING_SOURCES,
    _has_both_rates,
    _has_explicit_rates,
    _has_usable_pricing,
    _indexed_tier_rows,
    _metadata,
    _price_key,
    _price_source,
    _public_price,
    _rates_in_effect,
    _tier_rows,
    _unpriced_above_last_tier,
    _without_prices,
    has_public_price,
)
from .providers import PROVIDER_DEFAULTS, bedrock_region
from .retirements import DEFAULT_MAX_AGE_DAYS, GEMINI_MODEL_REDIRECTS

__all__ = [
    "ANTHROPIC_US_INFERENCE_MULTIPLIER",
    "BUNDLED_PRICES",
    "DEARER_WRITE_AUTHORS",
    "FOUNDRY_PRICED_DEPLOYMENT_TYPES",
    "GEMINI_4_WRITES_BILLED_FROM",
    "PRICE_FIELDS",
    "PRICE_LAYERS",
    "PUBLIC_PRICING",
    "PUBLIC_PRICING_CHANGES",
    "PUBLIC_PRICING_DETAILS",
    "PUBLIC_PRICING_SOURCES",
    "annotate_coverage",
    "apply_live_catalog_pricing",
    "apply_public_pricing",
    "bills_gemini_writes",
    "cache_writes_unread",
    "default_lifetime_write_rate",
    "drops_owner_price",
    "estimate_sample_cost",
    "has_public_price",
    "hours_unread",
    "inference_geo_unpriced",
    "is_bedrock_ergo",
    "lacks_rate_for_possible_write",
    "lists_write_storage_only",
    "owner_price_warnings",
    "price_layer",
    "pricing_check_passes",
    "pricing_coverage_report",
    "pricing_freshness_report",
    "prompt_sizes_unread",
    "require_valid_prices",
    "resolve_pricing",
    "sample_cost_evidence",
    "sets_write_rate",
    "tier_ends",
    "unpriced_one_hour_writes",
    "unreported_cache_writes",
    "unreported_requested_writes",
    "valid_token_count",
]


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


def apply_live_catalog_pricing(
    models: list[dict[str, Any]],
    catalog: list[dict[str, Any]],
    today: date | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply authoritative catalog prices without replacing owner prices."""
    resolution = resolve_pricing(models, {"catalog": catalog, "today": today})
    return resolution["models"], resolution["changes"]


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
