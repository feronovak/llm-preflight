from __future__ import annotations

import copy
from typing import Any

SUPPORTED_PRESETS = {"json", "no-reasoning", "low-latency", "structured"}


class PresetLimit(int):
    """An output limit a preset filled, so it can give way to an explicit one."""


def is_preset_limit(request: dict[str, Any], presets: Any) -> bool:
    """Whether `request` holds a limit that `presets` fill again on load. Read
    back as a plain number, it would pass for the owner's own."""
    filled = isinstance(request.get("max_output_tokens"), PresetLimit)
    return filled and bool({"low-latency", "structured"} & set(presets or []))


def saved_config(config: dict[str, Any]) -> dict[str, Any]:
    """A prepared config to write as a config file, without such a limit."""
    request = config.get("request")
    if request is None or not is_preset_limit(request, config.get("presets")):
        return config
    kept = {key: value for key, value in request.items() if key != "max_output_tokens"}
    return {**config, "request": kept}


def preset_warnings(
    config: dict[str, Any], models: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """Return comparability warnings implied by the selected request presets."""
    presets = {str(preset) for preset in config.get("presets", [])}
    if not {"json", "structured"} & presets:
        return []
    return [
        {
            "provider": "anthropic",
            "model": model["model"],
            "message": (
                "the json preset cannot request Anthropic JSON mode; compare its "
                "results cautiously with providers using native JSON mode"
            ),
        }
        for model in models
        if model.get("provider") == "anthropic"
    ]


def _setdefault_nested(
    target: dict[str, Any], path: tuple[str, ...], value: Any
) -> None:
    current = target
    for depth, key in enumerate(path[:-1], 1):
        current = current.setdefault(key, {})
        if not isinstance(current, dict):
            name = ".".join(("request.provider_options", *path[:depth]))
            raise ValueError(f"'{name}' must be an object to take a preset")  # noqa: TRY004
    current.setdefault(path[-1], copy.deepcopy(value))


def expand_presets(request: dict[str, Any], presets: list[str]) -> dict[str, Any]:
    names = [str(preset) for preset in presets]
    unknown = sorted(set(names) - SUPPORTED_PRESETS)
    if unknown:
        raise ValueError(f"unknown presets: {', '.join(unknown)}")

    expanded: list[str] = []
    for preset in names:
        expanded.extend(
            ["json", "no-reasoning", "low-latency"]
            if preset == "structured"
            else [preset]
        )

    updated = copy.deepcopy(request)
    provider_options = updated.setdefault("provider_options", {})

    if "json" in expanded:
        for provider in (
            "openai",
            "openai_compatible",
            "xai",
            "openrouter",
            "deepseek",
            "qwen",
            "zai",
            "moonshot",
            "minimax",
            "mistral",
            "cohere",
        ):
            _setdefault_nested(
                provider_options,
                (provider, "response_format"),
                {"type": "json_object"},
            )
        _setdefault_nested(
            provider_options,
            ("gemini", "generationConfig", "responseMimeType"),
            "application/json",
        )

    if "no-reasoning" in expanded:
        _setdefault_nested(provider_options, ("openrouter", "include_reasoning"), False)
        _setdefault_nested(
            provider_options,
            ("openrouter", "reasoning"),
            {"enabled": False},
        )
        _setdefault_nested(
            provider_options,
            ("gemini", "generationConfig", "thinkingConfig", "includeThoughts"),
            False,
        )

    if "low-latency" in expanded:
        updated.setdefault("temperature", 0)
        if "max_tokens" not in updated:
            updated.setdefault("max_output_tokens", PresetLimit(256))

    return updated
