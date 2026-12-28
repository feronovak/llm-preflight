from __future__ import annotations

import copy
from typing import Any

from .providers import PROVIDER_OPTION_SECTIONS

SUPPORTED_PRESETS = {"json", "no-reasoning", "low-latency", "structured"}


class PresetLimit(int):
    """An output limit a preset filled, so it can give way to an explicit one."""


def is_preset_limit(request: dict[str, Any], presets: Any) -> bool:
    """Whether `request` holds a limit that `presets` fill again on load. Read
    back as a plain number, it would pass for the owner's own."""
    filled = isinstance(request.get("max_output_tokens"), PresetLimit)
    return filled and bool({"low-latency", "structured"} & set(presets or []))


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
            raise ValueError(f"'{name}' must be an object to take a preset")  # noqa: TRY004 - callers catch ValueError
    current.setdefault(path[-1], copy.deepcopy(value))


def _option_defaults(presets: list[str]) -> list[tuple[tuple[str, ...], Any]]:
    """The ``provider_options`` paths the presets fill, with their values."""
    defaults: list[tuple[tuple[str, ...], Any]] = []
    if "json" in presets:
        defaults.extend(
            ((provider, "response_format"), {"type": "json_object"})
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
            )
        )
        defaults.append(
            (("gemini", "generationConfig", "responseMimeType"), "application/json")
        )
    if "no-reasoning" in presets:
        defaults += [
            (("openrouter", "include_reasoning"), False),
            (("openrouter", "reasoning"), {"enabled": False}),
            (
                ("gemini", "generationConfig", "thinkingConfig", "includeThoughts"),
                False,
            ),
        ]
    return defaults


def _apply_defaults(
    provider_options: dict[str, Any], defaults: list[tuple[tuple[str, ...], Any]]
) -> None:
    """Fill the preset paths that the request leaves unset.

    A preset writes provider sections, and then only ``all`` and the provider's
    section are sent. So options written directly move to ``all`` and into every
    section a preset can fill. That keeps them ahead of the preset, also of one
    a prompt names later. Where ``all`` already holds a setting a preset fills,
    the preset starts from it.
    """
    if defaults and not provider_options.keys() & PROVIDER_OPTION_SECTIONS:
        _move_to_sections(provider_options, defaults)
    _copy_from_all(provider_options, defaults)
    for path, value in defaults:
        _setdefault_nested(provider_options, path, value)


def _copy_from_all(
    provider_options: dict[str, Any], defaults: list[tuple[tuple[str, ...], Any]]
) -> None:
    """Copy what ``all`` holds into each section a preset fills and that lacks it.

    A section's key replaces the same key under ``all`` when sent, so a preset
    value written there alone would hide the owner's.
    """
    common = provider_options.get("all")
    if not isinstance(common, dict):
        return
    hidden = []
    for (section, *keys), value in defaults:
        own = provider_options.get(section, {})
        if keys[0] in common and isinstance(own, dict) and keys[0] not in own:
            # An error here names the option under ``all``, before any copy.
            _setdefault_nested({"all": copy.deepcopy(common)}, ("all", *keys), value)
            hidden.append((section, keys[0]))
    for section, key in hidden:
        provider_options.setdefault(section, {})[key] = copy.deepcopy(common[key])


def _move_to_sections(
    provider_options: dict[str, Any], defaults: list[tuple[tuple[str, ...], Any]]
) -> None:
    direct = dict(provider_options)
    if not direct:
        return
    # An error here names the option as written, without a section.
    for path, value in defaults:
        _setdefault_nested(copy.deepcopy(direct), path[1:], value)
    provider_options.clear()
    provider_options["all"] = direct
    for path, _ in _option_defaults(["json", "no-reasoning"]):
        provider_options.setdefault(path[0], copy.deepcopy(direct))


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
    _apply_defaults(provider_options, _option_defaults(expanded))

    if "low-latency" in expanded:
        updated.setdefault("temperature", 0)
        if "max_tokens" not in updated:
            updated.setdefault("max_output_tokens", PresetLimit(256))

    return updated
