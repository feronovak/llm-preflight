from __future__ import annotations

import hashlib
import json
import math
import urllib.parse
from datetime import date, datetime, timezone
from typing import Any, TypeGuard, cast

from .model_data import BUNDLED_PRICES
from .providers import PROVIDER_DEFAULTS, bedrock_region
from .retirements import GEMINI_MODEL_REDIRECTS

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

_DETAIL_FIELDS = (
    "cached_input_cost_per_million",
    "cache_write_input_cost_per_million",
    "pricing_tiers",
)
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
# Gemini 4 models without the `gemini-4-` prefix whose cache writes are
# surcharged but never reported (the prefix covers the rest).
GEMINI_4_CACHE_WRITE_MODELS = frozenset(
    model
    for (provider, model), (_, fields) in PUBLIC_PRICING_CHANGES.items()
    if provider == "gemini" and "cache_write_input_cost_per_million" in fields
)

PUBLIC_PRICING_DETAILS: dict[tuple[str, str], dict[str, Any]] = {
    key: details for key, row in BUNDLED_PRICES.items() if (details := _details(row))
}


def _pricing_tier(model: dict[str, Any], input_tokens: int) -> dict[str, Any]:
    tiers = model.get("pricing_tiers")
    if isinstance(tiers, list):
        for tier in tiers:
            if not isinstance(tier, dict):
                continue
            maximum = tier.get("up_to_input_tokens")
            if maximum is None or input_tokens <= int(maximum):
                return {**model, **tier}
    return model


def valid_token_count(value: Any) -> TypeGuard[int | float]:
    """Usage evidence must be a nonnegative, finite, integral number."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
        and int(value) == value
    )


def unpriced_one_hour_writes(sample: dict[str, Any], model: dict[str, Any]) -> bool:
    """True when 1h writes would be billed at the bundled 5-minute write rate."""
    bundled = PUBLIC_PRICING_DETAILS.get(
        (str(model.get("provider")), str(model.get("model")))
    )
    return (
        sample.get("cache_write_1h") is True
        and "cache_write_input_cost_per_million" in (bundled or {})
        and (model.get("pricing_metadata") or {}).get("source") == "official snapshot"
    )


def _valid_or_zero(value: Any) -> int:
    return int(value) if valid_token_count(value) else 0


# Google bills Gemini 4 cache writes from this date; an owner write rate counts
# as a surcharge only then, as the bundled rows do.
GEMINI_4_WRITES_BILLED_FROM = date(2027, 1, 12)


def sets_write_rate(model: dict[str, Any]) -> bool:
    """True when the row or any of its pricing tiers states a cache-write rate."""
    tiers = model.get("pricing_tiers")
    return "cache_write_input_cost_per_million" in model or (
        isinstance(tiers, list)
        and any(
            isinstance(tier, dict) and "cache_write_input_cost_per_million" in tier
            for tier in tiers
        )
    )


def unreported_cache_writes(sample: dict[str, Any], model: dict[str, Any]) -> bool:
    """True when Gemini writes are surcharged but the response never reports them."""
    return (
        model.get("provider") == "gemini"
        and (
            str(model.get("model", "")).startswith("gemini-4-")
            or model.get("model") in GEMINI_4_CACHE_WRITE_MODELS
        )
        and sets_write_rate(model)
        and datetime.now(timezone.utc).date() >= GEMINI_4_WRITES_BILLED_FROM
        and "cache_write_input_tokens" not in sample
        and valid_token_count(sample.get("input_tokens"))
        and sample["input_tokens"] > _valid_or_zero(sample.get("cached_input_tokens"))
    )


ANTHROPIC_US_INFERENCE_MULTIPLIER = 1.1


def _inference_geo_multiplier(
    sample: dict[str, Any], model: dict[str, Any]
) -> float | None:
    """Official-snapshot Anthropic multiplier for the route; None = unknown."""
    geo = sample.get("inference_geo")
    if (
        model.get("provider") != "anthropic"
        or (model.get("pricing_metadata") or {}).get("source") != "official snapshot"
        or geo in (None, "global")
    ):
        return 1.0
    return ANTHROPIC_US_INFERENCE_MULTIPLIER if geo == "us" else None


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
    write_price = tier.get("cache_write_input_cost_per_million")
    required_prices = [input_price, output_price]
    if cached_tokens and valid_token_count(cached_tokens):
        required_prices.append(cached_price)
    if written_tokens and valid_token_count(written_tokens):
        required_prices.append(write_price)
    # The bundled write rate is the 5-minute one; an owner rate is trusted.
    multiplier = _inference_geo_multiplier(sample, model)
    missing_price = (
        multiplier is None
        or unpriced_one_hour_writes(sample, model)
        or unreported_cache_writes(sample, model)
        or any(
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(value)
            or value < 0
            for value in required_prices
        )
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


def apply_public_pricing(model: dict[str, Any]) -> dict[str, Any]:
    if (
        model.get("input_cost_per_million") is not None
        and model.get("output_cost_per_million") is not None
    ):
        metadata = model.get("pricing_metadata") or {}
        if metadata and metadata.get("source") != "official snapshot":
            return model
        # A prior pricing-refresh --write may have persisted an older bundled
        # snapshot.  Reapply the package snapshot so upgrading the package is
        # sufficient to refresh direct-provider prices.
        if metadata.get("source") != "official snapshot":
            return {**model, "pricing_metadata": {"source": "user override"}}
    provider = model.get("provider", "openai_compatible")
    # Foundry catalog IDs are written in mixed case; bundled rows are lower case.
    key = (
        provider,
        model["model"].lower() if provider == "foundry" else model["model"],
    )
    if key in PUBLIC_PRICING and _route_voids_public_price(key[0], model):
        return {
            **{
                k: v
                for k, v in model.items()
                if k
                not in {
                    "input_cost_per_million",
                    "output_cost_per_million",
                    "cached_input_cost_per_million",
                    "cache_write_input_cost_per_million",
                    "pricing_tiers",
                    "pricing_metadata",
                }
            },
            "pricing_metadata": {"source": "unknown"},
        }
    pricing = PUBLIC_PRICING.get(key)
    if pricing is None:
        if key[0] == "gemini" and key[1] in GEMINI_MODEL_REDIRECTS:
            # Clear persisted package rates, while the override guard above
            # preserves an owner's explicitly reviewed effective-route price.
            return {
                **{
                    k: v
                    for k, v in model.items()
                    if k
                    not in {
                        "input_cost_per_million",
                        "output_cost_per_million",
                        "cached_input_cost_per_million",
                        "cache_write_input_cost_per_million",
                        "pricing_tiers",
                        "pricing_metadata",
                    }
                },
                "pricing_metadata": {"source": "unknown"},
            }
        return model
    input_price, output_price, as_of = pricing
    details = PUBLIC_PRICING_DETAILS.get(key, {})
    change = PUBLIC_PRICING_CHANGES.get(key)
    if change and datetime.now(timezone.utc).date() >= change[0]:
        overlay = dict(change[1])
        input_price = overlay.pop("input_cost_per_million", input_price)
        output_price = overlay.pop("output_cost_per_million", output_price)
        details = {**details, **overlay}
    return {
        **{k: v for k, v in model.items() if k != "pricing_tiers"},
        "input_cost_per_million": input_price,
        "output_cost_per_million": output_price,
        **details,
        "pricing_metadata": {
            "source": "official snapshot",
            "confidence": "official",
            "as_of": as_of,
            "source_url": PUBLIC_PRICING_SOURCES[key],
        },
    }


_OWNER_PRICE_FIELDS = (
    "input_cost_per_million",
    "output_cost_per_million",
    "cached_input_cost_per_million",
    "cache_write_input_cost_per_million",
    "pricing_tiers",
)


def _ignored_owner_field(field: str, owner: Any, applied: Any) -> str:
    """Name the field; show values only when they are plain finite numbers."""
    if field == "pricing_tiers" or not _finite_number(owner):
        return f"owner {field} ignored"
    return f"owner {field} {owner} ignored (applied {applied})"


def _finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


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
    bundled row has no write rate, so it is not warned about.
    """
    resolved = {_entry_key(m): m for m in resolved_models}
    warnings: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for model in config_models:
        key = _entry_key(model)
        if key in seen:
            continue
        seen.add(key)
        if (
            model.get("input_cost_per_million") is not None
            and model.get("output_cost_per_million") is not None
        ):
            continue
        applied = resolved.get(key) or {}
        metadata = applied.get("pricing_metadata") or {}
        if metadata.get("source") != "official snapshot":
            continue
        ignored = [
            _ignored_owner_field(field, model[field], applied.get(field))
            for field in _OWNER_PRICE_FIELDS
            if model.get(field) is not None and model[field] != applied.get(field)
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
                    "source": "official snapshot",
                    "as_of": metadata.get("as_of"),
                }
            )
    return warnings


def pricing_freshness_report(
    models: list[dict[str, Any]],
    today: date | None = None,
    max_age_days: int = 30,
    enforce_override_freshness: bool = False,
) -> dict[str, Any]:
    current = today or datetime.now(timezone.utc).date()
    warnings = []
    for model in models:
        classification = _classify_pricing(
            model, current, max_age_days, enforce_override_freshness
        )
        if classification["warning"] is not None:
            warnings.append(classification["warning"])
    return {"ok": not warnings, "warnings": warnings}


def pricing_coverage_report(
    models: list[dict[str, Any]],
    today: date | None = None,
    max_age_days: int = 30,
    require_current_pricing: bool = False,
) -> dict[str, Any]:
    """Describe price coverage for every selected billable model or route."""
    current = today or datetime.now(timezone.utc).date()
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


def _classify_pricing(
    model: dict[str, Any],
    current: date,
    max_age_days: int,
    enforce_override_freshness: bool,
) -> dict[str, Any]:
    """Classify one model without joining warnings by non-unique model IDs."""
    provider = model.get("provider", "openai_compatible")
    name = model["model"]
    metadata = model.get("pricing_metadata") or {}
    source = metadata.get("source", "unknown")
    as_of = metadata.get("as_of")
    entry = {
        "provider": provider,
        "model": name,
        "name": model.get("name", name),
        "status": "priced",
        "source": source,
        "source_url": metadata.get("source_url"),
        "as_of": as_of,
        "remediation": None,
    }
    if provider == "mock":
        entry["source"] = "mock fixture"
        entry["pricing_exempt"] = True
        return {"entry": entry, "warning": None}
    if not _has_usable_pricing(model):
        return _pricing_problem(
            entry,
            "unknown",
            "unknown_pricing",
            "pricing is unknown",
            (
                "refresh the OpenRouter catalog price"
                if provider == "openrouter"
                else "add a reviewed direct-provider price override or update the official snapshot"
            ),
        )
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
    should_expire = enforce_override_freshness or source in {
        "official snapshot",
        "live catalog",
        "openrouter routed",
    }
    age_days = (current - as_of_date).days
    if should_expire and age_days > max_age_days:
        label = (
            "official pricing snapshot"
            if source == "official snapshot"
            else f"{source} pricing"
        )
        remediation = (
            "refresh the OpenRouter catalog price"
            if provider == "openrouter"
            else (
                "refresh the reviewed user override or set a newer as-of date"
                if source == "user override"
                else "upgrade llm-preflight for a refreshed official snapshot or add a reviewed price override"
            )
        )
        return _pricing_problem(
            entry,
            "stale",
            "stale_pricing",
            f"{label} is stale by {age_days} days",
            remediation,
        )
    return {"entry": entry, "warning": None}


def _has_usable_pricing(model: dict[str, Any]) -> bool:
    """Return whether direct prices or every configured tier can price a call."""
    if (
        model.get("input_cost_per_million") is not None
        and model.get("output_cost_per_million") is not None
    ):
        return True
    tiers = model.get("pricing_tiers")
    return (
        isinstance(tiers, list)
        and bool(tiers)
        and all(
            isinstance(tier, dict)
            and tier.get("input_cost_per_million") is not None
            and tier.get("output_cost_per_million") is not None
            for tier in tiers
        )
    )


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
    """Apply authoritative catalog prices without replacing explicit overrides."""
    resolution = resolve_pricing(models, {"catalog": catalog, "today": today})
    return resolution["models"], resolution["changes"]


def resolve_pricing(
    models: list[dict[str, Any]], policy: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Resolve every model through one deterministic pricing ledger.

    Callers use the returned models for both planning and result costing, and
    persist the ledger fingerprint beside their result.  ``catalog`` is an
    optional authoritative refresh input; explicit user overrides always win.
    """
    policy = policy or {}
    today = policy.get("today")
    current = (today or datetime.now(timezone.utc).date()).isoformat()
    refreshed_at = policy.get("refreshed_at") or datetime.now(timezone.utc).isoformat()
    source_url = policy.get("source_url")
    catalog = policy.get("catalog", [])
    prices = {
        (item.get("provider"), item.get("model")): item
        for item in catalog
        if item.get("input_cost_per_million") is not None
        and item.get("output_cost_per_million") is not None
    }
    updated: list[dict[str, Any]] = []
    changes: list[dict[str, Any]] = []
    for model in models:
        item = dict(model)
        metadata = item.get("pricing_metadata") or {}
        key = (item.get("provider", "openai_compatible"), item.get("model"))
        live = prices.get(key)
        if metadata.get("source") != "user override" and live is not None:
            before = (
                item.get("input_cost_per_million"),
                item.get("output_cost_per_million"),
            )
            after = (live["input_cost_per_million"], live["output_cost_per_million"])
            item.update(
                input_cost_per_million=after[0], output_cost_per_million=after[1]
            )
            item["pricing_metadata"] = {
                "source": "live catalog",
                "confidence": "live",
                "as_of": current,
                "refreshed_at": refreshed_at,
                **({"source_url": source_url} if source_url else {}),
            }
            if before != after or metadata.get("source") != "live catalog":
                changes.append(
                    {
                        "provider": key[0],
                        "model": key[1],
                        "before": before,
                        "after": after,
                    }
                )
        updated.append(apply_public_pricing(item))
    ledger = [
        {
            "provider": model.get("provider", "openai_compatible"),
            "model": model["model"],
            "input_cost_per_million": model.get("input_cost_per_million"),
            "output_cost_per_million": model.get("output_cost_per_million"),
            "source": (model.get("pricing_metadata") or {}).get("source", "unknown"),
            "as_of": (model.get("pricing_metadata") or {}).get("as_of"),
            "refreshed_at": (model.get("pricing_metadata") or {}).get("refreshed_at"),
            "source_url": (model.get("pricing_metadata") or {}).get("source_url"),
            **{
                key: model[key]
                for key in (
                    "cached_input_cost_per_million",
                    "cache_write_input_cost_per_million",
                    "pricing_tiers",
                    "pricing_metadata",
                )
                if key in model
            },
        }
        for model in updated
    ]
    ledger.sort(key=lambda entry: (str(entry["provider"]), str(entry["model"])))
    fingerprint = hashlib.sha256(
        json.dumps(ledger, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "models": updated,
        "ledger": ledger,
        "fingerprint": fingerprint,
        "refreshed_at": refreshed_at if catalog else None,
        "changes": changes,
    }
