"""Compare and replay saved results."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from .config import LIMIT_KEYS, decode_config, validate_config_shape
from .decision import legacy_cost_evidence, paired_by_route, result_model_name
from .model_data import OVERLAY_SOURCE, is_finite_number
from .pricing import PRICE_FIELDS
from .providers import PROVIDER_DEFAULTS, unsupported_provider
from .redaction import REDACTED, mask_base_url, mask_unlisted_base_url, printable

if TYPE_CHECKING:
    from .shapes import Result


def _metric(summary: Mapping[str, Any], path: tuple[str, ...]) -> float | None:
    value: Any = summary
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return cast("float | None", value)


_DEFAULT_THRESHOLDS = {
    "latency_p95": 0.25,
    "success_rate": -0.05,
    "valid_output_rate": -0.05,
    "cost": 0.25,
}


_INCONCLUSIVE_WARNING = "the current result's own decision is inconclusive"
_STOPPED_WARNING = "a stopped run is incomplete and cannot pass a comparison"
_NOTHING_COMPARED_WARNING = "nothing was compared: no model is in both results"


def compare_results(
    baseline: Result,
    current: Result,
    thresholds: dict[str, float] | None = None,
) -> dict[str, Any]:
    return judge_comparison(baseline, current, thresholds)[0]


def judge_comparison(
    baseline: Result,
    current: Result,
    thresholds: dict[str, float] | None = None,
) -> tuple[dict[str, Any], int]:
    """The comparison report and the exit code that gates on it: 0 when ok, 3 when
    only the current result's inconclusive decision stands in the way, else 1."""
    thresholds = {**_DEFAULT_THRESHOLDS, **(thresholds or {})}
    comparability, warnings, incompatibility = _comparison_evidence(baseline, current)
    decision = current.get("decision")
    state = decision.get("state") if isinstance(decision, dict) else None
    current_failed = state == "fail"
    # A decision that cannot be read proves no more than an inconclusive one.
    unproven = "decision" in current and state not in ("pass", "fail")
    if current_failed:
        warnings.append("the current result's own decision is fail")
    if unproven:
        warnings.append(_INCONCLUSIVE_WARNING)
    cancelled = bool(baseline.get("cancelled") or current.get("cancelled"))
    if cancelled:
        warnings.append(_STOPPED_WARNING)
    cost_unknown = any(map(_unverified_cost, (baseline, current)))
    if cost_unknown:
        warnings.append(
            "one or both results have unverified cost completeness; cost deltas are unavailable"
        )
    previous = _models_by_name(baseline)
    current_names = _models_by_name(current).keys()
    compared = previous.keys() & current_names
    if not compared:
        warnings.append(_NOTHING_COMPARED_WARNING)
    if comparability == "incompatible":
        report = {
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
                for name in sorted(previous.keys() | current_names)
            ],
        }
        return report, 1
    rows: list[dict[str, Any]] = [
        {"name": name, "status": "removed", "regressions": ["removed"]}
        for name in previous
        if name not in current_names
    ]
    for model in current["models"]:
        name = model.get("name", model.get("model"))
        if name not in previous:
            rows.append({"name": name, "status": "added", "regressions": []})
            continue
        old, new = previous[name]["summary"], model["summary"]
        rows.append(_compared_row(name, old, new, thresholds, cost_unknown))
    failed = (
        not compared
        or current_failed
        or cancelled
        or any(row["regressions"] for row in rows)
    )
    exit_code = 1 if failed else 3 if unproven else 0
    report = {
        "ok": exit_code == 0,
        "cost_comparability": "unknown" if cost_unknown else comparability,
        "comparability": comparability,
        "warnings": warnings,
        "models": rows,
    }
    return report, exit_code


def only_inconclusive(report: Mapping[str, Any]) -> bool:
    """Whether a saved comparison report is not ok for the current result's
    inconclusive decision alone."""
    warnings, rows = report.get("warnings"), report.get("models", [])
    return (
        report.get("ok") is False
        and isinstance(warnings, list)
        and _INCONCLUSIVE_WARNING in warnings
        and _STOPPED_WARNING not in warnings
        and _NOTHING_COMPARED_WARNING not in warnings
        and not any(row.get("regressions") for row in rows if isinstance(row, dict))
    )


def _models_by_name(result: Result) -> dict[Any, dict[str, Any]]:
    return {model.get("name", model.get("model")): model for model in result["models"]}


def _unverified_cost(result: Result) -> bool:
    return legacy_cost_evidence(result) or (
        result.get("schema_version") == 1
        and result.get("cost_confidence") != "complete"
    )


def _delta(old: float | None, new: float | None) -> float | None:
    return None if old is None or new is None else new - old


def _compared_row(
    name: Any,
    old: dict[str, Any],
    new: dict[str, Any],
    thresholds: dict[str, float],
    cost_unknown: bool,
) -> dict[str, Any]:
    """The deltas of a model in both results, and which pass their threshold."""
    old_latency = _metric(old, ("latency_seconds", "p95"))
    latency = _delta(old_latency, _metric(new, ("latency_seconds", "p95")))
    old_cost = None if cost_unknown else old.get("estimated_cost_usd")
    cost = _delta(old_cost, None if cost_unknown else new.get("estimated_cost_usd"))
    success = new.get("success_rate", 0) - old.get("success_rate", 0)
    valid_output = _delta(old.get("valid_output_rate"), new.get("valid_output_rate"))
    regressed = {
        "latency_p95": _latency_regressed(
            old_latency, latency, thresholds["latency_p95"]
        ),
        "success_rate": success < thresholds["success_rate"],
        "valid_output_rate": valid_output is None
        or valid_output < thresholds["valid_output_rate"],
        "cost": _cost_regressed(old_cost, cost, thresholds["cost"]),
    }
    return {
        "name": name,
        "status": "compared",
        "latency_p95_delta_seconds": latency,
        "cost_delta_usd": cost,
        "success_rate_delta": success,
        "valid_output_rate_delta": valid_output,
        "regressions": [metric for metric, worse in regressed.items() if worse],
    }


def _latency_regressed(old: float | None, delta: float | None, limit: float) -> bool:
    """Any rise from zero counts by its size, else by its share of the old value."""
    if old is None or delta is None:
        return False
    if old == 0:
        return delta > limit
    return old > 0 and delta / old > limit


def _cost_regressed(old: float | None, delta: float | None, limit: float) -> bool:
    if old is None or delta is None:
        return False
    return delta > limit if old == 0 else delta / old > limit


def _comparison_evidence(
    baseline: Result, current: Result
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
    return _compare_provenance(baseline, current)


def _compare_provenance(
    baseline: Result, current: Result
) -> tuple[str, list[str], str | None]:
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
        loaded = decode_config(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError, TypeError):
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


_SOURCE_MODEL_KEYS = (
    "adapter",
    "response",
    "latency_seconds",
    "ttft_seconds",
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
    name = model.get("name")
    matches = [entry for entry in entries if _identity(entry) == _identity(model)]
    if len(matches) > 1 and name is not None:
        matches = [entry for entry in matches if _entry_name(entry) == name]
    return matches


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
    provider = model.get("provider") or "openai_compatible"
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
    if len(matches) > 1:
        return _inherited_settings(model, matches, ("api_key_env",))
    if matches:
        return {
            key: value for key, value in matches[0].items() if key in _SOURCE_MODEL_KEYS
        }
    sources = _discovery_sources(model, recorded)
    return _inherited_settings(model, sources, ("api_key_env", "api_version"))


def priced_by_overlay(row: dict[str, Any]) -> bool:
    metadata = row.get("pricing_metadata")
    return isinstance(metadata, dict) and metadata.get("source") == OVERLAY_SOURCE


_REPLAY_MODEL_KEYS = (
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


def replay_config(
    result: Result,
    source: dict[str, Any] | None = None,
    *,
    trust_routes: bool = False,
) -> dict[str, Any]:
    if "source_config" not in result:
        raise ValueError("result does not include source_config; cannot replay exactly")
    config: dict[str, Any] = copy.deepcopy(result["source_config"])
    config["models"] = [
        _replayed_model(model, pricing, result["source_config"], source)
        for model, pricing in _ledger_rows(result)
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
    _replay_settings(config, result.get("settings", {}))
    if not trust_routes:
        _check_replay_routes(config, source)
        _use_recorded_env_files(config, source)
    return config


def _ledger_rows(
    result: Result,
) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """Each result model with the pricing its replay takes from the ledger."""
    ledger = [
        entry
        for entry in result.get("pricing_ledger", [])
        if isinstance(entry, dict) and entry.get("model")
    ]
    for model, entry in paired_by_route(result["models"], ledger):
        row = entry or {}
        if priced_by_overlay(row):
            # The overlay file may have changed since, so take only the owner's
            # own prices and let this command's layers price the rest.
            owner = matching_source_model(model, result["source_config"])
            row = {} if priced_by_overlay(owner) else owner
        yield model, row


def _replayed_model(
    model: dict[str, Any],
    pricing: dict[str, Any],
    recorded: dict[str, Any],
    source: dict[str, Any] | None,
) -> dict[str, Any]:
    """The config entry that repeats one result model."""
    route = (
        {"base_url": restored_base_url(model, source, "--replay")}
        if "base_url" in model
        else {}
    )
    return {
        **{key: model[key] for key in _REPLAY_MODEL_KEYS if key in model},
        **route,
        **{key: pricing[key] for key in PRICE_FIELDS if key in pricing},
        **_source_model_extras(model, recorded),
    }


def _replay_settings(config: dict[str, Any], settings: dict[str, Any]) -> None:
    for setting in ("repetitions", "warmups", "concurrency", "suite_repetitions"):
        if setting in settings:
            config[setting] = settings[setting]
    if request := settings.get("request"):
        if settings.get("preset_output_limit"):
            # The presets fill it again; kept, it would read as the owner's own.
            request = {
                key: value
                for key, value in request.items()
                if key != "max_output_tokens"
            }
        elif "max_output_tokens" in request and not settings.get(
            "prompt_limit_precedence"
        ):
            # Earlier runs kept the parent limit ahead of a prompt's legacy spelling.
            for prompt in config.get("prompts", []):
                options = prompt.get("request") or {}
                if "max_tokens" in options:
                    options.setdefault(
                        "max_output_tokens", request["max_output_tokens"]
                    )
        config["request"] = request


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


def refuse_masked_text(config: dict[str, Any], result: Result) -> None:
    """Refuse a replay that would use `[REDACTED]` for text the result masked.

    A prompt the run sent, with its own recorded hash, holds that word as written.
    """
    provenance = result.get("provenance")
    rows = provenance.get("prompts") if isinstance(provenance, dict) else None
    chosen = result.get("selection")
    by_name = isinstance(chosen, dict) and chosen.get("prompt")
    if not (by_name or result.get("settings", {}).get("profiles")):
        rows = None  # it sent only the top-level prompt, under no entry's name
    as_run: dict[str, list[Any]] = {"prompt": [result.get("prompt_sha256")]}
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


def load_saved_result(path: Path, label: str, *, replay: bool = False) -> Result:
    """Read a saved result and check the fields a comparison or replay reads."""
    shown = f"{label} {os.fsencode(path).decode('utf-8', 'backslashreplace')}"
    try:
        text = path.read_text(encoding="utf-8")
        result = decode_config(text) if replay else json.loads(text)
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
    return cast("Result", result)


def _replay_model_problem(model: dict[str, Any]) -> str | None:
    if not isinstance(model.get("model"), str) or not model["model"]:
        return "has no 'model' ID"
    if "provider" in model and not isinstance(model["provider"], str):
        return "has a 'provider' that is not a string"
    return None


def _replay_result_problem(result: Mapping[str, Any]) -> str | None:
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
        if not is_finite_number(value):
            return f"has a summary '{field}' that is not a finite number"
    for field, value in optional.items():
        if value is not None and not is_finite_number(value):
            return f"has a summary '{field}' that is not a finite number"
    return None
