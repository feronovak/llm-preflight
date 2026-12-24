from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from .presets import SUPPORTED_PRESETS, expand_presets
from .runner import benchmark_name, validate_config_shape


def apply_smoke_mode(config: dict[str, Any]) -> dict[str, Any]:
    updated = copy.deepcopy(config)
    updated["repetitions"] = 1
    updated["suite_repetitions"] = 1
    updated["warmups"] = 0
    updated["concurrency"] = 1
    name = benchmark_name(updated)
    updated["name"] = name if name.endswith("-smoke") else f"{name}-smoke"
    return updated


def apply_migration_check(config: dict[str, Any]) -> dict[str, Any]:
    """Configure one cheap, comparable response-contract preflight."""
    updated = copy.deepcopy(config)
    updated["profiles"] = "quick-migration-check"
    updated["suite_repetitions"] = 1
    updated["warmups"] = 0
    updated["concurrency"] = 1
    name = benchmark_name(updated)
    updated["name"] = (
        name if name.endswith("-migration-check") else f"{name}-migration-check"
    )
    return updated


def apply_environment(config: dict[str, Any], name: str | None) -> dict[str, Any]:
    if not name:
        return config
    environments = config.get("environments", {})
    if not isinstance(environments, dict):
        raise ValueError("'environments' must be an object")  # noqa: TRY004
    if name not in environments:
        raise ValueError(f"unknown environment {name!r}")
    updated = copy.deepcopy(config)
    overlay = environments[name]
    if not isinstance(overlay, dict):
        raise ValueError(f"environments.{name} must be an object")  # noqa: TRY004
    for key, value in overlay.items():
        updated[key] = copy.deepcopy(value)
    validate_config_shape(updated)
    return updated


def apply_model_aliases(config: dict[str, Any]) -> dict[str, Any]:
    aliases = config.get("aliases", {})
    if not aliases:
        return config
    updated = copy.deepcopy(config)
    resolved = []
    for model in updated.get("models", []):
        if isinstance(model, str):
            if model not in aliases:
                raise ValueError(f"unknown model alias {model!r}")
            resolved.append(copy.deepcopy(aliases[model]))
        else:
            resolved.append(model)
    updated["models"] = resolved
    return updated


def apply_provider_presets(config: dict[str, Any]) -> dict[str, Any]:
    presets = [str(preset) for preset in config.get("presets", [])]
    if not presets:
        return config
    unknown = sorted(set(presets) - SUPPORTED_PRESETS)
    if unknown:
        raise ValueError(f"unknown presets: {', '.join(unknown)}")

    updated = copy.deepcopy(config)
    updated["request"] = expand_presets(updated.get("request", {}), presets)
    return updated


def filter_changed_models(
    models: list[dict[str, Any]], previous: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    seen = {
        (model.get("provider", "openai_compatible"), model["model"])
        for model in previous
    }
    return [
        model
        for model in models
        if (model.get("provider", "openai_compatible"), model["model"]) not in seen
    ]


def _prompt_matrix(result: dict[str, Any]) -> str:
    """One column from the model summary, for a run without test profiles."""
    lines = ["| Model | prompt |", "|---|---:|"]
    for model in result["models"]:
        summary = model.get("summary", {})
        rate = summary.get("valid_output_rate", summary.get("success_rate"))
        lines.append(
            f"| {model['name']} | {'n/a' if rate is None else f'{rate:.0%}'} |"
        )
    return "\n".join(lines) + "\n"


def matrix_report(result: dict[str, Any]) -> str:
    profile_names = []
    for model in result["models"]:
        for profile in model.get("profiles", []):
            if profile["name"] not in profile_names:
                profile_names.append(profile["name"])
    if not profile_names:
        return _prompt_matrix(result)
    lines = [
        "| Model | " + " | ".join(profile_names) + " |",
        "|---|" + "|".join("---:" for _ in profile_names) + "|",
    ]
    for model in result["models"]:
        by_name = {profile["name"]: profile for profile in model.get("profiles", [])}
        values = []
        for name in profile_names:
            profile = by_name.get(name)
            if not profile:
                values.append("n/a")
            else:
                rate = profile["summary"].get(
                    "valid_output_rate", profile["summary"].get("success_rate", 0)
                )
                values.append(f"{rate:.0%}")
        lines.append(f"| {model['name']} | " + " | ".join(values) + " |")
    return "\n".join(lines) + "\n"


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))
