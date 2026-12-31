"""Settings: loading a config, checking it, and the modes that reshape it."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from . import constants
from .catalog import duplicate_model_entry_error
from .contracts import (
    profile_request_options,
    validate_contract_config,
    validate_output_schema,
    validation_evaluator,
    value_fingerprint,
)
from .images import prepare_image_inputs
from .model_data import RATE_KEYS, is_token_limit
from .presets import SUPPORTED_PRESETS, expand_presets
from .pricing import require_valid_prices, resolve_pricing
from .profiles import (
    CONSUMER_PARSERS,
    JSON_EVALUATORS,
    PROFILE_ALIASES,
    normalize_profile_selector,
    select_profiles,
)
from .providers import PROVIDER_OPTION_SECTIONS, adapter_fault
from .redaction import redact_secrets, without_credentials


def require_prompt_selection(config: dict[str, Any], profiles: Any) -> None:
    """Refuse a config with no top-level prompt when no test is selected."""
    if profiles:
        return
    if "prompt" not in config:
        raise ValueError(
            "select a custom prompt before running the benchmark: use "
            "--prompt NAME or --tests NAME,..., or set 'profiles' in the config"
        )
    if config["prompt"] is None:
        raise ValueError("'prompt' must be a string, got null")


# The settings table. A check refuses a value that is not what the setting
# takes and names the setting; it never repeats a text value, which can be a
# secret. Names starting with `_` are the user's own notes.
_Check = Callable[[Any, str], None]


def _is_number(value: Any) -> bool:
    # An integer past a float's range fails where it is converted.
    if _is_integer(value):
        return bool(abs(value) <= sys.float_info.max)
    return isinstance(value, float)


def _is_finite(value: Any) -> bool:
    return _is_number(value) and math.isfinite(value)


def _is_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_strings(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _kind(
    expected: str, accepts: Callable[[Any], bool], *, show: bool = False
) -> _Check:
    """`show` repeats a wrong scalar, for the counts that always did."""

    def check(value: Any, path: str) -> None:
        if accepts(value):
            return
        if show and not isinstance(value, (list, dict)):
            got = json.dumps(value)
        else:
            got = "null" if value is None else type(value).__name__
        raise ValueError(f"'{path}' must be {expected}, got {got}")

    return check


def _at_most(check: _Check, largest: float, *, smallest: float = -math.inf) -> _Check:
    """Also refuse a whole number too large for a run to finish. It is not repeated."""

    def bounded(value: Any, path: str) -> None:
        check(value, path)
        if not _is_integer(value):
            return
        if value > largest:
            raise ValueError(f"'{path}' must be at most {largest:g}")
        if value < smallest:
            raise ValueError(f"'{path}' must be at least {smallest:g}")

    return bounded


def _anything(value: Any, path: str) -> None:
    """A setting that is checked elsewhere, or holds what a provider reported."""


_TEXT = _kind("a string", lambda value: isinstance(value, str))
_TEXT_OR_NULL = _kind("a string", lambda v: v is None or isinstance(v, str))
_FLAG = _kind("true or false", lambda value: isinstance(value, bool))
_NUMBER = _kind("a number in range", _is_number)
_INTEGER = _kind("an integer", _is_integer)
_INTEGER_OR_NULL = _kind("an integer", lambda v: v is None or _is_integer(v))
_COUNT = _kind("a non-negative integer", _is_integer, show=True)
_WORKERS = _kind("an integer of at least 1", _is_integer, show=True)
# A plan lists every request, so this many could not be held in memory.
_RUNS = _at_most(_COUNT, 10**12)
# Past a float's range a run cannot compute with the number.
_BOUNDED_INTEGER = _at_most(_INTEGER, sys.float_info.max)
_LIST = _kind("a list", lambda value: isinstance(value, list))
_OBJECT = _kind("an object", lambda value: isinstance(value, dict))
_OBJECT_OR_NULL = _kind("an object", lambda v: v is None or isinstance(v, dict))
_SELECTOR = _kind(
    "a string or a list of strings",
    lambda v: isinstance(v, str) or (_is_strings(v) and all(v)),
)


def _settings(table: dict[str, _Check]) -> _Check:
    """An object that holds only the settings in `table`."""

    def check(value: Any, path: str) -> None:
        _OBJECT(value, path)
        for name, setting in value.items():
            if name.startswith("_"):
                continue
            where = f"{path}.{name}" if path else name
            if name not in table:
                raise ValueError(f"unknown setting '{where}'")
            table[name](setting, where)

    return check


def _each(item: _Check, *, whole: _Check = _LIST) -> _Check:
    """A list whose entries each pass `item`; `whole` refuses what is not a list."""

    def check(value: Any, path: str) -> None:
        whole(value, path)
        for index, entry in enumerate(value):
            item(entry, f"{path}[{index}]")

    return check


_STRINGS = _each(_TEXT, whole=_kind("a list of strings", lambda v: isinstance(v, list)))


def _named(item: _Check) -> _Check:
    """An object whose keys are the user's names, such as aliases."""

    def check(value: Any, path: str) -> None:
        _OBJECT(value, path)
        for name, entry in value.items():
            if not name.startswith("_"):
                item(entry, f"{path}.{name}")

    return check


def _one_of(names: tuple[str, ...]) -> _Check:
    return _kind(f"one of {', '.join(names)}", lambda v: v in names)


# The names the catalogue reports; only `openai_responses` picks another client.
_ADAPTER = _one_of(
    (
        "openai_responses",
        "openai_compatible_chat",
        "openrouter_chat",
        "xai_chat",
        "cohere_chat",
        "anthropic_messages",
        "gemini_generate_content",
    )
)
# Every failure category the client gives a request.
_RETRY_WORDS = (
    "rate_limit",
    "timeout",
    "transient_provider",
    "network",
    "provider_error",
    "credentials",
    "not_found",
    "unsupported_parameter",
)
_RETRY_ON = _each(_one_of(_RETRY_WORDS))
# A socket takes its timeout as nanoseconds in a signed 64-bit number.
_TIMEOUT = _kind(
    "a finite number above zero and at most 9223372036",
    lambda v: _is_finite(v) and v > 0 and v * 10**9 < 2**63,
)
_RETRY_OBJECT = _settings(
    {
        "max_attempts": _BOUNDED_INTEGER,
        "initial_delay_seconds": _NUMBER,
        "max_delay_seconds": _NUMBER,
        "backoff_multiplier": _NUMBER,
        "jitter_seconds": _NUMBER,
        "retry_on": _RETRY_ON,
    }
)
_TRUE_OR_OBJECT = _kind("true or an object", lambda v: isinstance(v, dict))


def _retry(value: Any, path: str) -> None:
    if value is not True:
        _TRUE_OR_OBJECT(value, path)
        _RETRY_OBJECT(value, path)
        _require_possible_wait(value, path)


def _require_possible_wait(retry: dict[str, Any], path: str) -> None:
    """Refuse a first retry wait that no run could finish."""
    if retry.get("max_attempts", 2) <= 1 or retry.get("retry_on") == []:
        return  # it never waits
    longest = constants.LONGEST_WAIT_SECONDS
    # Under a lower cap either value still gives a wait that ends. A NaN cap is
    # 0 to the client, so this must not become `<=`, which NaN does not pass.
    if not retry.get("max_delay_seconds", 0) > longest:
        return
    for name in ("initial_delay_seconds", "jitter_seconds"):
        if retry.get(name, 0) > longest:
            raise ValueError(
                f"'{path}.{name}' must be at most {longest} when "
                "'max_delay_seconds' is above that"
            )


_SYSTEM_PROMPT = _kind("a string or a list", lambda v: isinstance(v, (str, list)))


def _provider_options(value: Any, path: str) -> None:
    """An object; with provider sections, nothing but sections and notes."""
    _OBJECT(value, path)
    if not value.keys() & PROVIDER_OPTION_SECTIONS:
        return
    for name in value:
        if name not in PROVIDER_OPTION_SECTIONS and not name.startswith("_"):
            raise ValueError(
                f"'{path}.{name}' is written beside provider sections, so it would "
                "not be sent; move it into 'all' or a provider's section"
            )


_REQUEST = _settings(
    {
        "temperature": _kind("a finite number", _is_finite),
        "max_output_tokens": _BOUNDED_INTEGER,
        "max_tokens": _BOUNDED_INTEGER,
        "system_prompt": _SYSTEM_PROMPT,
        "input_images": _LIST,
        "provider_options": _provider_options,
        "retry": _retry,
        "response": _TEXT,
    }
)


def _or_null(check: _Check) -> _Check:
    def unless_null(value: Any, path: str) -> None:
        if value is not None:
            check(value, path)

    return unless_null


_TOKEN_LIMIT = _kind("a whole number of one or more", is_token_limit)
_TIER = _settings(
    {
        "up_to_input_tokens": _or_null(_TOKEN_LIMIT),
        # Rates are checked once resolved, as the model's own are.
        **dict.fromkeys(RATE_KEYS, _anything),
    }
)
_PRICING_METADATA = _settings(
    dict.fromkeys(
        (
            "source",
            "source_url",
            "as_of",
            "refreshed_at",
            "confidence",
            "service_tier",
            "scope",
            "prompt_sizes",
        ),
        _TEXT_OR_NULL,
    )
)


def _output_limit_name(value: Any, path: str) -> None:
    """The field a chat route sends the output limit as; another one sets no limit."""
    if value not in ("max_tokens", "max_completion_tokens"):
        names = '"max_tokens" or "max_completion_tokens"'
        raise ValueError(f"'{path}' must be {names}")


_MODEL_SETTINGS = _settings(
    {
        "name": _TEXT_OR_NULL,
        "max_tokens_parameter": _output_limit_name,
        "adapter": _ADAPTER,
        **dict.fromkeys(
            (
                "provider",
                "model",
                "base_url",
                "api_version",
                "deployment",
                "deployment_type",
                "catalog_type",
                "catalog_confidence",
                "response",
            ),
            _TEXT,
        ),
        # Prices are checked once resolved, because a bundled price can replace
        # an owner's. Only their size is checked here: the lookup computes with
        # them.
        **dict.fromkeys(
            RATE_KEYS,
            # The lookup cannot convert a huge negative number either.
            _at_most(_anything, sys.float_info.max, smallest=-sys.float_info.max),
        ),
        # What a catalogue reports.
        **dict.fromkeys(
            (
                "catalog_metadata",
                "created",
                "owned_by",
            ),
            _anything,
        ),
        "pricing_tiers": _or_null(_each(_TIER)),
        "pricing_metadata": _or_null(_PRICING_METADATA),
        # null turns the provider's default key variable off.
        "api_key_env": _TEXT_OR_NULL,
        "headers": _OBJECT,
        "capabilities": _OBJECT,
        "capability_evidence": _LIST,
        "context_length": _INTEGER_OR_NULL,
        "max_output_tokens": _INTEGER_OR_NULL,
        "supports_temperature": _FLAG,
        "latency_seconds": _NUMBER,
        "ttft_seconds": _NUMBER,
    }
)


def _model(value: Any, path: str) -> None:
    _MODEL_SETTINGS(value, path)
    if fault := adapter_fault(value):
        raise ValueError(f"'{path}.adapter' is on the wrong provider: {fault}")


def _model_or_alias(value: Any, path: str) -> None:
    if not isinstance(value, str):
        _model(value, path)


_DISCOVERY = _settings(
    {
        "provider": _TEXT,
        "limit": _INTEGER,
        "include": _TEXT,
        "exclude": _TEXT,
        "sort": _TEXT,
        "output_modalities": _SELECTOR,
        "require_parameters": _STRINGS,
        "base_url": _TEXT,
        "api_key_env": _TEXT_OR_NULL,
        "api_version": _TEXT,
        "headers": _OBJECT,
    }
)

_PROMPT = _settings(
    {
        "name": _TEXT,
        "prompt": _TEXT,
        "prompt_file": _TEXT,
        "description": _TEXT,
        "system_prompt": _SYSTEM_PROMPT,
        "request": _REQUEST,
        # null takes the top-level rule.
        "validation": _OBJECT_OR_NULL,
        "validation_fixtures": _LIST,
        "presets": _STRINGS,
    }
)

_TOP_LEVEL: dict[str, _Check] = {
    "name": _TEXT_OR_NULL,
    "env_file": _TEXT,
    # null reads as not set; a run that needs it is refused.
    "prompt": _TEXT_OR_NULL,
    "prompt_name": _TEXT,
    "models": _each(_model_or_alias),
    "discovery": _each(_DISCOVERY),
    "prompts": _each(_PROMPT),
    "profiles": _SELECTOR,
    "repetitions": _RUNS,
    "suite_repetitions": _RUNS,
    "warmups": _RUNS,
    "concurrency": _WORKERS,
    "timeout_seconds": _TIMEOUT,
    "request": _REQUEST,
    "validation": _OBJECT_OR_NULL,
    "validation_fixtures": _LIST,
    "tools": _LIST,
    "presets": _STRINGS,
    "save_responses": _kind(
        'true, false or "failures"',
        lambda v: isinstance(v, bool) or v == "failures",
    ),
    "stop_on": _anything,  # `_validate_stop_on` names the values
    "fail_fast": _FLAG,
    "max_requests": _BOUNDED_INTEGER,
    "max_estimated_cost_usd": _NUMBER,
    "require_current_pricing": _FLAG,
    "aliases": _named(_model),
    "approvals": _LIST,
    "removals": _LIST,
}
_CONFIG = _settings(_TOP_LEVEL)
_TOP_LEVEL["environments"] = _named(_CONFIG)


def _drop_null_prompt(config: dict[str, Any]) -> None:
    """Remove a null `prompt` beside `prompts`, so it reads as not set. A null
    `prompt` alone still loads."""
    if config.get("prompts") and config.get("prompt", ...) is None:
        del config["prompt"]


def benchmark_name(config: dict[str, Any]) -> str:
    """The config's `name`, or the default when it is unset or null."""
    name = config.get("name")
    if name is None:
        return "llm-benchmark"
    # A lone surrogate is kept as text, so the result can be printed and saved.
    return str(redact_secrets(name)).encode("utf-8", "backslashreplace").decode()


# The settings that bound what a run may spend.
LIMIT_KEYS = ("max_requests", "max_estimated_cost_usd", "require_current_pricing")


def validate_config_shape(config: Any) -> None:
    """Refuse an unknown setting or a value of the wrong type, naming it.

    A null `prompt` beside `prompts` is removed first.
    """
    if not isinstance(config, dict):
        raise ValueError(f"config must be a JSON object, got {type(config).__name__}")  # noqa: TRY004 - callers catch ValueError
    _drop_null_prompt(config)
    _CONFIG(config, "")


def _read_prompt_file(prompt: dict[str, Any], index: int, config_dir: Path) -> str:
    if "prompt" in prompt:
        raise ValueError(f"prompts[{index}] must use either 'prompt' or 'prompt_file'")
    prompt_file = prompt["prompt_file"]
    if not prompt_file:
        raise ValueError(f"prompts[{index}] requires a non-empty 'prompt_file'")
    prompt_path = Path(prompt_file)
    if prompt_path.is_absolute():
        raise ValueError(f"prompts[{index}].prompt_file must be relative")
    resolved = (config_dir / prompt_path).resolve()
    if config_dir != resolved and config_dir not in resolved.parents:
        raise ValueError(
            f"prompts[{index}].prompt_file must stay within the config directory"
        )
    if not resolved.is_file():
        raise ValueError(
            f"prompts[{index}].prompt_file does not exist or is not a file"
        )
    return resolved.read_text(encoding="utf-8")


def _require_settings(config: dict[str, Any]) -> None:
    """Refuse a config that lacks a setting a command reads without asking.

    Checked as loaded and again with an environment over it.
    """
    prompts = config.get("prompts", [])
    if "prompt" not in config and not prompts:
        raise ValueError("config requires 'prompt' or 'prompts'")
    for index, prompt in enumerate(prompts):
        if not prompt.get("name"):
            raise ValueError(f"prompts[{index}] requires 'name'")
        if not prompt.get("prompt"):
            raise ValueError(f"prompts[{index}] requires a non-empty 'prompt'")
    if not config.get("models") and not config.get("discovery"):
        raise ValueError("config requires 'models' or 'discovery'")
    aliases = config.get("aliases", {})
    for index, model in enumerate(config.get("models", [])):
        entry = aliases.get(model) if isinstance(model, str) else model
        if not isinstance(entry, dict):
            raise ValueError(f"models[{index}] references unknown alias {model!r}")  # noqa: TRY004 - callers catch ValueError
        if "model" not in entry:
            where = f"aliases.{model}" if isinstance(model, str) else f"models[{index}]"
            raise ValueError(f"{where} requires 'model'")


def _repeated_names(names: list[str | None]) -> list[str]:
    """The names given more than once, sorted; a missing name is not one."""
    return sorted(
        {name for name in names if name is not None and names.count(name) > 1}
    )


def decode_config(text: str) -> Any:
    """Reject ambiguous settings before any consumer sees a last-value-wins dict."""

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate config key {key!r}")
            result[key] = value
        return result

    return json.loads(text, object_pairs_hook=unique)


def load_config(path: Path, text: str | None = None) -> dict[str, Any]:
    """The config at `path`, or in `text` when the file was already read."""
    if text is None:
        text = path.read_text(encoding="utf-8")
    config: dict[str, Any] = decode_config(text)
    validate_config_shape(config)
    config_dir = path.parent.resolve()
    for index, prompt in enumerate(config.get("prompts", [])):
        if "prompt_file" in prompt:
            prompt["prompt"] = _read_prompt_file(prompt, index, config_dir)
    _require_settings(config)
    names = [prompt["name"] for prompt in config.get("prompts", [])]
    if _repeated_names(names):
        raise ValueError("custom prompt names must be unique")
    config["_config_dir"] = str(config_dir)
    _prepare_config_image_inputs(config)
    return config


def source_digest(path: Path, text: str | None = None) -> str:
    """Digest a config file as written, with the files it names beside it.

    Nothing is checked or filled in, so every version gives one config the same
    digest. Credential strings are masked, as in every fingerprint.
    """
    if text is None:
        text = path.read_text(encoding="utf-8")
    written = decode_config(text)
    config_dir = path.parent.resolve()
    files = {name: _named_digest(config_dir, name) for name in named_files(written)}
    return value_fingerprint({"config": without_credentials(written), "files": files})


def named_files(value: Any) -> Iterator[str]:
    """Each prompt file and image path a config names, environments included."""
    if isinstance(value, dict):
        image = value.get("path") if "mime_type" in value else None
        for name in (value.get("prompt_file"), image):
            if isinstance(name, str):
                yield name
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            yield from named_files(item)


def _named_digest(config_dir: Path, name: str) -> str | None:
    try:
        path = (config_dir / name).resolve()
        if config_dir not in path.parents or not path.is_file():
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except (OSError, RuntimeError, ValueError):
        return None


def load_run_config(path: Path) -> dict[str, Any]:
    """`load_config` for a run, noting where the config was read and what it held.

    The file is read once: it may be a pipe, or be edited while it is loading.
    """
    text = path.read_text(encoding="utf-8")
    config = load_config(path, text)
    config["_source_config_path"] = str(path.resolve())
    # `attest` gets only the resolved path, so files are digested beside it.
    config["_source_sha256"] = source_digest(path.resolve(), text)
    return config


def _prepare_config_image_inputs(config: dict[str, Any]) -> None:
    folder = config.get("_config_dir")
    base_dir = Path(folder) if isinstance(folder, str) else None
    scopes = [("request", config.get("request"))]
    scopes += [
        (f"prompts[{index}].request", prompt.get("request"))
        for index, prompt in enumerate(config.get("prompts", []))
    ]
    for location, request in scopes:
        if request is None:
            continue
        prepare_image_inputs(request, base_dir, location)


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
    presets = list(prompt.get("presets", []))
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
    # The named prompt replaces configured `profiles`, as `--tests` does.
    selected.pop("profiles", None)
    if prompt.get("validation") is not None:
        selected["validation"] = dict(prompt["validation"])
        selected.pop("validation_fixtures", None)
    if "validation_fixtures" in prompt:
        selected["validation_fixtures"] = list(prompt["validation_fixtures"])
    return selected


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
    if "presets" in prompt:
        profile["presets"] = list(prompt["presets"])
    if prompt.get("system_prompt"):
        profile["system_prompt"] = prompt["system_prompt"]
    return profile


def profile_selector_text(selector: str | list[str]) -> str:
    """A configured `profiles` value, a list or a comma-separated string, as one selector."""
    return ",".join(selector) if isinstance(selector, list) else str(selector)


def canonical_test_selector(selector: str) -> str:
    """Test names as one comparable selector: legacy names mapped, each once, sorted."""
    return ",".join(sorted(set(normalize_profile_selector(selector).split(","))))


def _require_known_profiles(requested: list[str], custom_names: list[str]) -> None:
    builtin_names = [profile["name"] for profile in select_profiles("all")]
    unknown = sorted(set(requested) - set(builtin_names) - set(custom_names))
    if unknown and requested != ["all"]:
        available = ", ".join([*builtin_names, *custom_names])
        raise ValueError(
            f"unknown profiles: {', '.join(unknown)}; choose all or {available}"
        )


def select_test_profiles(config: dict[str, Any], selector: str) -> list[dict[str, Any]]:
    requested = list(dict.fromkeys(normalize_profile_selector(selector).split(",")))
    builtins_all = select_profiles("all")
    _require_distinct_prompt_names(config)
    custom_profiles = {
        prompt["name"]: custom_prompt_profile(prompt, config.get("validation"))
        for prompt in config.get("prompts", [])
    }
    if requested == ["all"]:
        return builtins_all
    _require_known_profiles(requested, list(custom_profiles))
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
        raise ValueError(f"{location} must be a string")  # noqa: TRY004 - callers catch ValueError
    try:
        re.compile(pattern)
    except (re.error, OverflowError) as exc:
        raise ValueError(f"{location} is not a valid regex: {exc}") from exc
    except RecursionError as exc:
        raise ValueError(f"{location} is not a valid regex: nested too deeply") from exc


def _validate_stop_on(config: dict[str, Any]) -> None:
    """Refuse a stop rule the run would silently never apply."""
    stop_on = config.get("stop_on")
    if stop_on not in (None, False, "", "none", *constants.STOP_ON_MODES):
        raise ValueError(
            f"'stop_on' must be one of {', '.join(constants.STOP_ON_MODES)}, "
            f"got {json.dumps(stop_on)}"
        )


def check_config(config: dict[str, Any], *, runnable: bool = True) -> None:
    """Refuse unknown settings, wrong types and these values: rules in
    `validation`, entries in `validation_fixtures` and `tools`, `stop_on`, names
    in `profiles` and top-level `presets`, a preset on a provider option that is
    not an object, run counts, `concurrency` and prices in use. Other provider
    options and route rules are not checked here; planning a run checks them.

    With `runnable`, also require what a run needs: a prompt, readable prompt
    and image files, distinct prompt names and distinct model rows. `migrate`,
    `retirement-pr` and `pricing-refresh` turn it off for this check; loading
    or planning a run may still require them.
    """
    config = copy.deepcopy(config)
    validate_config_shape(config)
    if runnable:
        _require_settings(config)
    config = apply_provider_presets(apply_model_aliases(config))
    validate_config_validations(config, runnable=runnable)
    require_valid_prices(resolve_pricing(config.get("models", []))["models"])
    if configured := config.get("profiles"):
        selector = normalize_profile_selector(profile_selector_text(configured))
        names = [p["name"] for p in config.get("prompts", []) if "name" in p]
        _require_known_profiles(selector.split(","), names)


_VALIDATION_KEYS = frozenset(
    {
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
)


def _check_json_set(validation: dict[str, Any], location: str) -> None:
    if "json_set" not in validation:
        return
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
        raise ValueError(f"{location}.json_set.expected must not contain duplicates")


def _check_text_rules(validation: dict[str, Any], location: str) -> None:
    if "contains" in validation and (
        not isinstance(validation["contains"], str) or not validation["contains"]
    ):
        raise ValueError(f"{location}.contains must be a non-empty string")
    if "exact" in validation and (
        not isinstance(validation["exact"], str) or not validation["exact"].strip()
    ):
        raise ValueError(f"{location}.exact must be a non-empty string")
    if "regex" in validation:
        _validate_regex(validation["regex"], f"{location}.regex")
    if "golden" in validation and (
        not isinstance(validation["golden"], str) or not validation["golden"].strip()
    ):
        raise ValueError(f"{location}.golden must be a non-empty string")


def _check_json_shape(validation: dict[str, Any], location: str) -> None:
    for key in ("json_object", "json_array", "no_markdown"):
        if key in validation and not isinstance(validation[key], bool):
            raise ValueError(f"{location}.{key} must be a boolean")
    if validation.get("json_object") and validation.get("json_array"):
        raise ValueError(f"{location} cannot require both json_object and json_array")
    if "exact_count" not in validation:
        return
    count = validation["exact_count"]
    if not _is_integer(count) or count < 0:
        raise ValueError(f"{location}.exact_count must be a non-negative integer")
    if not validation.get("json_array"):
        raise ValueError(f"{location}.exact_count requires json_array")


def _check_allowed_values(validation: dict[str, Any], location: str) -> None:
    if "allowed_values" not in validation:
        return
    values = validation["allowed_values"]
    if not isinstance(values, list) or not values:
        raise ValueError(
            f"{location}.allowed_values must be a non-empty list of strings"
        )
    for index, value in enumerate(values):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"{location}.allowed_values[{index}] must be a non-empty string"
            )


def _check_numeric_rules(validation: dict[str, Any], location: str) -> None:
    if "numeric_answer" in validation and not _is_finite(validation["numeric_answer"]):
        raise ValueError(f"{location}.numeric_answer must be a finite number")
    if "numeric_tolerance" in validation:
        if "numeric_answer" not in validation:
            raise ValueError(f"{location}.numeric_tolerance requires numeric_answer")
        tolerance = validation["numeric_tolerance"]
        if not _is_finite(tolerance) or tolerance < 0:
            raise ValueError(
                f"{location}.numeric_tolerance must be a finite number of zero or more"
            )
    if "max_chars" in validation and (
        not _is_integer(validation["max_chars"]) or validation["max_chars"] < 0
    ):
        raise ValueError(f"{location}.max_chars must be a non-negative integer")


def _check_parsing_options(validation: dict[str, Any], location: str) -> None:
    """`allow_fenced_json` and `consumer`, which need a rule that parses JSON."""
    parses_json = any(validation.get(key) for key in JSON_EVALUATORS)
    if "allow_fenced_json" in validation:
        if not parses_json:
            raise ValueError(f"{location}.allow_fenced_json requires a JSON validator")
        if not isinstance(validation["allow_fenced_json"], bool):
            raise ValueError(f"{location}.allow_fenced_json must be a boolean")
    if "consumer" in validation:
        consumer = validation["consumer"]
        if not isinstance(consumer, str) or consumer not in CONSUMER_PARSERS:
            raise ValueError(f"{location}.consumer is not supported")
        if not parses_json:
            raise ValueError(f"{location}.consumer requires a JSON validator")


def _validate_rules(validation: Any, location: str) -> None:
    """One `validation` object. The first rule that fails is the one reported."""
    if validation is None:
        return
    if not isinstance(validation, dict):
        raise ValueError(f"{location} must be an object")  # noqa: TRY004 - callers catch ValueError
    unknown = sorted(set(validation) - _VALIDATION_KEYS)
    if unknown:
        raise ValueError(f"unknown validation keys: {', '.join(unknown)}")
    if "json_schema" in validation:
        validate_output_schema(validation["json_schema"], f"{location}.json_schema")
    _check_json_set(validation, location)
    _check_text_rules(validation, location)
    _check_json_shape(validation, location)
    _check_allowed_values(validation, location)
    _check_numeric_rules(validation, location)
    _check_parsing_options(validation, location)


def _require_distinct_prompt_names(config: dict[str, Any]) -> None:
    prompt_names = [prompt.get("name") for prompt in config.get("prompts", [])]
    duplicates = _repeated_names(prompt_names)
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


def validate_config_validations(
    config: dict[str, Any], *, runnable: bool = True
) -> None:
    """Reject unsupported validation keys and negative run counts before
    planning or spending requests."""
    run_counts(config)
    run_concurrency(config)
    _validate_stop_on(config)
    if runnable:
        _prepare_config_image_inputs(config)
        duplicate = duplicate_model_entry_error(config.get("models", []))
        if duplicate:
            raise ValueError(duplicate)
    _validate_rules(config.get("validation", {}), "validation")
    for prompt_config in config.get("prompts", []):
        _validate_rules(
            prompt_config.get("validation", {}),
            f"validation for prompt {prompt_config.get('name', '<unnamed>')}",
        )
    if runnable:
        _require_distinct_prompt_names(config)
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


def check_environment(environments: dict[str, Any], name: str) -> None:
    """Check the environment a run uses: a `_` name is skipped at load."""
    _CONFIG(environments[name], f"environments.{name}")


def apply_environment(config: dict[str, Any], name: str | None) -> dict[str, Any]:
    if not name:
        return config
    environments = config.get("environments", {})
    if name not in environments:
        raise ValueError(f"unknown environment {name!r}")
    check_environment(environments, name)
    updated = copy.deepcopy(config)
    for key, value in environments[name].items():
        # Only the loader says where the config is.
        if key != "_config_dir":
            updated[key] = copy.deepcopy(value)
    _drop_null_prompt(updated)
    _require_settings(updated)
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
            _model(aliases[model], f"aliases.{model}")
            resolved.append(copy.deepcopy(aliases[model]))
        else:
            resolved.append(model)
    updated["models"] = resolved
    return updated


def apply_provider_presets(config: dict[str, Any]) -> dict[str, Any]:
    presets = config.get("presets", [])
    if not presets:
        return config
    unknown = sorted(set(presets) - SUPPORTED_PRESETS)
    if unknown:
        raise ValueError(f"unknown presets: {', '.join(unknown)}")

    updated = copy.deepcopy(config)
    updated["request"] = expand_presets(updated.get("request", {}), presets)
    return updated


def resolve_config(
    config: dict[str, Any], environment: str | None = None
) -> dict[str, Any]:
    """`prepare_config` before its validations are checked."""
    validate_config_shape(config)
    config = apply_environment(config, environment)
    return apply_provider_presets(apply_model_aliases(config))


def prepare_config(
    config: dict[str, Any], environment: str | None = None
) -> dict[str, Any]:
    """The config a command acts on: checked, with its environment, aliases and
    presets applied. `gate` and the run must not differ here."""
    config = resolve_config(config, environment)
    validate_config_validations(config)
    return config


def load_prepared_config(path: Path, environment: str | None = None) -> dict[str, Any]:
    return prepare_config(load_config(path), environment)


def load_json(path: Path) -> dict[str, Any]:
    value: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return value
