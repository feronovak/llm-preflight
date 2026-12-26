"""Compare and replay saved results."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

from .client import PROVIDER_DEFAULTS
from .config import LIMIT_KEYS, validate_config_shape
from .decision import legacy_cost_evidence
from .model_data import OVERLAY_SOURCE
from .pricing import PRICE_FIELDS
from .providers import unsupported_provider
from .redaction import REDACTED, mask_base_url, mask_unlisted_base_url, printable
from .runner import result_model_name


def _metric(summary: dict[str, Any], path: tuple[str, ...]) -> float | None:
    value: Any = summary
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def compare_results(
    baseline: dict[str, Any],
    current: dict[str, Any],
    thresholds: dict[str, float] | None = None,
) -> dict[str, Any]:
    defaults = {
        "latency_p95": 0.25,
        "success_rate": -0.05,
        "valid_output_rate": -0.05,
        "cost": 0.25,
    }
    thresholds = {**defaults, **(thresholds or {})}
    comparability, warnings, incompatibility = _comparison_evidence(baseline, current)
    decision = current.get("decision")
    current_failed = isinstance(decision, dict) and decision.get("state") == "fail"
    if current_failed:
        warnings.append("the current result's own decision is fail")
    cancelled = bool(baseline.get("cancelled") or current.get("cancelled"))
    if cancelled:
        warnings.append("a stopped run is incomplete and cannot pass a comparison")
    cost_evidence_unknown = any(
        legacy_cost_evidence(result)
        or (
            result.get("schema_version") == 1
            and result.get("cost_confidence") != "complete"
        )
        for result in (baseline, current)
    )
    if cost_evidence_unknown:
        warnings.append(
            "one or both results have unverified cost completeness; cost deltas are unavailable"
        )
    previous = {
        model.get("name", model.get("model")): model for model in baseline["models"]
    }
    rows = []
    current_names = {
        model.get("name", model.get("model")) for model in current["models"]
    }
    compared = previous.keys() & current_names
    if not compared:
        warnings.append("nothing was compared: no model is in both results")
    if comparability == "incompatible":
        names = sorted(previous.keys() | current_names)
        return {
            "ok": False,
            "comparability": comparability,
            "cost_comparability": "incompatible",
            "warnings": warnings,
            "models": [
                {
                    "name": name,
                    "status": "incompatible",
                    "regressions": [incompatibility],
                }
                for name in names
            ],
        }
    for name in previous.keys() - current_names:
        rows.append({"name": name, "status": "removed", "regressions": ["removed"]})
    for model in current["models"]:
        name = model.get("name", model.get("model"))
        if name not in previous:
            rows.append({"name": name, "status": "added", "regressions": []})
            continue
        old_summary = previous[name]["summary"]
        new_summary = model["summary"]
        old_latency = _metric(old_summary, ("latency_seconds", "p95"))
        new_latency = _metric(new_summary, ("latency_seconds", "p95"))
        old_cost = old_summary.get("estimated_cost_usd")
        new_cost = new_summary.get("estimated_cost_usd")
        if cost_evidence_unknown:
            old_cost = new_cost = None
        success_delta = new_summary.get("success_rate", 0) - old_summary.get(
            "success_rate", 0
        )
        old_valid_output = old_summary.get("valid_output_rate")
        new_valid_output = new_summary.get("valid_output_rate")
        valid_output_delta = (
            None
            if old_valid_output is None or new_valid_output is None
            else new_valid_output - old_valid_output
        )
        latency_delta = (
            None
            if old_latency is None or new_latency is None
            else new_latency - old_latency
        )
        cost_delta = (
            None if old_cost is None or new_cost is None else new_cost - old_cost
        )
        regressions = []
        if latency_delta is not None and (
            (old_latency == 0 and latency_delta > thresholds.get("latency_p95", 0))
            or (
                old_latency is not None
                and old_latency > 0
                and latency_delta / old_latency > thresholds.get("latency_p95", 1)
            )
        ):
            regressions.append("latency_p95")
        if success_delta < thresholds.get("success_rate", -1):
            regressions.append("success_rate")
        if (
            valid_output_delta is None
            or valid_output_delta < thresholds["valid_output_rate"]
        ):
            regressions.append("valid_output_rate")
        if cost_delta is not None and (
            (old_cost == 0 and cost_delta > thresholds.get("cost", 0))
            or (
                old_cost not in {None, 0}
                and cost_delta / old_cost > thresholds.get("cost", float("inf"))
            )
        ):
            regressions.append("cost")
        rows.append(
            {
                "name": name,
                "status": "compared",
                "latency_p95_delta_seconds": latency_delta,
                "cost_delta_usd": cost_delta,
                "success_rate_delta": success_delta,
                "valid_output_rate_delta": valid_output_delta,
                "regressions": regressions,
            }
        )
    return {
        "ok": bool(compared)
        and not (current_failed or cancelled)
        and not any(row["regressions"] for row in rows),
        "cost_comparability": "unknown" if cost_evidence_unknown else comparability,
        "comparability": comparability,
        "warnings": warnings,
        "models": rows,
    }


def _comparison_evidence(
    baseline: dict[str, Any], current: dict[str, Any]
) -> tuple[str, list[str], str | None]:
    """Classify whether metric deltas use the same output-contract evidence."""
    for result in (baseline, current):
        labels = [
            str(model.get("name", model.get("model")))
            for model in result.get("models", [])
            if isinstance(model, dict)
        ]
        if len(labels) != len(set(labels)):
            return (
                "incompatible",
                [
                    (
                        "one or both results contain duplicate model names; "
                        "metric deltas are ambiguous"
                    )
                ],
                "duplicate_model_name",
            )
    baseline_provenance = baseline.get("provenance")
    current_provenance = current.get("provenance")
    if not isinstance(baseline_provenance, dict) or not isinstance(
        current_provenance, dict
    ):
        return (
            "unknown",
            ["one or both results lack provenance; compare metric deltas with care"],
            None,
        )
    if (
        baseline_provenance.get("schema_version") != 1
        or current_provenance.get("schema_version") != 1
        or not isinstance(baseline_provenance.get("contract_sha256"), str)
        or not isinstance(current_provenance.get("contract_sha256"), str)
    ):
        return (
            "unknown",
            [
                (
                    "one or both results have unsupported provenance; "
                    "compare metric deltas with care"
                )
            ],
            None,
        )
    old_validator = baseline_provenance.get("validator_version")
    new_validator = current_provenance.get("validator_version")
    valid_versions = all(
        isinstance(value, str) and value for value in (old_validator, new_validator)
    )
    if valid_versions and old_validator != new_validator:
        return (
            "incompatible",
            [
                "results use different output validator semantics; metric deltas are not comparable"
            ],
            "validator_changed",
        )
    if baseline_provenance["contract_sha256"] != current_provenance["contract_sha256"]:
        return (
            "incompatible",
            [
                (
                    "results use different output-contract evidence; "
                    "metric deltas are not comparable"
                )
            ],
            "contract_changed",
        )
    if not valid_versions:
        return (
            "unknown",
            [
                "one or both results lack an output validator semantics version; compare metric deltas with care"
            ],
            None,
        )
    return "compatible", [], None


def _base_urls(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "base_url" and isinstance(item, str):
                yield item
            else:
                yield from _base_urls(item)
    elif isinstance(value, list):
        for item in value:
            yield from _base_urls(item)


def load_source_config(path: Any) -> dict[str, Any] | None:
    """The raw config a result recorded, or None when it cannot be read."""
    try:
        loaded = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def is_network_path(path: str) -> bool:
    r"""A Windows UNC or `\\?\` path: reading it can reach another host."""
    return path.replace("/", "\\").startswith("\\\\")


def load_replay_source(path: str | None) -> dict[str, Any] | None:
    """The recorded source config, only from the form a run records it in.

    A run records a resolved absolute path. A relative path, or one that leads
    elsewhere when followed (`/proc/self/cwd/...`), could name a file shipped
    beside a crafted result, which must not vouch for its routes. A network
    path could name a file on the sender's host and is not even resolved.
    """
    if (
        not path
        or is_network_path(path)
        or not os.path.isabs(path)
        or os.path.realpath(path) != path
    ):
        return None
    return load_source_config(path)


def _check_replay_routes(config: dict[str, Any], source: dict[str, Any] | None) -> None:
    """Refuse a route that neither a public provider nor the source config names.

    A masked route passes: it is refused before any request.
    """
    known = {
        route.rstrip("/")
        for route in [*_base_urls(PROVIDER_DEFAULTS), *_base_urls(source)]
    }
    unlisted = sorted(
        {
            str(mask_base_url(route))
            for route in _base_urls(config)
            if "[REDACTED]" not in route and route.rstrip("/") not in known
        }
    )
    if unlisted:
        raise ValueError(
            f"result names a base_url that is neither a public provider route nor "
            f"in its source config: {', '.join(unlisted)}; your provider key would "
            f"be sent there. Pass --trust-result-routes only if you trust the file."
        )


def _use_recorded_env_files(
    config: dict[str, Any], source: dict[str, Any] | None
) -> None:
    """Take `env_file`, also of each environment, from the source config only.

    The result's own value could name a file shipped beside it.
    """
    environments = config.get("environments")
    recorded = (source or {}).get("environments")
    scopes = [(config, source)]
    if isinstance(environments, dict):
        recorded = recorded if isinstance(recorded, dict) else {}
        scopes += [(env, recorded.get(name)) for name, env in environments.items()]
    for scope, origin in scopes:
        if not isinstance(scope, dict):
            continue
        scope.pop("env_file", None)
        if isinstance(origin, dict) and "env_file" in origin:
            scope["env_file"] = origin["env_file"]


def _key_use(entry: dict[str, Any]) -> tuple[str, str | None, Any]:
    """Which variable an entry sends, to which route, for which provider."""
    provider = str(entry.get("provider") or "openai_compatible")
    return provider, _route(entry, provider), _key_env(entry, provider)


def _file_entries(source: dict[str, Any] | None) -> Iterator[dict[str, Any]]:
    """Every model and discovery source a raw config names."""
    entries = [*file_model_entries(source)]
    environments = (source or {}).get("environments")
    overlays = environments.values() if isinstance(environments, dict) else []
    for scope in [source, *overlays]:
        discovery = scope.get("discovery") if isinstance(scope, dict) else None
        entries += discovery if isinstance(discovery, list) else []
    yield from (entry for entry in entries if isinstance(entry, dict))


def check_replay_keys(config: dict[str, Any], source: dict[str, Any] | None) -> None:
    """Refuse a key variable that only the result names for its route.

    It must be the provider's default on the default route, or what the user's
    own config sends there. A masked route passes: it is refused before any
    request.
    """
    confirmed = [_key_use(entry) for entry in _file_entries(source)]
    for entry in [*config.get("models", []), *config.get("discovery", [])]:
        provider, route, name = use = _key_use(entry)
        if not name or (route and REDACTED in route):
            continue
        if use == _key_use({"provider": provider}) or use in confirmed:
            continue
        model = entry.get("model")
        label = f"{provider}:{model}" if model else f"{provider} discovery"
        target = mask_base_url(route) if route else "no base_url"
        raise ValueError(
            f"result sets api_key_env for {printable(label)} to "
            f"{printable(str(name))} at {printable(str(target))}; neither your "
            f"config at its source_config_path nor the provider default names "
            f"that. Run the config itself, or pass --trust-result-routes only if "
            f"you trust the file."
        )


def _masks_to(route: str, recorded: str, provider: str) -> bool:
    """Whether a result of this provider can hold `route` as `recorded`."""
    if mask_base_url(route) == recorded:
        return True
    # Before `meta` was native its route was not public, so results of other
    # providers saved then hold it masked.
    return (
        provider != "meta"
        and route.rstrip("/") == PROVIDER_DEFAULTS["meta"]["base_url"]
        and mask_unlisted_base_url(route) == recorded
    )


def restored_base_url(
    model: dict[str, Any], source: dict[str, Any] | None, action: str
) -> str:
    """The route a result masked, from the config that ran it, or a refusal.

    Only one distinct route may mask to the recorded value; no network, no
    discovery and no env file is involved.
    """
    recorded = model["base_url"]
    if not isinstance(recorded, str) or "[REDACTED]" not in recorded:
        return cast(str, recorded)
    provider = model.get("provider", "openai_compatible")
    candidates = {*_base_urls(source)}
    if "base_url" in PROVIDER_DEFAULTS.get(provider, {}):
        candidates.add(PROVIDER_DEFAULTS[provider]["base_url"])
    matches = {item for item in candidates if _masks_to(item, recorded, provider)}
    if len(matches) > 1:
        raise ValueError(
            f"result masks base_url for {provider}:{model.get('model')}; several "
            f"routes in the source config mask to the same value"
        )
    if not matches:
        raise ValueError(
            f"result masks base_url for {provider}:{model.get('model')}; "
            f"{action} needs the source config that ran it"
        )
    return matches.pop()


# What an entry that only shares the model's name may lend: no key or request setting.
_NAME_MATCH_KEYS = ("adapter", "response", "latency_seconds", "ttft_seconds")
_SOURCE_MODEL_KEYS = (
    *_NAME_MATCH_KEYS,
    "api_key_env",
    "api_version",
    "supports_temperature",
    "max_tokens_parameter",
    "catalog_type",
    "catalog_confidence",
)


def _entry_name(entry: dict[str, Any]) -> Any:
    """The name a run gives a model: its `name`, else its model ID."""
    return result_model_name(entry)


def _identity(entry: dict[str, Any]) -> tuple[Any, Any]:
    return entry.get("provider") or "openai_compatible", entry.get("model")


def matching_source_model(
    model: dict[str, Any], config: dict[str, Any] | None
) -> dict[str, Any]:
    """The one config model a result model came from, or {} when none or several."""
    matches = _matching_source_models(model, config)
    return matches[0] if len(matches) == 1 else {}


def _matching_source_models(
    model: dict[str, Any], config: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Every config model a result model may have come from."""
    entries = config.get("models") if isinstance(config, dict) else None
    entries = [entry for entry in entries or [] if isinstance(entry, dict)]
    provider = model.get("provider", "openai_compatible")
    name = model.get("name")
    same_model = [
        entry for entry in entries if _identity(entry) == (provider, model.get("model"))
    ]
    if len(same_model) > 1 and name is not None:
        same_model = [entry for entry in same_model if _entry_name(entry) == name]
    if same_model:
        return same_model
    return [
        entry for entry in entries if name is not None and entry.get("name") == name
    ]


def _alias_map(config: Any) -> dict[str, Any]:
    aliases = config.get("aliases") if isinstance(config, dict) else None
    return aliases if isinstance(aliases, dict) else {}


def file_model_entries(source: dict[str, Any] | None) -> Iterator[Any]:
    """Every model a raw config can run: its models, environments and aliases."""
    if not isinstance(source, dict):
        return
    top = _alias_map(source)
    environments = source.get("environments")
    overlays = (
        [env for env in (environments or {}).values() if isinstance(env, dict)]
        if isinstance(environments, dict)
        else []
    )
    for scope in [source, *overlays]:
        aliases = {**top, **_alias_map(scope)} if scope is not source else top
        models = scope.get("models")
        for entry in models if isinstance(models, list) else []:
            yield aliases.get(entry) if isinstance(entry, str) else entry
        yield from aliases.values()


def _route(entry: dict[str, Any], provider: str) -> str | None:
    route = entry.get("base_url") or PROVIDER_DEFAULTS.get(provider, {}).get("base_url")
    return str(route).rstrip("/") if route else None


def _key_env(entry: dict[str, Any], provider: str) -> Any:
    """The variable an entry reads its key from; an explicit null reads none."""
    if "api_key_env" in entry:
        return entry["api_key_env"]
    return PROVIDER_DEFAULTS.get(provider, {}).get("api_key_env")


def _header_names(headers: Any) -> set[str]:
    return (
        {str(key).casefold() for key in headers} if isinstance(headers, dict) else set()
    )


def _file_headers(
    model: dict[str, Any],
    source: dict[str, Any] | None,
    recorded: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Headers of the one file entry for this provider, model and route, or none.

    An entry without headers counts as an empty set, so a config whose entries
    disagree sends nothing. With a recorded model, its header names must match.
    """
    provider = model.get("provider", "openai_compatible")
    found = {
        json.dumps(entry.get("headers") or {}, sort_keys=True): entry.get("headers")
        for entry in file_model_entries(source)
        if isinstance(entry, dict)
        and (entry.get("provider") or "openai_compatible") == provider
        and entry.get("model") == model.get("model")
        and _route(entry, provider) == _route(model, provider)
    }
    if len(found) != 1:
        return {}
    headers = next(iter(found.values()))
    if not isinstance(headers, dict) or not headers:
        return {}
    if recorded is not None and _header_names(headers) != _header_names(
        recorded.get("headers")
    ):
        return {}
    return {"headers": headers}


def _replay_overlays(config: dict[str, Any], source: dict[str, Any] | None) -> None:
    """Drop the recorded `[REDACTED]` headers from the copied overlays.

    An `--env` or alias overlay replaces the replayed models, so its entries
    take their headers from the config file the same way the models do.
    """
    entries = [*_alias_map(config).values()]
    environments = config.get("environments")
    for overlay in environments.values() if isinstance(environments, dict) else []:
        if not isinstance(overlay, dict):
            continue
        entries += [
            item for item in overlay.get("models") or [] if isinstance(item, dict)
        ]
        entries += _alias_map(overlay).values()
        for item in overlay.get("discovery") or []:
            if isinstance(item, dict):
                item.pop("headers", None)
    for entry in entries:
        if isinstance(entry, dict):
            recorded = {"headers": entry.pop("headers", None)}
            entry.update(_file_headers(entry, source, recorded))


def _discovery_sources(
    model: dict[str, Any], config: dict[str, Any]
) -> list[dict[str, Any]]:
    """The discovery entries with a result model's provider and route."""
    provider = model.get("provider", "openai_compatible")
    return [
        entry
        for entry in config.get("discovery") or []
        if isinstance(entry, dict)
        and (entry.get("provider") or "openai_compatible") == provider
        and _route(entry, provider) == _route(model, provider)
    ]


def _inherited_settings(
    model: dict[str, Any], entries: list[dict[str, Any]], keys: tuple[str, ...]
) -> dict[str, Any]:
    """The `keys` of the candidate entries, refusing a disagreement.

    Leaving a disputed one out would silently run on the provider's default.
    """
    provider = model.get("provider", "openai_compatible")
    settings: dict[str, Any] = {}
    for key in keys:
        values = [
            _key_env(entry, provider) if key == "api_key_env" else entry.get(key)
            for entry in entries
        ]
        if any(value != values[0] for value in values):
            label = printable(f"{provider}:{model.get('model')}")
            raise ValueError(
                f"result has several entries for {label} that disagree on "
                f"{key}; run the config itself instead"
            )
        if any(key in entry for entry in entries):
            settings[key] = values[0]
    return settings


def _source_model_extras(
    model: dict[str, Any], recorded: dict[str, Any]
) -> dict[str, Any]:
    """Keys the result's model rows drop, from the recorded source config.

    A model that discovery found has no entry with its provider and model, and
    takes its key and version from its discovery source.
    """
    matches = _matching_source_models(model, recorded)
    identity = (model.get("provider", "openai_compatible"), model.get("model"))
    same_model = bool(matches) and _identity(matches[0]) == identity
    if same_model and len(matches) > 1:
        return _inherited_settings(model, matches, ("api_key_env",))
    keys = _SOURCE_MODEL_KEYS if same_model else _NAME_MATCH_KEYS
    extras = (
        {key: value for key, value in matches[0].items() if key in keys}
        if len(matches) == 1
        else {}
    )
    if not same_model:
        sources = _discovery_sources(model, recorded)
        extras.update(
            _inherited_settings(model, sources, ("api_key_env", "api_version"))
        )
    return extras


def priced_by_overlay(row: dict[str, Any]) -> bool:
    metadata = row.get("pricing_metadata")
    return isinstance(metadata, dict) and metadata.get("source") == OVERLAY_SOURCE


def replay_config(
    result: dict[str, Any],
    source: dict[str, Any] | None = None,
    *,
    trust_routes: bool = False,
) -> dict[str, Any]:
    if "source_config" not in result:
        raise ValueError("result does not include source_config; cannot replay exactly")
    config = copy.deepcopy(result["source_config"])
    replay_model_keys = (
        "provider",
        "model",
        "name",
        "base_url",
        "api_key_env",
        "api_version",
        "deployment",
        "deployment_type",
        "max_tokens_parameter",
        "capabilities",
        "supports_temperature",
    )
    pricing_ledger: dict[tuple[str, Any], list[dict[str, Any]]] = {}
    for entry in result.get("pricing_ledger", []):
        if isinstance(entry, dict) and entry.get("model"):
            key = (entry.get("provider", "openai_compatible"), entry["model"])
            pricing_ledger.setdefault(key, []).append(entry)
    # The ledger keeps model order, so the n-th result model sharing a provider
    # and model takes the n-th ledger row.
    used: dict[tuple[str, Any], int] = {}

    def ledger_row(model: dict[str, Any]) -> dict[str, Any]:
        key = (model.get("provider", "openai_compatible"), model["model"])
        position = used.get(key, 0)
        used[key] = position + 1
        rows = pricing_ledger.get(key, [])
        row = rows[position] if position < len(rows) else {}
        if not priced_by_overlay(row):
            return row
        # The overlay file may have changed since, so take only the owner's own
        # prices and let this command's layers price the rest.
        owner = matching_source_model(model, result["source_config"])
        return {} if priced_by_overlay(owner) else owner

    config["models"] = [
        {
            **{key: model[key] for key in replay_model_keys if key in model},
            **(
                {"base_url": restored_base_url(model, source, "--replay")}
                if "base_url" in model
                else {}
            ),
            **{key: pricing[key] for key in PRICE_FIELDS if key in pricing},
            **_source_model_extras(model, result["source_config"]),
        }
        for model in result["models"]
        for pricing in [ledger_row(model)]
    ]
    for model in config["models"]:
        if model.get("base_url") is None and unsupported_provider(model):
            model.pop("base_url", None)  # the run names the provider, not the null
        model.update(
            _file_headers(
                model, source, matching_source_model(model, result["source_config"])
            )
        )
    _replay_overlays(config, source)
    config["discovery"] = []
    settings = result.get("settings", {})
    for setting in ("repetitions", "warmups", "concurrency", "suite_repetitions"):
        if setting in settings:
            config[setting] = settings[setting]
    if settings.get("request"):
        config["request"] = settings["request"]
        if settings.get("preset_output_limit"):
            # The presets fill it again; kept, it would read as the owner's own.
            config["request"] = {
                key: value
                for key, value in settings["request"].items()
                if key != "max_output_tokens"
            }
    if not trust_routes:
        _check_replay_routes(config, source)
        _use_recorded_env_files(config, source)
    return config


# Not sent, or put back or refused by their own rules.
_UNCHECKED_MASKS = re.compile(
    r"(prompt_)?name|environments|aliases|discovery|approvals|removals|profiles\[\d+\]"
    r"|prompts\[\d+\]\.(name|description)|models\[\d+\]\.(name|headers|base_url)"
)


def _masked_paths(value: Any, path: str = "") -> Iterator[tuple[str, str | None]]:
    """Each place, with its text, where a replayed config holds `[REDACTED]`."""
    if _UNCHECKED_MASKS.fullmatch(path):
        return
    if isinstance(value, dict):
        for key, item in value.items():
            where = f"{path}.{key}" if path else str(key)
            if REDACTED in str(key):
                yield where, None
            else:
                yield from _masked_paths(item, where)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _masked_paths(item, f"{path}[{index}]")
    elif isinstance(value, str) and REDACTED in value:
        yield path, value


def refuse_masked_text(config: dict[str, Any], result: dict[str, Any]) -> None:
    """Refuse a replay that would use `[REDACTED]` for text the result masked.

    A prompt the run sent, with its own recorded hash, holds that word as written.
    """
    provenance = result.get("provenance")
    rows = provenance.get("prompts") if isinstance(provenance, dict) else None
    chosen = result.get("selection")
    by_name = isinstance(chosen, dict) and chosen.get("prompt")
    if not (by_name or result.get("settings", {}).get("profiles")):
        rows = None  # it sent only the top-level prompt, under no entry's name
    as_run = {"prompt": [result.get("prompt_sha256")]}
    for index, prompt in enumerate(config.get("prompts") or []):
        as_run[f"prompts[{index}].prompt"] = [
            row.get("sha256")
            for row in (rows if isinstance(rows, list) else [])
            if isinstance(row, dict) and row.get("name") == prompt.get("name")
        ]
    masked = [
        printable(path)
        for path, text in _masked_paths(config)
        if text is None
        or hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
        not in as_run.get(path, [])
    ]
    if masked:
        raise ValueError(
            f"result holds {REDACTED} in {', '.join(masked)}, so --replay cannot "
            f"repeat what ran; run the config itself instead"
        )


def apply_current_limits(
    config: dict[str, Any],
    saved: dict[str, Any],
    source: dict[str, Any] | None,
    environment: Any,
) -> None:
    """Hold a replay to the strictest of its saved limits, those of the `--env`
    overlay `config` already has, and the config's now."""
    current = dict(source or {})
    environments = current.get("environments")
    if isinstance(environments, dict) and isinstance(environment, str):
        chosen = environments.get(environment, {})
        if not isinstance(chosen, dict):
            raise ValueError(f"environments.{environment} must be an object")  # noqa: TRY004 - callers catch ValueError
        current.update(chosen)
    limits = {key: current[key] for key in LIMIT_KEYS if key in current}
    validate_config_shape(limits)
    for key, value in [*saved.items(), *limits.items()]:
        # A required price check is the stricter value; a lower cap is.
        stricter = max if key == "require_current_pricing" else min
        held = config.get(key)
        config[key] = value if held is None else stricter(held, value)


def load_saved_result(
    path: Path, label: str, *, replay: bool = False
) -> dict[str, Any]:
    """Read a saved result and check the fields a comparison or replay reads."""
    shown = f"{label} {os.fsencode(path).decode('utf-8', 'backslashreplace')}"
    try:
        text = path.read_text(encoding="utf-8")
        result = json.loads(text)
    except OSError as exc:
        raise ValueError(
            f"{shown}: cannot read the file ({exc.strerror or exc})"
        ) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        position = (
            f" (line {exc.lineno} column {exc.colno})"
            if isinstance(exc, json.JSONDecodeError)
            else ""
        )
        raise ValueError(f"{shown}: not valid JSON{position}") from exc
    refusal = f"{shown} is not a saved result"
    if not isinstance(result, dict):
        raise ValueError(  # noqa: TRY004 - public saved-result error
            f"{refusal}: expected a JSON object"
        )
    models = result.get("models")
    if not isinstance(models, list) or not all(isinstance(m, dict) for m in models):
        raise ValueError(f"{refusal}: 'models' must be a list of objects")
    for index, model in enumerate(models):
        problem = (
            _replay_model_problem(model) if replay else _comparison_field_problem(model)
        )
        if problem:
            raise ValueError(f"{refusal}: models[{index}] {problem}")
    problem = _replay_result_problem(result) if replay else None
    if problem:
        raise ValueError(f"{refusal}: {problem}")
    return result


def _replay_model_problem(model: dict[str, Any]) -> str | None:
    if not isinstance(model.get("model"), str) or not model["model"]:
        return "has no 'model' ID"
    if "provider" in model and not isinstance(model["provider"], str):
        return "has a 'provider' that is not a string"
    return None


def _replay_result_problem(result: dict[str, Any]) -> str | None:
    """Name the first top-level field `replay_config` reads with the wrong type."""
    expected = (
        ("settings", dict, "an object"),
        ("pricing_ledger", list, "a list"),
        ("source_config_path", str, "a string"),
    )
    for key, kind, article in expected:
        if key in result and not isinstance(result[key], kind):
            return f"'{key}' must be {article}"
    return None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _comparison_field_problem(model: dict[str, Any]) -> str | None:
    """Name the first field `compare_results` reads that has the wrong type."""
    for key in ("name", "model"):
        if key in model and not isinstance(model[key], str):
            return f"has a '{key}' that is not a string"
    if "name" not in model and "model" not in model:
        return "has no string 'name' or 'model'"
    summary = model.get("summary")
    if not isinstance(summary, dict):
        return "has no 'summary' object"
    optional = {
        "valid_output_rate": summary.get("valid_output_rate"),
        "estimated_cost_usd": summary.get("estimated_cost_usd"),
        "latency_seconds.p95": _metric(summary, ("latency_seconds", "p95")),
    }
    required = {"success_rate": summary.get("success_rate", 0)}
    for field, value in required.items():
        if not _is_number(value):
            return f"has a summary '{field}' that is not a number"
    for field, value in optional.items():
        if value is not None and not _is_number(value):
            return f"has a summary '{field}' that is not a number"
    return None
