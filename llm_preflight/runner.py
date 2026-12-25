from __future__ import annotations

import copy
import functools
import hashlib
import json
import os
import platform
import re
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeGuard

from . import constants, reporting
from . import decision as decisions
from .catalog import (
    duplicate_model_entry_error,
    resolve_models,
)
from .client import create_client, needs_mistral_top_p, observed_model
from .contracts import (
    DEFAULT_REQUEST,
    check_contract,
    contract_fixtures_declared,
    foundry_route_keys,
    profile_request_options,
    provenance,
    selection_fingerprint,
    validate_contract_config,
    validate_output_schema,
    validation_evaluator,
)
from .decision import build_decision
from .eligibility import IncompatibleCatalogTypeError, assert_text_smoke_models
from .github_actions import ci_identity, valid_ci_identity
from .images import prepare_image_inputs
from .metrics import summarize
from .presets import expand_presets, preset_warnings
from .pricing import (
    estimate_sample_cost,
    pricing_coverage_report,
    pricing_freshness_report,
    resolve_pricing,
)
from .private_files import require_fcntl
from .profiles import (
    PROFILE_ALIASES,
    evaluate_consumer_response,
    evaluate_response,
    golden_expected,
    json_parsing_policy,
    normalize_golden,
    normalize_profile_selector,
    select_profiles,
)
from .redaction import mask_base_urls, redact_secrets, without_private_fields


@contextmanager
def benchmark_run_lock(output_dir: Path):
    """Prevent two processes spending money on the same result directory."""
    fcntl = require_fcntl()

    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = output_dir / ".llm-preflight.run.lock"
    descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(
                f"a benchmark is already running for {output_dir}; wait for it to finish"
            ) from exc
        yield
    finally:
        os.close(descriptor)


def _should_keep_response(config: dict[str, Any], sample: dict[str, Any]) -> bool:
    setting = config.get("save_responses", False)
    if setting is True:
        return True
    if setting == "failures":
        return not sample["ok"] or sample.get("valid_output") is False
    if isinstance(setting, int):
        return setting > 0
    return False


def _invalid_output_count(samples: list[dict[str, Any]]) -> int:
    return sum(sample.get("valid_output") is False for sample in samples)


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


def _should_stop(config: dict[str, Any], model_result: dict[str, Any]) -> bool:
    stop_on = config.get("stop_on")
    if config.get("fail_fast") and stop_on is None:
        stop_on = "any-fail"
    if stop_on == "api-error":
        return decisions.model_has_api_error(model_result)
    if stop_on == "test-fail":
        return decisions.model_has_test_failure(model_result)
    if stop_on == "any-fail":
        return decisions.model_failed(model_result)
    return False


def _add_response_preview(sample: dict[str, Any], limit: int = 240) -> None:
    response = sample.get("response")
    if (sample["ok"] and sample.get("valid_output") is not False) or not response:
        return
    preview = " ".join(str(response).split())
    sample["response_preview"] = preview[:limit]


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


def result_model_name(model: dict[str, Any]) -> str:
    """The name a result gives a model: its `name` as text, else its model ID."""
    name = model.get("name")
    return str(model.get("model") if name is None else redact_secrets(name))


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


def _run_identity() -> dict[str, str] | None:
    """The GitHub Actions run this run is part of, read before any request.

    An incomplete or malformed identity is recorded as none, never guessed;
    attest then explains why the record is local.
    """
    try:
        return ci_identity(os.environ)
    except ValueError:
        return None


def _validate(sample: dict[str, Any], validation: dict[str, Any]) -> None:
    if not sample["ok"]:
        sample["valid_output"] = False
        sample["evaluation_error"] = "request failed"
        return
    evaluator = validation_evaluator(validation)
    evaluation = evaluate_response(sample["response"], evaluator)
    sample["valid_output"] = evaluation["valid"]
    sample["evaluation_error"] = evaluation["error"]
    consumer_evaluation = evaluate_consumer_response(sample["response"], evaluator)
    if consumer_evaluation is not None:
        sample["consumer_valid_output"] = consumer_evaluation["valid"]
        sample["contract_only_failure"] = (
            not evaluation["valid"] and consumer_evaluation["valid"]
        )
        sample["consumer_rejection"] = (
            evaluation["valid"] and not consumer_evaluation["valid"]
        )
        if sample["consumer_rejection"]:
            sample["valid_output"] = False
            sample["evaluation_error"] = "declared consumer rejected response"
    if sample["ok"] and (expected := golden_expected(evaluator)) is not None:
        sample["golden_expected"] = normalize_golden(expected)
        sample["golden_observed"] = normalize_golden(sample["response"])
        sample["golden_valid"] = evaluate_response(
            sample["response"], {"type": "golden", "expected": expected}
        )["valid"]
    parsing_policy = json_parsing_policy(evaluator)
    if parsing_policy:
        sample["json_parsing_policy"] = parsing_policy
    _add_response_preview(sample)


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


def _request_exception_sample(exc: Exception) -> dict[str, Any]:
    error = str(exc)
    if isinstance(exc, IncompatibleCatalogTypeError):
        category = "incompatible_catalog_type"
    elif any(
        token in error.casefold()
        for token in ("resolve", "network", "connection", "timeout")
    ):
        category = "network"
    else:
        category = "provider_error"
    return {
        "ok": False,
        "latency_seconds": 0.0,
        "ttft_seconds": None,
        "output_tokens_per_second": None,
        "input_tokens": None,
        "output_tokens": None,
        "response_chars": 0,
        "response": "",
        "error": error,
        "attempts": 1,
        "retry_count": 0,
        "retry_reasons": [],
        "failure_category": category,
    }


def _safe_client_run(
    client: Any, prompt: str, options: dict[str, Any]
) -> dict[str, Any]:
    try:
        return client.run(prompt, options)
    except Exception as exc:  # noqa: BLE001 - provider adapters may raise arbitrary errors
        return _request_exception_sample(exc)


class _UnavailableClient:
    def __init__(self, model: dict[str, Any], error: Exception):
        self.model = {"base_url": model.get("base_url")}
        self.error = error

    def run(self, _prompt: str, _options: dict[str, Any]) -> dict[str, Any]:
        return _request_exception_sample(self.error)


def _execute(
    client: Any,
    jobs: list[tuple[dict[str, Any], dict[str, Any], int | None]],
    concurrency: int,
    save_responses: bool | str,
    on_complete: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    observe: Callable[[str, dict[str, Any], dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    samples: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = {
            pool.submit(_safe_client_run, client, case["prompt"], options): (
                case,
                level,
            )
            for case, options, level in jobs
        }
        for future in as_completed(futures):
            case, level = futures[future]
            sample = future.result()
            response = sample.get("response", "")
            evaluation = (
                evaluate_response(response, case["evaluator"])
                if sample["ok"]
                else {"score": 0.0, "valid": False, "error": "request failed"}
            )
            sample.update(
                {
                    "case_id": case["id"],
                    "quality_score": evaluation["score"],
                    "valid_output": evaluation["valid"],
                    "evaluation_error": evaluation["error"],
                }
            )
            if (
                sample["ok"]
                and (expected := golden_expected(case["evaluator"])) is not None
            ):
                sample["golden_expected"] = normalize_golden(expected)
                sample["golden_observed"] = normalize_golden(response)
                sample["golden_valid"] = evaluate_response(
                    response, {"type": "golden", "expected": expected}
                )["valid"]
            consumer_evaluation = (
                evaluate_consumer_response(response, case["evaluator"])
                if sample["ok"]
                else None
            )
            if consumer_evaluation is not None:
                sample["consumer_valid_output"] = consumer_evaluation["valid"]
                sample["contract_only_failure"] = (
                    not evaluation["valid"] and consumer_evaluation["valid"]
                )
                sample["consumer_rejection"] = (
                    evaluation["valid"] and not consumer_evaluation["valid"]
                )
                if sample["consumer_rejection"]:
                    sample["quality_score"] = 0.0
                    sample["valid_output"] = False
                    sample["evaluation_error"] = "declared consumer rejected response"
            parsing_policy = json_parsing_policy(case["evaluator"])
            if parsing_policy:
                sample["json_parsing_policy"] = parsing_policy
            _add_response_preview(sample)
            if level is not None:
                sample["concurrency"] = level
            if observe:
                observe(case["id"], case["evaluator"], dict(sample))
            failed_output = not sample["ok"] or not sample.get("valid_output", True)
            if (save_responses != "failures" and not save_responses) or (
                save_responses == "failures" and not failed_output
            ):
                sample.pop("response", None)
            samples.append(sample)
            if on_complete:
                on_complete(sample, case)
    return samples


def _profile_summary(
    samples: list[dict[str, Any]], model: dict[str, Any]
) -> dict[str, Any]:
    summary = summarize(samples, model)
    summary["quality_score"] = (
        sum(sample["quality_score"] for sample in samples) / len(samples)
        if samples
        else 0
    )
    summary["valid_output_rate"] = (
        sum(bool(sample["valid_output"]) for sample in samples) / len(samples)
        if samples
        else 0
    )
    return summary


def _profile_progress_callback(
    callback: Callable[[dict[str, Any], str], None] | None,
    profile_name: str,
) -> Callable[[dict[str, Any], dict[str, Any]], None] | None:
    if callback is None:
        return None

    def report_case(sample: dict[str, Any], case: dict[str, Any]) -> None:
        suffix = (
            f"@c{sample['concurrency']}"
            if sample.get("concurrency") is not None
            else ""
        )
        callback(sample, f"{profile_name}/{case['id']}{suffix}")

    return report_case


def _run_profiles(
    client: Any,
    model: dict[str, Any],
    profiles: list[dict[str, Any]],
    config: dict[str, Any],
    request_options: dict[str, Any],
    warmups: int,
    warmup_samples: list[dict[str, Any]],
    on_complete: Callable[[dict[str, Any], str], None] | None = None,
    keep_mistral_top_p: bool = False,
    observe: Callable[[str, dict[str, Any], dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    repetitions = run_counts(config)[2]
    save_responses = config.get("save_responses", False)
    results = []
    for profile in profiles:
        progress_callback = _profile_progress_callback(on_complete, profile["name"])
        options = profile_request_options(
            request_options,
            profile,
            config.get("presets"),
            keep_mistral_top_p=keep_mistral_top_p,
        )
        if options.get("input_images"):
            options["_image_base_dir"] = config.get("_config_dir")
        for _ in range(warmups):
            warmup_samples.append(
                _safe_client_run(client, profile["cases"][0]["prompt"], options)
            )

        if "concurrency_levels" in profile:
            samples = []
            by_concurrency = []
            for level in profile["concurrency_levels"]:
                request_count = max(repetitions, level)
                jobs = [
                    (profile["cases"][index % len(profile["cases"])], options, level)
                    for index in range(request_count)
                ]
                level_samples = _execute(
                    client,
                    jobs,
                    level,
                    save_responses=save_responses,
                    on_complete=progress_callback,
                    observe=observe,
                )
                samples.extend(level_samples)
                by_concurrency.append(
                    {
                        "concurrency": level,
                        "summary": _profile_summary(level_samples, model),
                    }
                )
        else:
            jobs = [
                (case, options, None)
                for case in profile["cases"]
                for _ in range(repetitions)
            ]
            samples = _execute(
                client,
                jobs,
                1,
                save_responses=save_responses,
                on_complete=progress_callback,
                observe=observe,
            )
            by_concurrency = None

        result = {
            "name": profile["name"],
            "description": profile["description"],
            "dataset_version": 1,
            "samples": samples,
            "summary": _profile_summary(samples, model),
        }
        if by_concurrency is not None:
            result["by_concurrency"] = by_concurrency
        results.append(result)
    return results


def _sample_cost(sample: dict[str, Any], model: dict[str, Any]) -> float | None:
    if sample.get("retry_count"):
        return None
    return estimate_sample_cost(sample, model)


def _profile_request_count(profiles: list[dict[str, Any]], repetitions: int) -> int:
    return sum(
        sum(max(repetitions, level) for level in profile["concurrency_levels"])
        if "concurrency_levels" in profile
        else len(profile["cases"]) * repetitions
        for profile in profiles
    )


def profile_request_breakdown(
    profiles: list[dict[str, Any]], repetitions: int
) -> list[dict[str, Any]]:
    breakdown = []
    for profile in profiles:
        if "concurrency_levels" in profile:
            levels = [
                (level, max(repetitions, level))
                for level in profile["concurrency_levels"]
            ]
            breakdown.append(
                {
                    "name": profile["name"],
                    "requests_per_model": sum(count for _, count in levels),
                    "details": "load levels: "
                    + ", ".join(f"c{level}={count}" for level, count in levels),
                }
            )
        else:
            count = len(profile["cases"]) * repetitions
            breakdown.append(
                {
                    "name": profile["name"],
                    "requests_per_model": count,
                    "details": f"{len(profile['cases'])} cases x {repetitions} repetitions",
                }
            )
    return breakdown


def run_benchmark(
    config: dict[str, Any],
    profile_selector: str | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    selection: Mapping[str, Any] | None = None,
    observe_sample: Callable[
        [dict[str, Any], str, dict[str, Any], dict[str, Any]], None
    ]
    | None = None,
) -> dict[str, Any]:
    """Run the benchmark and return its result.

    `selection` names the run flags that shaped `config`: `prompt`, `tests`,
    `environment`, `migration_check` and `smoke`. The result records it, with
    how many times each prompt was sent, so a gate can tell which selection the
    run checked; it holds names only, never values. The result also records
    the GitHub Actions run it ran in, if any.

    `observe_sample(model, case_id, evaluator, sample)` is an internal hook for
    the canary. It sees a copy of each measured sample, response included,
    before the runner drops the response; it cannot change the result.
    """
    identity = _run_identity()
    validate_config_validations(config)
    if contract_fixtures_declared(config) and not check_contract(config)["ok"]:
        raise ValueError(
            "validation fixtures failed; run --contract-check to inspect the contract"
        )
    warmups, repetitions, suite_repetitions = run_counts(config)
    concurrency = run_concurrency(config)
    timeout = float(config.get("timeout_seconds", 120))
    presets = [str(preset) for preset in config.get("presets") or []]
    # Presets without a request expand onto an empty one, as the CLI, the MCP
    # server and the gate do; the default request applies only without either.
    request_options = dict(config.get("request", {} if presets else DEFAULT_REQUEST))
    if presets:
        request_options = expand_presets(request_options, presets)
    # Fingerprints must cover the options actually sent. Callers that already
    # expanded presets, such as the CLI, keep the same request object.
    provenance_config = config
    if config.get("request", DEFAULT_REQUEST) != request_options:
        provenance_config = {**config, "request": copy.deepcopy(request_options)}
    if request_options.get("input_images"):
        request_options = dict(request_options)
        request_options["_image_base_dir"] = config.get("_config_dir")
    validation = config.get("validation", {})
    profiles = selected_profiles(config, profile_selector)
    require_prompt_selection(config, profiles)
    prompt = config.get("prompt", "")
    if prompt is None:
        # Refused here, before any request: there is nothing to send or hash.
        if not profiles:
            raise ValueError("'prompt' must be a string, got null")
        prompt = ""
    models_result = []
    discovery_notes: list[dict[str, str]] = []
    pricing_resolution = resolve_pricing(resolve_models(config, notes=discovery_notes))
    models = pricing_resolution["models"]
    if not models:
        raise ValueError("model discovery returned no models")
    if config.get("require_current_pricing"):
        coverage = pricing_coverage_report(models, require_current_pricing=True)
        if not coverage["enforcement_ok"]:
            raise ValueError(
                "pricing coverage is incomplete; run --pricing-check and resolve "
                "unknown, undated, or stale model prices before a paid benchmark"
            )
    assert_text_smoke_models(models)

    for model_index, model in enumerate(models, 1):
        request_total = (
            _profile_request_count(profiles, suite_repetitions)
            if profiles
            else repetitions
        )
        if progress:
            progress(
                {
                    "type": "model_start",
                    "model_index": model_index,
                    "model_total": len(models),
                    "provider": model.get("provider", "openai_compatible"),
                    "model": model["model"],
                    "request_total": request_total,
                }
            )
        client: Any
        try:
            client = create_client(model, timeout)
        except (OSError, ValueError) as exc:
            client = _UnavailableClient(model, exc)
        warmup_samples: list[dict[str, Any]] = []
        completed_requests = 0

        def report_sample(
            sample: dict[str, Any],
            phase: str,
            request_total: int = request_total,
            model: dict[str, Any] = model,
        ) -> None:
            nonlocal completed_requests
            completed_requests += 1
            if progress:
                progress(
                    {
                        "type": "request_complete",
                        "request_index": completed_requests,
                        "request_total": request_total,
                        "phase": phase,
                        "status": "ok" if sample["ok"] else "error",
                        "input_tokens": sample.get("input_tokens"),
                        "output_tokens": sample.get("output_tokens"),
                        "estimated_cost_usd": _sample_cost(sample, model),
                        "error": redact_secrets(sample.get("error")),
                        "valid_output": sample.get("valid_output"),
                        "evaluation_error": redact_secrets(
                            sample.get("evaluation_error")
                        ),
                        "json_parsing_policy": sample.get("json_parsing_policy"),
                        "response_preview": redact_secrets(
                            sample.get("response_preview")
                        ),
                    }
                )

        profile_results = (
            _run_profiles(
                client,
                model,
                profiles,
                config,
                request_options,
                warmups,
                warmup_samples,
                on_complete=report_sample,
                keep_mistral_top_p=needs_mistral_top_p(models),
                observe=(
                    functools.partial(observe_sample, model) if observe_sample else None
                ),
            )
            if profiles
            else []
        )
        if profiles:
            samples = [
                sample
                for profile_result in profile_results
                for sample in profile_result["samples"]
            ]
        else:
            for _ in range(warmups):
                warmup_samples.append(_safe_client_run(client, prompt, request_options))
            samples = []
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                futures = [
                    pool.submit(_safe_client_run, client, prompt, request_options)
                    for _ in range(repetitions)
                ]
                for future in as_completed(futures):
                    sample = future.result()
                    _validate(sample, validation)
                    if observe_sample:
                        observe_sample(
                            model,
                            str(config.get("prompt_name") or "prompt"),
                            validation_evaluator(validation),
                            dict(sample),
                        )
                    report_sample(sample, config.get("prompt_name", "config-prompt"))
                    if not _should_keep_response(config, sample):
                        sample.pop("response", None)
                    samples.append(sample)
        model_result = {
            "name": result_model_name(model),
            "model": model["model"],
            "provider": model.get("provider", "openai_compatible"),
            # What the provider said answered, warmups included; never inferred.
            "observed_model": observed_model(
                sample.get("observed_model") for sample in [*samples, *warmup_samples]
            ),
            "base_url": client.model["base_url"],
            **foundry_route_keys(model),
            "capabilities": model.get("capabilities", {}),
            "context_length": model.get("context_length"),
            "max_output_tokens": model.get("max_output_tokens"),
            "catalog_metadata": model.get("catalog_metadata"),
            "samples": samples,
            "summary": summarize(samples, model),
            "warmup_summary": summarize(warmup_samples, model),
        }
        if profiles:
            model_result["profiles"] = profile_results
        models_result.append(model_result)
        if progress:
            progress(
                {
                    "type": "model_complete",
                    "model": model["model"],
                    **{
                        key: model_result["summary"][key]
                        for key in (
                            "requests",
                            "successful",
                            "failed",
                            "input_tokens",
                            "output_tokens",
                            "estimated_cost_usd",
                        )
                    },
                    "invalid_outputs": _invalid_output_count(samples),
                }
            )
        if _should_stop(config, model_result):
            break

    summaries = [
        model[summary]
        for model in models_result
        for summary in ("summary", "warmup_summary")
        if model[summary]["requests"] > 0
    ]
    costs = [summary["estimated_cost_usd"] for summary in summaries]
    known_costs = [
        summary["priced_cost_usd"]
        for summary in summaries
        if summary["priced_cost_usd"] is not None
    ]
    cost_coverage = {
        field: sum(summary["cost_coverage"][field] for summary in summaries)
        for field in (
            "known_requests",
            "missing_usage_requests",
            "missing_price_requests",
            "unobserved_retry_requests",
        )
    }
    unpriced_models = [
        {
            "name": model["name"],
            "provider": model["provider"],
            "model": model["model"],
        }
        for model in models_result
        if any(
            model[summary]["cost_coverage"]["missing_price_requests"] > 0
            for summary in ("summary", "warmup_summary")
        )
    ]
    cost_confidence = (
        "complete"
        if all(cost is not None for cost in costs)
        else "partial"
        if known_costs
        else "unknown"
    )
    result = {
        "schema_version": 1,
        "run_id": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "benchmark": benchmark_name(config),
        "prompt_name": config.get("prompt_name"),
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "prompt_chars": len(prompt),
        "settings": {
            "repetitions": repetitions,
            "warmups": warmups,
            "concurrency": concurrency,
            "timeout_seconds": timeout,
            "request": without_private_fields(request_options),
            "profiles": [profile["name"] for profile in profiles],
            "suite_repetitions": suite_repetitions,
        },
        "selection": {
            "prompt": None,
            "tests": None,
            "environment": None,
            "migration_check": False,
            "smoke": False,
            **(selection or {}),
            "repetitions": run_repetitions(config, profiles),
        },
        "ci": identity,
        "environment": {
            "hostname": platform.node(),
            "python": platform.python_version(),
        },
        "models": models_result,
        "pricing_ledger": pricing_resolution["ledger"],
        "pricing_fingerprint": pricing_resolution["fingerprint"],
        "provenance": provenance(
            provenance_config, models, pricing_resolution["fingerprint"], profiles
        ),
        "pricing_warnings": pricing_freshness_report(
            models,
            enforce_override_freshness=bool(config.get("require_current_pricing")),
        )["warnings"],
        "pricing_coverage": pricing_coverage_report(
            models, require_current_pricing=bool(config.get("require_current_pricing"))
        ),
        "configuration_warnings": [
            *preset_warnings(config, models),
            *discovery_notes,
        ],
        "source_config": redact_secrets(without_private_fields(config)),
        "total_input_tokens": sum(
            model[summary]["input_tokens"]
            for model in models_result
            for summary in ("summary", "warmup_summary")
        ),
        "total_output_tokens": sum(
            model[summary]["output_tokens"]
            for model in models_result
            for summary in ("summary", "warmup_summary")
        ),
        "total_estimated_cost_usd": (
            sum(known_costs) if cost_confidence == "complete" else None
        ),
        "priced_cost_usd": sum(known_costs) if known_costs else None,
        "cost_confidence": cost_confidence,
        "cost_coverage": cost_coverage,
        "usage_coverage": {
            field: sum(summary["usage_coverage"][field] for summary in summaries)
            for field in ("input_tokens", "output_tokens")
        },
        "unpriced_models": unpriced_models,
    }
    if config.get("_source_config_path"):
        result["source_config_path"] = config["_source_config_path"]
    result["decision"] = build_decision(result)
    recorded = result["selection"]
    result["selection_sha256"] = selection_fingerprint(
        {
            "prompt": recorded["prompt"],
            "tests": recorded["tests"],
            "environment": recorded["environment"],
            "migrationCheck": recorded["migration_check"],
            "smoke": recorded["smoke"],
            "repetitions": recorded["repetitions"],
        }
    )
    return redact_result(result)


def redact_result(result: dict[str, Any]) -> dict[str, Any]:
    """`result` with secret-like values and base URLs masked, except its run identity.

    A well-formed `ci` holds names and numbers that github_actions checks
    field by field, never a token; redacting it would turn a repository such
    as acme/sk-app into one no record can name.
    """
    redacted = mask_base_urls(redact_secrets(result))
    if valid_ci_identity(result.get("ci")):
        redacted["ci"] = dict(result["ci"])
    return redacted


# The longest config name in a result file name. With the timestamp, run ID and
# suffix it stays under the 255 bytes a file system allows.
_FILE_NAME_CHARS = 100


def save_result(result: dict[str, Any], output_dir: Path) -> Path:
    result = redact_result(result)
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    output_dir.chmod(0o700)
    stamp = result["timestamp"].replace(":", "").replace("+00:00", "Z")
    name = re.sub(r"[^a-zA-Z0-9_.-]+", "-", result["benchmark"]).strip("-")
    name = name[:_FILE_NAME_CHARS]
    path = output_dir / f"{stamp}-{name}-{result['run_id'][:8]}.json"
    _write_private(path, json.dumps(result, indent=2) + "\n")
    _write_private(path.with_suffix(".md"), reporting.report(result))
    _write_private(
        path.with_suffix(".summary.md"),
        "\n".join(reporting.executive_summary(result)).strip() + "\n",
    )
    return path


def _write_private(path: Path, content: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(content)
