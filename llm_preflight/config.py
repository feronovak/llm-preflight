"""Settings: loading a config, checking it, and the modes that reshape it."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, TypeGuard

from . import constants
from .catalog import duplicate_model_entry_error
from .contracts import (
    profile_request_options,
    validate_contract_config,
    validate_output_schema,
    validation_evaluator,
)
from .images import prepare_image_inputs
from .presets import SUPPORTED_PRESETS, expand_presets
from .profiles import PROFILE_ALIASES, normalize_profile_selector, select_profiles
from .redaction import redact_secrets


def require_prompt_selection(config: dict[str, Any], profiles: Any) -> None:
    """Refuse a config with no top-level prompt when no test is selected, and
    one whose `prompt` is a list or an object."""
    if "prompt" not in config and not profiles:
        raise ValueError(
            "select a custom prompt before running the benchmark: use "
            "--prompt NAME or --tests NAME,..., or set 'profiles' in the config"
        )
    require_text_prompt(config.get("prompt"))


def require_text_prompt(prompt: Any) -> None:
    """Refuse a prompt that is a list or an object."""
    if isinstance(prompt, (list, dict)):
        kind = type(prompt).__name__
        raise ValueError(f"'prompt' must be a string, got {kind}")  # noqa: TRY004


def _is_string_list(value: Any) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _reject_number_or_boolean(config: dict[str, Any], key: str, expected: str) -> None:
    value = config.get(key)
    if isinstance(value, (bool, int, float)):
        raise ValueError(f"'{key}' must be {expected}, got {type(value).__name__}")  # noqa: TRY004


_CONTAINER = (list, dict)


def _reject_unusable_values(config: dict[str, Any]) -> None:
    """Name a discovery, provider, timeout or retry value that no run can read."""
    _reject_number_or_boolean(config, "discovery", "a list")
    for label, entry in _config_routes(config):
        if isinstance(entry.get("provider"), _CONTAINER):
            raise ValueError(f"'{label}.provider' must be a string")  # noqa: TRY004
    if isinstance(config.get("timeout_seconds"), _CONTAINER):
        raise ValueError("'timeout_seconds' must be a number")  # noqa: TRY004
    prompts = config.get("prompts")
    for owner in [config, *(prompts if isinstance(prompts, list) else [])]:
        request = owner.get("request") if isinstance(owner, dict) else None
        retry = request.get("retry") if isinstance(request, dict) else None
        if isinstance(retry, dict) and isinstance(
            retry.get("max_attempts"), _CONTAINER
        ):
            raise ValueError("'retry.max_attempts' must be a number")  # noqa: TRY004


def _config_routes(config: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Each model entry, referenced alias and discovery source that is an object."""
    aliases = config.get("aliases")
    routes: list[tuple[str, Any]] = []
    for index, entry in enumerate(config.get("models") or []):
        if isinstance(entry, str) and isinstance(aliases, dict):
            routes.append((f"aliases.{entry}", aliases.get(entry)))
        else:
            routes.append((f"models[{index}]", entry))
    for index, source in enumerate(config.get("discovery") or []):
        routes.append((f"discovery[{index}]", source))
    return [(label, entry) for label, entry in routes if isinstance(entry, dict)]


def validate_prompt_type(config: dict[str, Any]) -> None:
    """Raise a config error when the prompt that runs is a number or boolean."""
    _reject_number_or_boolean(config, "prompt", "a string")


def _drop_null_prompt(config: dict[str, Any]) -> None:
    """Remove a null `prompt` beside `prompts`, so it reads as not set. A null
    `prompt` alone still loads."""
    if config.get("prompts") and config.get("prompt", ...) is None:
        del config["prompt"]


def benchmark_name(config: dict[str, Any]) -> str:
    """The config's `name` as text. Any JSON value loads, so a result can hold it."""
    name = config.get("name")
    return "llm-benchmark" if name is None else str(redact_secrets(name))


def validate_config_shape(config: Any) -> None:
    """Raise a config error naming the field when a config key has the wrong type.

    Only values that failed with a traceback are rejected; falsy and iterable
    values that earlier versions accepted still load. A null `prompt` beside
    `prompts` is removed.
    """
    if not isinstance(config, dict):
        raise ValueError(f"config must be a JSON object, got {type(config).__name__}")  # noqa: TRY004
    _drop_null_prompt(config)
    _reject_number_or_boolean(config, "models", "a list")
    _reject_unusable_values(config)
    profiles = config.get("profiles")
    if profiles and not (
        isinstance(profiles, str) or (_is_string_list(profiles) and all(profiles))
    ):
        raise ValueError("'profiles' must be a string or a list of strings")
    presets = config.get("presets", [])
    if not (isinstance(presets, (str, dict)) or _is_string_list(presets)):
        raise ValueError(
            f"'presets' must be a list of strings, got {type(presets).__name__}"
        )


def load_config(path: Path) -> dict[str, Any]:
    config = json.loads(path.read_text(encoding="utf-8"))
    validate_config_shape(config)
    config_dir = path.parent.resolve()
    prompts = config.get("prompts", [])
    if "prompt" not in config and not prompts:
        raise ValueError("config requires 'prompt' or 'prompts'")
    if not isinstance(prompts, list):
        raise ValueError("'prompts' must be a list")  # noqa: TRY004
    prompt_names = []
    for index, prompt in enumerate(prompts):
        if not isinstance(prompt, dict):
            raise ValueError(f"prompts[{index}] must be an object")  # noqa: TRY004
        if not isinstance(prompt.get("name"), str) or not prompt["name"]:
            raise ValueError(f"prompts[{index}] requires 'name'")
        if "prompt_file" in prompt:
            if "prompt" in prompt:
                raise ValueError(
                    f"prompts[{index}] must use either 'prompt' or 'prompt_file'"
                )
            prompt_file = prompt["prompt_file"]
            if not isinstance(prompt_file, str) or not prompt_file:
                raise ValueError(f"prompts[{index}] requires a non-empty 'prompt_file'")
            prompt_path = Path(prompt_file)
            if prompt_path.is_absolute():
                raise ValueError(f"prompts[{index}].prompt_file must be relative")
            resolved_prompt_path = (config_dir / prompt_path).resolve()
            if config_dir != resolved_prompt_path and config_dir not in (
                resolved_prompt_path.parents
            ):
                raise ValueError(
                    f"prompts[{index}].prompt_file must stay within the config directory"
                )
            if not resolved_prompt_path.is_file():
                raise ValueError(
                    f"prompts[{index}].prompt_file does not exist or is not a file"
                )
            prompt["prompt"] = resolved_prompt_path.read_text(encoding="utf-8")
        if not isinstance(prompt.get("prompt"), str) or not prompt["prompt"]:
            raise ValueError(f"prompts[{index}] requires a non-empty 'prompt'")
        prompt_names.append(prompt["name"])
    if len(prompt_names) != len(set(prompt_names)):
        raise ValueError("custom prompt names must be unique")
    if not config.get("models") and not config.get("discovery"):
        raise ValueError("config requires 'models' or 'discovery'")
    aliases = config.get("aliases", {})
    for index, model in enumerate(config.get("models", [])):
        if isinstance(model, str):
            if model not in aliases:
                raise ValueError(f"models[{index}] references unknown alias {model!r}")
            continue
        if not isinstance(model, dict) or "model" not in model:
            raise ValueError(f"models[{index}] requires 'model'")
    _prepare_config_image_inputs(config, config_dir)
    return config


def _prepare_config_image_inputs(
    config: dict[str, Any], base_dir: Path | None = None
) -> None:
    if base_dir is None and isinstance(config.get("_config_dir"), str):
        base_dir = Path(config["_config_dir"])
    request = config.get("request")
    if request is not None:
        if not isinstance(request, dict):
            raise ValueError("request must be an object")
        if request.get("input_images") and base_dir is not None:
            config["_config_dir"] = str(base_dir)
        prepare_image_inputs(request, base_dir, "request")
    for index, prompt in enumerate(config.get("prompts", [])):
        if isinstance(prompt, dict) and "request" in prompt:
            if not isinstance(prompt["request"], dict):
                raise ValueError(f"prompts[{index}].request must be an object")
            if prompt["request"].get("input_images") and base_dir is not None:
                config["_config_dir"] = str(base_dir)
            prepare_image_inputs(
                prompt["request"], base_dir, f"prompts[{index}].request"
            )


def _prompt_presets(prompt: dict[str, Any]) -> list[str]:
    """A prompt's `presets` as a list; falsy is unset, a number is a config error."""
    presets = prompt.get("presets") or []
    if isinstance(presets, (int, float)):
        raise ValueError(  # noqa: TRY004
            f"'presets' of prompt {prompt['name']!r} must be a list of strings, "
            f"got {type(presets).__name__}"
        )
    return list(presets)


def select_custom_prompt(config: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [prompt for prompt in config.get("prompts", []) if prompt["name"] == name]
    if not matches:
        available = ", ".join(prompt["name"] for prompt in config.get("prompts", []))
        suffix = f"; choose {available}" if available else ""
        raise ValueError(f"unknown custom prompt {name!r}{suffix}")
    prompt = matches[0]
    selected = dict(config)
    selected["prompt_name"] = name
    selected["prompt"] = prompt["prompt"]
    # Same merge as the prompt under --tests: prompt fields replace the parent
    # request, then prompt presets and top-level presets fill only keys left unset.
    presets = _prompt_presets(prompt)
    if "request" in prompt or presets or prompt.get("system_prompt"):
        selected["request"] = profile_request_options(
            dict(selected.get("request") or {}),
            {
                "_custom_prompt": True,
                "request": prompt.get("request") or {},
                "presets": presets,
                "system_prompt": prompt.get("system_prompt"),
            },
            selected.get("presets"),
        )
    # Configured `profiles` run instead of this prompt. While one of them takes
    # the top-level rule, this prompt's rule and fixtures must not replace it.
    if not _profiles_take_top_level_validation(config):
        if prompt.get("validation") is not None:
            selected["validation"] = dict(prompt["validation"])
            selected.pop("validation_fixtures", None)
        if "validation_fixtures" in prompt:
            selected["validation_fixtures"] = list(prompt["validation_fixtures"])
    return selected


def _profiles_take_top_level_validation(config: dict[str, Any]) -> bool:
    """Whether a custom prompt in the configured `profiles` has no rule of its own."""
    configured = config.get("profiles")
    if not configured:
        return False
    selector = normalize_profile_selector(profile_selector_text(configured))
    return any(
        prompt["name"] in selector.split(",") and prompt.get("validation") is None
        for prompt in config.get("prompts", [])
    )


def custom_prompt_profile(
    prompt: dict[str, Any], default_validation: dict[str, Any] | None = None
) -> dict[str, Any]:
    # As under --prompt, a prompt without its own rule takes the top-level one.
    validation = prompt.get("validation")
    inherited = validation is None and bool(default_validation)
    if inherited:
        validation = default_validation
    profile = {
        # Explicit request values win over this prompt's presets; a built-in
        # test's presets replace them instead (see profile_request_options).
        "_custom_prompt": True,
        "name": prompt["name"],
        "description": prompt.get("description", "Custom prompt test."),
        "cases": [
            {
                "id": prompt["name"],
                "prompt": prompt["prompt"],
                "evaluator": validation_evaluator(validation),
            }
        ],
    }
    if inherited:
        profile["_inherits_validation"] = True
    if "request" in prompt:
        profile["request"] = dict(prompt["request"])
    presets = _prompt_presets(prompt)
    if "presets" in prompt:
        profile["presets"] = presets
    if prompt.get("system_prompt"):
        profile["system_prompt"] = prompt["system_prompt"]
    return profile


def profile_selector_text(selector: str | list[str]) -> str:
    """A configured `profiles` value, a list or a comma-separated string, as one selector."""
    return ",".join(selector) if isinstance(selector, list) else str(selector)


def canonical_test_selector(selector: str) -> str:
    """Test names as one comparable selector: legacy names mapped, each once, sorted."""
    return ",".join(sorted(set(normalize_profile_selector(selector).split(","))))


def select_test_profiles(config: dict[str, Any], selector: str) -> list[dict[str, Any]]:
    requested = list(dict.fromkeys(normalize_profile_selector(selector).split(",")))
    builtins_all = select_profiles("all")
    builtin_names = [profile["name"] for profile in builtins_all]
    prompt_names = [prompt["name"] for prompt in config.get("prompts", [])]
    duplicates = sorted({name for name in prompt_names if prompt_names.count(name) > 1})
    collisions = sorted(set(prompt_names) & set(builtin_names))
    if duplicates:
        raise ValueError(f"duplicate custom prompt names: {', '.join(duplicates)}")
    if collisions:
        raise ValueError(
            f"custom prompt names collide with built-in profiles: {', '.join(collisions)}"
        )
    custom_profiles = {
        prompt["name"]: custom_prompt_profile(prompt, config.get("validation"))
        for prompt in config.get("prompts", [])
    }
    if requested == ["all"]:
        return builtins_all
    unknown = sorted(set(requested) - set(builtin_names) - set(custom_profiles))
    if unknown:
        available = ", ".join([*builtin_names, *custom_profiles])
        raise ValueError(
            f"unknown profiles: {', '.join(unknown)}; choose all or {available}"
        )
    builtins = [profile for profile in builtins_all if profile["name"] in requested]
    customs = [custom_profiles[name] for name in requested if name in custom_profiles]
    return [*builtins, *customs]


def selected_profiles(
    config: dict[str, Any], profile_selector: str | None
) -> list[dict[str, Any]]:
    """The test profiles a run sends: the selector's, else the configured ones;
    none for a run of the top-level prompt."""
    configured = config.get("profiles")
    if profile_selector is None and configured:
        profile_selector = profile_selector_text(configured)
    return select_test_profiles(config, profile_selector) if profile_selector else []


def run_counts(config: dict[str, Any]) -> tuple[int, int, int]:
    """`warmups`, `repetitions` and `suite_repetitions` with their defaults.

    A negative count is refused: the runner would send nothing for it while the
    request and cost caps subtracted it. A value `int()` cannot read, such as
    `null` or an infinite number, is refused with the same message.
    """
    counts = []
    for field, default in (
        ("warmups", 1),
        ("repetitions", 5),
        ("suite_repetitions", 1),
    ):
        raw = config.get(field, default)
        error = f"'{field}' must be a non-negative integer, got {json.dumps(raw)}"
        try:
            value = int(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(error) from exc
        if value < 0:
            raise ValueError(error)
        counts.append(value)
    return counts[0], counts[1], counts[2]


def run_concurrency(config: dict[str, Any]) -> int:
    """`concurrency` with its default; below 1, or a value `int()` cannot read,
    is refused because a thread pool needs at least one worker."""
    raw = config.get("concurrency", 1)
    error = f"'concurrency' must be an integer of at least 1, got {json.dumps(raw)}"
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(error) from exc
    if value < 1:
        raise ValueError(error)
    return value


def run_repetitions(config: dict[str, Any], profiles: list[dict[str, Any]]) -> int:
    """How many times a run sends each prompt: `suite_repetitions` for test
    profiles, `repetitions` for the top-level prompt."""
    _, repetitions, suite_repetitions = run_counts(config)
    return suite_repetitions if profiles else repetitions


def _validate_regex(pattern: Any, location: str) -> None:
    if not isinstance(pattern, str):
        raise ValueError(f"{location} must be a string")  # noqa: TRY004
    try:
        re.compile(pattern)
    except (re.error, OverflowError) as exc:
        raise ValueError(f"{location} is not a valid regex: {exc}") from exc
    except RecursionError as exc:
        raise ValueError(f"{location} is not a valid regex: nested too deeply") from exc


def _validate_stop_on(config: dict[str, Any]) -> None:
    """Refuse a stop rule the run would silently never apply."""
    stop_on = config.get("stop_on")
    if stop_on and stop_on not in ("none", *constants.STOP_ON_MODES):
        raise ValueError(
            f"'stop_on' must be one of {', '.join(constants.STOP_ON_MODES)}, "
            f"got {json.dumps(stop_on)}"
        )


def validate_config_validations(config: dict[str, Any]) -> None:
    """Reject unsupported validation keys and negative run counts before
    planning or spending requests."""
    run_counts(config)
    run_concurrency(config)
    _validate_stop_on(config)
    _prepare_config_image_inputs(config)
    duplicate = duplicate_model_entry_error(config.get("models", []))
    if duplicate:
        raise ValueError(duplicate)

    def validate_rules(validation: Any, location: str) -> None:
        if validation is None:
            return
        if not isinstance(validation, dict):
            raise ValueError(f"{location} must be an object")  # noqa: TRY004
        allowed = {
            "contains",
            "regex",
            "json_schema",
            "json_set",
            "exact",
            "allow_fenced_json",
            "json_object",
            "json_array",
            "no_markdown",
            "exact_count",
            "allowed_values",
            "numeric_answer",
            "numeric_tolerance",
            "max_chars",
            "consumer",
            "golden",
        }
        unknown = sorted(set(validation) - allowed)
        if unknown:
            raise ValueError(f"unknown validation keys: {', '.join(unknown)}")
        if "json_schema" in validation:
            validate_output_schema(validation["json_schema"], f"{location}.json_schema")
        if "json_set" in validation:
            json_set = validation["json_set"]
            if (
                not isinstance(json_set, dict)
                or set(json_set) != {"key", "expected"}
                or not isinstance(json_set["key"], str)
                or not json_set["key"]
                or not isinstance(json_set["expected"], list)
            ):
                raise ValueError(f"{location}.json_set requires key and expected array")
            expected_values = {
                json.dumps(value, sort_keys=True) for value in json_set["expected"]
            }
            if len(expected_values) != len(json_set["expected"]):
                raise ValueError(
                    f"{location}.json_set.expected must not contain duplicates"
                )
        if "contains" in validation and (
            not isinstance(validation["contains"], str) or not validation["contains"]
        ):
            raise ValueError(f"{location}.contains must be a non-empty string")
        if "regex" in validation:
            _validate_regex(validation["regex"], f"{location}.regex")
        if "golden" in validation and (
            not isinstance(validation["golden"], str) or not validation["golden"]
        ):
            raise ValueError(f"{location}.golden must be a non-empty string")
        for key in ("json_object", "json_array", "no_markdown"):
            if key in validation and not isinstance(validation[key], bool):
                raise ValueError(f"{location}.{key} must be a boolean")
        if validation.get("json_object") and validation.get("json_array"):
            raise ValueError(
                f"{location} cannot require both json_object and json_array"
            )
        if "exact_count" in validation:
            if (
                isinstance(validation["exact_count"], bool)
                or not isinstance(validation["exact_count"], int)
                or validation["exact_count"] < 0
            ):
                raise ValueError(
                    f"{location}.exact_count must be a non-negative integer"
                )
            if not validation.get("json_array"):
                raise ValueError(f"{location}.exact_count requires json_array")
        if "allowed_values" in validation and (
            not isinstance(validation["allowed_values"], list)
            or not validation["allowed_values"]
            or any(
                not isinstance(value, str) or not value
                for value in validation["allowed_values"]
            )
        ):
            raise ValueError(
                f"{location}.allowed_values must be a non-empty list of strings"
            )
        if "numeric_answer" in validation and (
            isinstance(validation["numeric_answer"], bool)
            or not isinstance(validation["numeric_answer"], int | float)
        ):
            raise ValueError(f"{location}.numeric_answer must be a number")
        if "numeric_tolerance" in validation:
            if "numeric_answer" not in validation:
                raise ValueError(
                    f"{location}.numeric_tolerance requires numeric_answer"
                )
            if (
                isinstance(validation["numeric_tolerance"], bool)
                or not isinstance(validation["numeric_tolerance"], int | float)
                or validation["numeric_tolerance"] < 0
            ):
                raise ValueError(
                    f"{location}.numeric_tolerance must be a non-negative number"
                )
        if "max_chars" in validation and (
            isinstance(validation["max_chars"], bool)
            or not isinstance(validation["max_chars"], int)
            or validation["max_chars"] < 0
        ):
            raise ValueError(f"{location}.max_chars must be a non-negative integer")
        if "allow_fenced_json" in validation:
            if not any(
                validation.get(key)
                for key in ("json_schema", "json_set", "json_object", "json_array")
            ):
                raise ValueError(
                    f"{location}.allow_fenced_json requires a JSON validator"
                )
            if not isinstance(validation["allow_fenced_json"], bool):
                raise ValueError(f"{location}.allow_fenced_json must be a boolean")
        if "consumer" in validation:
            if validation["consumer"] not in {
                "raw_json",
                "fenced_ok",
                "prose_tolerant",
                "first_fenced_block",
                "first_json_value",
            }:
                raise ValueError(f"{location}.consumer is not supported")
            if not any(
                validation.get(key)
                for key in ("json_schema", "json_set", "json_object", "json_array")
            ):
                raise ValueError(f"{location}.consumer requires a JSON validator")

    validate_rules(config.get("validation", {}), "validation")
    for prompt_config in config.get("prompts", []):
        validate_rules(
            prompt_config.get("validation", {}),
            f"validation for prompt {prompt_config.get('name', '<unnamed>')}",
        )
    prompt_names = [prompt.get("name") for prompt in config.get("prompts", [])]
    duplicates = sorted(
        {
            str(name)
            for name in prompt_names
            if name is not None and prompt_names.count(name) > 1
        }
    )
    if duplicates:
        raise ValueError(f"duplicate custom prompt names: {', '.join(duplicates)}")
    builtin_names = {profile["name"] for profile in select_profiles("all")}
    builtin_names.update(PROFILE_ALIASES)
    collisions = sorted(str(name) for name in prompt_names if name in builtin_names)
    if collisions:
        raise ValueError(
            "custom prompt names collide with built-in profiles: "
            + ", ".join(collisions)
        )
    validate_contract_config(config)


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


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))
