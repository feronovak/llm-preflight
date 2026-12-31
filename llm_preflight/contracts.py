"""No-spend checks and fingerprints for the configured application contract."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from . import redaction
from .client import needs_mistral_top_p, supports_temperature
from .presets import expand_presets
from .profiles import (
    OUTPUT_VALIDATOR_VERSION,
    evaluate_consumer_response,
    evaluate_response,
    json_value_equal,
)
from .providers import PROVIDER_OPTION_SECTIONS
from .redaction import redact_secrets, without_credentials

# The request a run sends with its prompt when the config names none.
DEFAULT_REQUEST: dict[str, Any] = {"temperature": 0, "max_output_tokens": 256}
# Header values that change what a provider does. Every other header counts
# by name only, so a secret in an ordinary header is not in the route hash.
_BEHAVIOUR_HEADERS = frozenset({"anthropic-beta", "anthropic-version"})

_TOOL_NAME = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
SCHEMA_TYPES = {"object", "array", "string", "number", "integer", "boolean"}
# The keywords the output-schema subset enforces; `draft-contract` writes no other.
OUTPUT_SCHEMA_KEYWORDS = {
    "type",
    "properties",
    "required",
    "items",
    "minItems",
    "maxItems",
    "enum",
    "additionalProperties",
    "minimum",
    "maximum",
}
_REASON_RESPONSE_CHARS = 80


# The rules after `numeric_answer`, in the order they run: the validation key,
# also the evaluator type, and the evaluator field that takes its value.
_VALUE_RULES = (
    ("max_chars", "maximum"),
    ("regex", "regex"),
    ("contains", "contains"),
    ("exact", "expected"),
    ("golden", "expected"),
)


def _json_evaluators(validation: dict[str, Any]) -> list[dict[str, Any]]:
    """The rules that parse the response; `allow_fenced_json` applies to each."""
    evaluators: list[dict[str, Any]] = []
    if "json_schema" in validation:
        evaluators.append({"type": "json_schema", "schema": validation["json_schema"]})
    evaluators.extend(
        {"type": key} for key in ("json_object", "json_array") if validation.get(key)
    )
    if "exact_count" in validation:
        evaluators.append(
            {"type": "exact_count", "expected": validation["exact_count"]}
        )
    if "json_set" in validation:
        evaluators.append({"type": "json_set", **validation["json_set"]})
    if "allow_fenced_json" in validation:
        for evaluator in evaluators:
            evaluator["allow_fenced_json"] = validation["allow_fenced_json"]
    return evaluators


def _text_evaluators(validation: dict[str, Any]) -> list[dict[str, Any]]:
    """The rules that read the response as text."""
    evaluators: list[dict[str, Any]] = []
    if validation.get("no_markdown"):
        evaluators.append({"type": "no_markdown"})
    if "allowed_values" in validation:
        evaluators.append(
            {"type": "allowed_values", "values": validation["allowed_values"]}
        )
    if "numeric_answer" in validation:
        evaluator = {"type": "numeric_answer", "expected": validation["numeric_answer"]}
        if "numeric_tolerance" in validation:
            evaluator["tolerance"] = validation["numeric_tolerance"]
        evaluators.append(evaluator)
    evaluators.extend(
        {"type": key, field: validation[key]}
        for key, field in _VALUE_RULES
        if key in validation
    )
    return evaluators


def validation_evaluator(validation: dict[str, Any] | None) -> dict[str, Any]:
    """Translate the public validation configuration to the profile evaluator.

    A null `validation` is not set. It stays in the config, so the contract
    fingerprint of a config that holds one does not change.
    """
    validation = validation or {}
    evaluators = [*_json_evaluators(validation), *_text_evaluators(validation)]
    if not evaluators:
        return {"type": "nonempty"}
    evaluator = (
        evaluators[0]
        if len(evaluators) == 1
        else {"type": "all", "evaluators": evaluators}
    )
    if "consumer" in validation:
        evaluator["consumer_parser"] = validation["consumer"]
    return evaluator


def validate_contract_config(config: dict[str, Any]) -> None:
    """Validate optional response fixtures and canonical tool definitions."""
    _validate_output_contract(config.get("validation"), "validation")
    _validate_fixtures(config.get("validation_fixtures"), "validation_fixtures")
    if config.get("validation_fixtures") and config.get("validation") is None:
        raise ValueError(
            "validation_fixtures require a validation at the same level; "
            "place fixtures for a custom prompt inside that prompt"
        )
    for prompt in config.get("prompts", []):
        if isinstance(prompt, dict):
            name = prompt.get("name", "<unnamed>")
            _validate_output_contract(
                prompt.get("validation"), f"prompt {name}.validation"
            )
            _validate_fixtures(
                prompt.get("validation_fixtures"),
                f"prompt {name}.validation_fixtures",
            )
            if prompt.get("validation_fixtures") and prompt.get("validation") is None:
                raise ValueError(
                    f"prompt {name}.validation_fixtures require prompt {name}.validation"
                )
    _validate_tools(config.get("tools", []))


def contract_fixtures_declared(config: dict[str, Any]) -> bool:
    """Return whether any fixture or tool declaration exists for --contract-check."""
    if config.get("validation_fixtures") or config.get("tools"):
        return True
    return any(
        isinstance(prompt, dict) and prompt.get("validation_fixtures")
        for prompt in config.get("prompts", [])
    )


def _validate_output_contract(validation: Any, location: str) -> None:
    if isinstance(validation, dict) and "json_schema" in validation:
        validate_output_schema(validation["json_schema"], f"{location}.json_schema")


# Flat ordered checks, not split: the first that fails is the error a user sees.
def validate_output_schema(schema: Any, location: str) -> None:  # noqa: C901, PLR0912, PLR0915
    """Reject output constraints that the portable validator cannot enforce."""
    if not isinstance(schema, dict):
        raise ValueError(f"{location} must be an object")  # noqa: TRY004 - callers catch ValueError
    unknown = sorted(set(schema) - OUTPUT_SCHEMA_KEYWORDS)
    if unknown:
        raise ValueError(
            f"{location}: unsupported output-schema keywords: {', '.join(unknown)}; "
            "use the documented subset or a validator that enforces these constraints"
        )
    schema_type = schema.get("type")
    if not isinstance(schema_type, str) or schema_type not in SCHEMA_TYPES:
        raise ValueError(
            f"{location}.type must be one of: {', '.join(sorted(SCHEMA_TYPES))}"
        )
    for key in ("properties", "required", "additionalProperties"):
        if key in schema and schema_type != "object":
            raise ValueError(f"{location}.{key} requires an object schema")
    for key in ("items", "minItems", "maxItems"):
        if key in schema and schema_type != "array":
            raise ValueError(f"{location}.{key} requires an array schema")
    if "required" in schema:
        required = schema["required"]
        if (
            not isinstance(required, list)
            or any(not isinstance(key, str) or not key for key in required)
            or len(set(required)) != len(required)
        ):
            raise ValueError(f"{location}.required must be unique non-empty strings")
    if "properties" in schema:
        if not isinstance(schema["properties"], dict):
            raise ValueError(f"{location}.properties must be an object")
        for key, child in schema["properties"].items():
            if not isinstance(key, str):
                raise ValueError(f"{location}.properties names must be strings")  # noqa: TRY004 - callers catch ValueError
            validate_output_schema(child, f"{location}.properties.{key}")
    if "additionalProperties" in schema:
        if not isinstance(schema["additionalProperties"], bool):
            raise ValueError(f"{location}.additionalProperties must be a boolean")
        if schema["additionalProperties"] is False and any(
            key not in schema.get("properties", {})
            for key in schema.get("required", [])
        ):
            raise ValueError(
                f"{location}.required names must exist in properties when additionalProperties is false"
            )
    for key in ("minimum", "maximum"):
        if key not in schema:
            continue
        if schema_type not in {"number", "integer"}:
            raise ValueError(f"{location}.{key} requires a number or integer schema")
        bound = schema[key]
        if (
            isinstance(bound, bool)
            or not isinstance(bound, (int, float))
            or (isinstance(bound, float) and not math.isfinite(bound))
        ):
            raise ValueError(f"{location}.{key} must be a finite number")
    if (
        "minimum" in schema
        and "maximum" in schema
        and schema["minimum"] > schema["maximum"]
    ):
        raise ValueError(f"{location}.minimum must not exceed maximum")
    if "items" in schema:
        validate_output_schema(schema["items"], f"{location}.items")
    for key in ("minItems", "maxItems"):
        if key in schema and (
            not isinstance(schema[key], int)
            or isinstance(schema[key], bool)
            or schema[key] < 0
        ):
            raise ValueError(f"{location}.{key} must be a non-negative integer")
    if schema.get("minItems", 0) > schema.get("maxItems", float("inf")):
        raise ValueError(f"{location}.minItems must not exceed maxItems")
    if "enum" in schema:
        values = schema["enum"]
        if not isinstance(values, list) or not values:
            raise ValueError(f"{location}.enum must be a non-empty list")
        constraints = {key: value for key, value in schema.items() if key != "enum"}
        for value in values:
            try:
                response = json.dumps(value, allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"{location}.enum must contain finite JSON values"
                ) from exc
            if not evaluate_response(
                response, {"type": "json_schema", "schema": constraints}
            )["valid"]:
                raise ValueError(f"{location}.enum values must satisfy the schema")


def _validate_fixtures(fixtures: Any, location: str) -> None:
    if fixtures is None:
        return
    if not isinstance(fixtures, list) or not fixtures:
        raise ValueError(f"{location} must be a non-empty list")
    outcomes: set[str] = set()
    names: set[str] = set()
    for index, fixture in enumerate(fixtures):
        item_location = f"{location}[{index}]"
        if not isinstance(fixture, dict) or set(fixture) != {
            "name",
            "response",
            "expect",
        }:
            raise ValueError(f"{item_location} requires name, response, and expect")
        if not isinstance(fixture["name"], str) or not fixture["name"].strip():
            raise ValueError(f"{item_location}.name must be a non-empty string")
        if fixture["name"] in names:
            raise ValueError(f"{location} fixture names must be unique")
        names.add(fixture["name"])
        if not isinstance(fixture["response"], str):
            raise ValueError(  # noqa: TRY004 - configuration errors share one public type
                f"{item_location}.response must be a string"
            )
        if fixture["expect"] not in ("pass", "fail"):
            raise ValueError(f"{item_location}.expect must be pass or fail")
        outcomes.add(fixture["expect"])
    if outcomes != {"pass", "fail"}:
        raise ValueError(f"{location} requires at least one pass and fail fixture")


_MAX_TOOL_NAME_LENGTH = 64


def _validate_tools(tools: Any) -> None:
    if not isinstance(tools, list):
        raise ValueError("tools must be a list")  # noqa: TRY004 - public config error
    names: set[str] = set()
    for index, tool in enumerate(tools):
        location = f"tools[{index}]"
        if not isinstance(tool, dict) or set(tool) != {
            "name",
            "description",
            "parameters",
        }:
            raise ValueError(f"{location} requires name, description, and parameters")
        name = tool["name"]
        if (
            not isinstance(name, str)
            or not 1 <= len(name) <= _MAX_TOOL_NAME_LENGTH
            or name[0] not in _TOOL_NAME[:52]
            or any(character not in _TOOL_NAME for character in name)
        ):
            raise ValueError(
                f"{location}.name must be a 1-{_MAX_TOOL_NAME_LENGTH} character tool identifier"
            )
        if name in names:
            raise ValueError("tool names must be unique")
        names.add(name)
        if not isinstance(tool["description"], str) or not tool["description"].strip():
            raise ValueError(f"{location}.description must be a non-empty string")
        _validate_tool_schema(tool["parameters"], f"{location}.parameters", root=True)


# Flat ordered checks, not split: the first that fails is the error a user sees.
def _validate_tool_schema(schema: Any, location: str, *, root: bool = False) -> None:  # noqa: C901, PLR0912
    if not isinstance(schema, dict):
        raise ValueError(  # noqa: TRY004 - public config error
            f"{location} must be an object"
        )
    schema_type = schema.get("type")
    if not isinstance(schema_type, str) or schema_type not in SCHEMA_TYPES:
        raise ValueError(f"{location}.type must be a supported JSON Schema type")
    if root and schema["type"] != "object":
        raise ValueError(f"{location}.type must be object")
    allowed = {
        "type",
        "properties",
        "required",
        "items",
        "enum",
        "additionalProperties",
    }
    unknown = sorted(set(schema) - allowed)
    if unknown:
        raise ValueError(
            f"{location} has unsupported JSON Schema keys: {', '.join(unknown)}"
        )
    if "properties" in schema:
        if schema["type"] != "object" or not isinstance(schema["properties"], dict):
            raise ValueError(f"{location}.properties requires an object schema")
        for key, child in schema["properties"].items():
            if not isinstance(key, str) or not key:
                raise ValueError(
                    f"{location}.properties keys must be non-empty strings"
                )
            _validate_tool_schema(child, f"{location}.properties.{key}")
    if "required" in schema:
        if (
            schema["type"] != "object"
            or not isinstance(schema["required"], list)
            or any(not isinstance(key, str) or not key for key in schema["required"])
            or len(set(schema["required"])) != len(schema["required"])
        ):
            raise ValueError(
                f"{location}.required must be unique non-empty property names"
            )
        properties = schema.get("properties", {})
        if any(key not in properties for key in schema["required"]):
            raise ValueError(f"{location}.required names must exist in properties")
    if "items" in schema:
        if schema["type"] != "array":
            raise ValueError(f"{location}.items requires an array schema")
        _validate_tool_schema(schema["items"], f"{location}.items")
    if "enum" in schema and (
        not isinstance(schema["enum"], list) or not schema["enum"]
    ):
        raise ValueError(f"{location}.enum must be a non-empty list")
    if "additionalProperties" in schema and not isinstance(
        schema["additionalProperties"], bool
    ):
        raise ValueError(f"{location}.additionalProperties must be a boolean")


def check_contract(config: dict[str, Any]) -> dict[str, Any]:
    """Run configured validation fixtures and tool linting without provider access."""
    validate_contract_config(config)
    evaluator = validation_evaluator(config.get("validation", {}))
    fixture_results = [
        _check_fixture(fixture, evaluator)
        for fixture in config.get("validation_fixtures", [])
    ]
    prompt_results = []
    for prompt in config.get("prompts", []):
        if not isinstance(prompt, dict) or not prompt.get("validation_fixtures"):
            continue
        if prompt.get("validation_fixtures") == config.get(
            "validation_fixtures"
        ) and json_value_equal(prompt.get("validation"), config.get("validation")):
            continue
        prompt_evaluator = validation_evaluator(prompt["validation"])
        prompt_results.append(
            {
                "prompt": prompt["name"],
                "fixtures": [
                    _check_fixture(fixture, prompt_evaluator)
                    for fixture in prompt["validation_fixtures"]
                ],
            }
        )
    tool_results = [
        {"name": tool["name"], "ok": True} for tool in config.get("tools", [])
    ]
    all_fixtures = fixture_results + [
        item for entry in prompt_results for item in entry["fixtures"]
    ]
    return {
        "ok": all(item.get("actual") == item.get("expected") for item in all_fixtures),
        "fixtures": fixture_results,
        "prompt_fixtures": prompt_results,
        "unproven_prompts": [
            prompt["name"]
            for prompt in config.get("prompts", [])
            if isinstance(prompt, dict)
            and prompt.get("validation") is not None
            and not prompt.get("validation_fixtures")
        ],
        "tools": tool_results,
    }


def _check_fixture(
    fixture: dict[str, str], evaluator: dict[str, Any]
) -> dict[str, str]:
    evaluation = evaluate_response(fixture["response"], evaluator)
    valid = evaluation["valid"]
    consumer_evaluation = evaluate_consumer_response(fixture["response"], evaluator)
    if consumer_evaluation is not None and not consumer_evaluation["valid"]:
        valid = False
    actual = "pass" if valid else "fail"
    result = {"name": fixture["name"], "expected": fixture["expect"], "actual": actual}
    if actual != fixture["expect"]:
        result["error"] = "fixture expectation did not match validator result"
        if actual == "fail":
            result["reason"] = _failure_reason(
                fixture["response"], evaluator, evaluation, consumer_evaluation
            )
    return result


def _failure_reason(
    response: str,
    evaluator: dict[str, Any],
    evaluation: dict[str, Any],
    consumer_evaluation: dict[str, Any] | None,
) -> str:
    """The rule that rejected a fixture, its error and the start of the response."""
    if evaluation["valid"] and consumer_evaluation is not None:
        rule = f"consumer {evaluator['consumer_parser']}"
        error = consumer_evaluation["error"]
    else:
        rule = _rejecting_rule(response, evaluator)
        error = evaluation["error"]
    # Redact before cutting: half a key no longer looks like one.
    text = redact_secrets(response)
    quoted = json.dumps(text[:_REASON_RESPONSE_CHARS], ensure_ascii=False)
    cut = "…" if len(text) > _REASON_RESPONSE_CHARS else ""
    return redaction.printable(
        redact_secrets(f"{rule}: {error}; response {quoted}{cut}")
    )


def _rejecting_rule(response: str, evaluator: dict[str, Any]) -> str:
    """The evaluator type that rejects the response; of several, the first."""
    if evaluator["type"] == "all":
        for child in evaluator["evaluators"]:
            if not evaluate_response(response, child)["valid"]:
                return _rejecting_rule(response, child)
    return str(evaluator["type"])


def provenance(
    config: dict[str, Any],
    models: list[dict[str, Any]],
    pricing_fingerprint: str,
    profiles: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Return non-secret, stable evidence fingerprints for a completed run.

    A value kept only as a digest is hashed as written, credential strings
    masked; a string kept as text, such as a prompt name, is redacted
    before it is hashed, so the evidence hash covers exactly what is stored.
    """
    prompts = _prompt_fingerprints(config, profiles, models)
    contract = {
        "validator_version": OUTPUT_VALIDATOR_VERSION,
        "validation": config.get("validation", {}),
        "validation_fixtures": config.get("validation_fixtures", []),
        "prompts": [
            {
                key: prompt[key]
                for key in ("name", "prompt", "validation", "validation_fixtures")
                if key in prompt
            }
            for prompt in config.get("prompts", [])
            if isinstance(prompt, dict)
        ],
        "tools": config.get("tools", []),
        "profiles": config.get("profiles", []),
    }
    # Earlier versions did not apply the top-level rule to these prompts, so
    # their records must not match; every other contract keeps its hash.
    inheriting = sorted(p["name"] for p in profiles if p.get("_inherits_validation"))
    if inheriting:
        contract["inherited_validation"] = inheriting
    # Each route setting the client reads to build a request, as it reads it:
    # temperature support as sent, whether set directly or by capabilities.
    routes = [
        {
            "provider": model.get("provider", "openai_compatible"),
            "model": model.get("model"),
            "adapter": model.get("adapter"),
            "base_url": _safe_base_url(model.get("base_url")),
            "api_version": model.get("api_version"),
            "max_tokens_parameter": model.get("max_tokens_parameter"),
            "supports_temperature": supports_temperature(model),
            "headers": _route_headers(model.get("headers") or {}),
            # The mock provider answers with its configured response.
            "response": model.get("response"),
            **foundry_route_keys(model),
        }
        for model in models
    ]
    limits = {
        "max_requests": config.get("max_requests"),
        "max_estimated_cost_usd": config.get("max_estimated_cost_usd"),
    }
    result = {
        "schema_version": 1,
        "validator_version": OUTPUT_VALIDATOR_VERSION,
        "config_sha256": value_fingerprint(
            without_credentials(config_without_notes(config))
        ),
        "contract_sha256": value_fingerprint(without_credentials(contract)),
        "routes_sha256": value_fingerprint(without_credentials(routes)),
        "pricing_sha256": pricing_fingerprint,
        "prompts": prompts,
        "limits": limits,
    }
    result["evidence_sha256"] = value_fingerprint(result)
    return result


def _with_mistral_top_p(
    profile_request: dict[str, Any], run_request: dict[str, Any]
) -> dict[str, Any]:
    """Copy the run request's Mistral ``top_p`` into a profile's provider options."""
    run_options = run_request.get("provider_options")
    run_mistral = run_options.get("mistral") if isinstance(run_options, dict) else None
    provider_options = profile_request.get("provider_options")
    if (
        not isinstance(run_mistral, dict)
        or "top_p" not in run_mistral
        or not isinstance(provider_options, dict)
    ):
        return profile_request
    mistral = provider_options.get("mistral", {})
    if not isinstance(mistral, dict):
        return profile_request
    merged = {"top_p": run_mistral["top_p"], **mistral}
    return {
        **profile_request,
        "provider_options": {**provider_options, "mistral": merged},
    }


def profile_request_options(
    request: dict[str, Any],
    profile: dict[str, Any],
    presets: Sequence[str] | None = None,
    *,
    keep_mistral_top_p: bool = False,
) -> dict[str, Any]:
    """The request options sent with every case of a profile.

    A built-in test, or any profile not marked ``_custom_prompt``, runs the
    same every time: its presets expand into its own request, which then
    replaces the run request's keys. Top-level presets reach it only through
    the run request. With ``keep_mistral_top_p`` (the run has a Mistral Large 4
    route), a built-in test's ``provider_options.mistral`` also takes the run
    request's ``top_p`` unless its presets set one; nothing else carries over.

    A custom prompt (marked ``_custom_prompt``) keeps explicit values: its
    request fields replace the run request, then its presets and top-level
    presets fill only keys still unset, so a prompt preset cannot overwrite an
    explicit parent temperature and a prompt ``provider_options`` object does
    not drop top-level preset defaults. The profile system prompt wins last.
    """
    options = dict(request)
    profile_request = dict(profile.get("request") or {})
    profile_presets = [str(item) for item in profile.get("presets") or []]
    if profile.get("_custom_prompt"):
        options.update(profile_request)
        # Both spellings set one limit. A prompt replaces the run's choice.
        if (
            "max_tokens" in profile_request
            and "max_output_tokens" not in profile_request
        ):
            options.pop("max_output_tokens", None)
        if profile_presets:
            options = expand_presets(options, profile_presets)
        if presets:
            options = expand_presets(options, [str(item) for item in presets])
    else:
        if profile_presets:
            profile_request = expand_presets(profile_request, profile_presets)
        if keep_mistral_top_p:
            profile_request = _with_mistral_top_p(profile_request, request)
        options.update(profile_request)
    if profile.get("system_prompt"):
        options["system_prompt"] = profile["system_prompt"]
    return options


def _prompt_fingerprints(
    config: dict[str, Any],
    profiles: Sequence[dict[str, Any]],
    models: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Fingerprint each prompt the run sent, and the request sent with it, once."""
    request = config.get("request", DEFAULT_REQUEST)
    prompts: list[tuple[str, str, dict[str, Any]]] = []
    keep_top_p = needs_mistral_top_p(models)
    if profiles:
        # A profile run sends every case of every selected profile, a custom
        # prompt as one case under its own name, and never the top-level prompt.
        prompts = [
            (
                case["id"],
                case["prompt"],
                profile_request_options(
                    request,
                    profile,
                    config.get("presets"),
                    keep_mistral_top_p=keep_top_p,
                ),
            )
            for profile in profiles
            for case in profile["cases"]
        ]
    elif "prompt" in config:
        # --prompt copies the selected prompt and its request to the top level;
        # otherwise the top-level prompt runs and the prompts list does not.
        name = config.get("prompt_name") or "config-prompt"
        prompts = [(name, config["prompt"], request)]
    entries = [
        {
            "name": redact_secrets(name),
            "sha256": prompt_fingerprint(text),
            "chars": len(text),
            "request_sha256": request_fingerprint(options),
        }
        for name, text, options in prompts
    ]
    unique = {
        (entry["name"], entry["sha256"], entry["request_sha256"]): entry
        for entry in entries
    }
    return list(unique.values())


def prompt_fingerprint(text: str) -> str:
    """Hash one prompt's text as `provenance.prompts[].sha256` records it."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def validation_fingerprint(evaluator: dict[str, Any]) -> str:
    """Hash the rule a reply is judged by, with credential strings masked."""
    return value_fingerprint(without_credentials(evaluator))


def request_fingerprint(options: dict[str, Any]) -> str:
    """Hash the request options as sent: notes and runtime-only keys dropped,
    credential strings masked, and each input image by its content
    digest, not its path."""
    request = request_without_notes(options)
    images = request.get("input_images")
    if isinstance(images, list):
        request["input_images"] = [
            {key: image.get(key) for key in ("sha256", "mime_type")}
            if isinstance(image, dict)
            else image
            for image in images
        ]
    return value_fingerprint(without_credentials(request))


def _public(value: dict[str, Any]) -> dict[str, Any]:
    return {key: item for key, item in value.items() if not key.startswith("_")}


def request_without_notes(options: dict[str, Any]) -> dict[str, Any]:
    """A copy without the `_` keys no request body takes: those directly in the
    request, in `retry`, beside provider sections or in an input image. Deeper
    ones are sent, such as a schema property named `_id`."""
    request = _public(options)
    if isinstance(request.get("retry"), dict):
        request["retry"] = _public(request["retry"])
    provider_options = request.get("provider_options")
    if (
        isinstance(provider_options, dict)
        and provider_options.keys() & PROVIDER_OPTION_SECTIONS
    ):
        request["provider_options"] = _public(provider_options)
    images = request.get("input_images")
    if isinstance(images, list):
        request["input_images"] = [
            _public(image) if isinstance(image, dict) else image for image in images
        ]
    return request


# Sent or validated as written, so a `_` key inside is not a note.
_VERBATIM_SETTINGS = frozenset({"headers", "system_prompt", "tools", "validation"})


def config_without_notes(config: dict[str, Any]) -> dict[str, Any]:
    """A copy of a config without notes and runtime-only values: the `_` keys
    that no request or check reads."""
    public: dict[str, Any] = {}
    for key, value in _public(config).items():
        if key in _VERBATIM_SETTINGS:
            public[key] = value
        elif key == "request" and isinstance(value, dict):
            public[key] = request_without_notes(value)
        elif key in ("aliases", "environments") and isinstance(value, dict):
            # Keyed by the user's names: one called `tools` is not that setting.
            public[key] = {
                name: _setting_without_notes(entry)
                for name, entry in _public(value).items()
            }
        else:
            public[key] = _setting_without_notes(value)
    return public


def _setting_without_notes(value: Any) -> Any:
    if isinstance(value, dict):
        return config_without_notes(value)
    if isinstance(value, list):
        return [_setting_without_notes(item) for item in value]
    return value


def foundry_route_keys(model: Mapping[str, Any]) -> dict[str, Any]:
    """The Foundry route settings that are set; other routes keep their hash."""
    if model.get("provider") != "foundry":
        return {}
    return {
        key: model[key]
        for key in ("deployment", "deployment_type")
        if model.get(key) is not None
    }


def _safe_base_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    parsed = urlsplit(value)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _route_headers(headers: Any) -> dict[Any, Any]:
    """Names of every header, and values only for behaviour headers.

    Credential strings are masked later by ``without_credentials``.
    """
    if not isinstance(headers, dict):
        return {}
    return {
        name: value
        if isinstance(name, str) and name.casefold() in _BEHAVIOUR_HEADERS
        else None
        for name, value in headers.items()
    }


def value_fingerprint(value: Any) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    # Unchanged for valid text; a lone surrogate must not fail after payment.
    return hashlib.sha256(encoded.encode("utf-8", "surrogatepass")).hexdigest()


def selection_fingerprint(selection: Mapping[str, Any]) -> str:
    """Hash a run selection with credential strings masked.

    Text is kept, so two names that differ only after an ``sk-`` token do not
    share a digest. A saved result may still store the selection redacted.
    """
    return value_fingerprint(without_credentials(dict(selection)))
